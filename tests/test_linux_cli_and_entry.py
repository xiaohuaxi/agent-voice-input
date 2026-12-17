"""Offline unit tests for native Linux CLI, fast _entry.py toggle/cancel path, OOBE, and install.sh."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shlex
import shutil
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

from agent_voice_input import __version__, _entry, cli as cli_mod  # noqa: E402
from agent_voice_input import cli_run as cli_run_mod  # noqa: E402
from agent_voice_input import cli_setup as cli_setup_mod  # noqa: E402
from agent_voice_input import cli_doctor as cli_doctor_mod  # noqa: E402
from agent_voice_input.config import Config  # noqa: E402


def _make_linux_probe(
    *,
    session_kind: str = "wayland",
    desktop: str = "gnome",
    tools: dict[str, str] | None = None,
    x11_auth_status: str | None = None,
    x11_auth_error: str = "",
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
    eff_x11_auth = (
        x11_auth_status
        if x11_auth_status is not None
        else (("ok" if base_tools.get("xprop") else "unverifiable") if session_kind == "x11" else "")
    )
    eff_x11_err = x11_auth_error or ("xprop_missing" if (session_kind == "x11" and eff_x11_auth == "unverifiable" and not base_tools.get("xprop")) else "")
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
                    "binding": "F9",
                    "command": "/usr/local/bin/agent-voice-input toggle --desktop-hotkey",
                    "command_valid": True,
                },
                "cancel": {
                    "registered": True,
                    "binding": "<Shift>F9",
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
        "x11_auth_status": eff_x11_auth,
        "x11_auth_error": eff_x11_err,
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
        self.assertIsNone(_entry._parse_fast_control_args(["toggle", "--tmux-pane", "--help"]))
        self.assertIsNone(_entry._parse_fast_control_args(["toggle", "--tmux-socket", "--json"]))
        self.assertIsNone(_entry._parse_fast_control_args(["toggle", "--tmux-client-tty", "--desktop-hotkey"]))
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

    def test_fast_path_falls_back_when_app_home_or_default_dotenv_overrides_runtime_dir(self) -> None:
        """[P1-5] Fast path must never hit default runtime dir A when AGENT_VOICE_INPUT_HOME or .env points to B."""
        with tempfile.TemporaryDirectory(prefix="avi-p15-") as td:
            root = Path(td)
            home_dir = root / "home"
            home_dir.mkdir()
            rt_a = root / "rt-a"
            rt_b = root / "rt-b"
            (rt_a / "agent-voice-input").mkdir(parents=True)
            rt_b.mkdir(parents=True)

            hits_a: list[dict] = []
            hits_b: list[dict] = []
            ready_a = threading.Event()
            ready_b = threading.Event()
            stop_evt = threading.Event()

            def _serve(sock_path: Path, hits: list[dict], ready: threading.Event, tag: str) -> None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_path))
                    srv.listen(4)
                    srv.settimeout(0.1)
                    ready.set()
                    while not stop_evt.is_set():
                        try:
                            conn, _ = srv.accept()
                        except socket.timeout:
                            continue
                        with conn:
                            raw = conn.recv(4096).decode("utf-8", errors="replace").strip()
                            if raw:
                                hits.append(json.loads(raw))
                            reply = json.dumps({"ok": True, "state": f"from_{tag}", "seq_id": 7}) + "\n"
                            conn.sendall(reply.encode("utf-8"))

            th_a = threading.Thread(
                target=_serve, args=(rt_a / "agent-voice-input" / "control.sock", hits_a, ready_a, "A"), daemon=True
            )
            th_b = threading.Thread(
                target=_serve, args=(rt_b / "control.sock", hits_b, ready_b, "B"), daemon=True
            )
            th_a.start()
            th_b.start()
            self.assertTrue(ready_a.wait(timeout=2.0) and ready_b.wait(timeout=2.0))
            try:
                # Case 1: AGENT_VOICE_INPUT_HOME set -> .env overrides runtime dir to B.
                alt_home = root / "alt-home"
                alt_home.mkdir()
                (alt_home / ".env").write_text(f"AGENT_VOICE_INPUT_RUNTIME_DIR={rt_b}\n", encoding="utf-8")
                env_alt = {
                    "HOME": str(home_dir),
                    "XDG_RUNTIME_DIR": str(rt_a),
                    "AGENT_VOICE_INPUT_HOME": str(alt_home),
                }
                self.assertIsNone(_entry._try_fast_control_command(["toggle"], env=env_alt))
                out_1 = io.StringIO()
                with mock.patch.dict(os.environ, env_alt, clear=True), mock.patch("sys.stdout", out_1):
                    self.assertEqual(_entry.main(["toggle"]), 0)
                self.assertEqual(len(hits_a), 0, f"MUST NOT hit daemon A: {hits_a}")
                self.assertEqual(len(hits_b), 1)
                self.assertIn("from_B", out_1.getvalue())

                # Case 2: Default ~/.agent-voice-input/.env overrides runtime dir to B (no env vars set).
                def_app_home = home_dir / ".agent-voice-input"
                def_app_home.mkdir()
                (def_app_home / ".env").write_text(
                    f"export AGENT_VOICE_INPUT_RUNTIME_DIR={rt_b}\n", encoding="utf-8"
                )
                env_def = {"HOME": str(home_dir), "XDG_RUNTIME_DIR": str(rt_a)}
                self.assertIsNone(_entry._try_fast_control_command(["cancel"], env=env_def))
                out_2 = io.StringIO()
                with mock.patch.dict(os.environ, env_def, clear=True), mock.patch("sys.stdout", out_2):
                    self.assertEqual(_entry.main(["cancel"]), 0)
                self.assertEqual(len(hits_a), 0, f"MUST NOT hit daemon A: {hits_a}")
                self.assertEqual(len(hits_b), 2)
                self.assertEqual(hits_b[-1].get("cmd"), "cancel")
            finally:
                stop_evt.set()
                th_a.join(timeout=2.0)
                th_b.join(timeout=2.0)

    def test_p1_r2_3_fast_path_falls_back_when_dotenv_sets_xdg_cache_home(self) -> None:
        """[P1-R2-3] .env XDG_CACHE_HOME must force fallback so fast path never hits default ~/.cache daemon A."""
        with tempfile.TemporaryDirectory(prefix="avi-r23-", dir="/tmp") as td:
            root = Path(td)
            home_dir = root / "home"
            def_cache_rt = home_dir / ".cache" / "agent-voice-input"
            alt_cache = root / "cache-b"
            alt_cache_rt = alt_cache / "agent-voice-input"
            def_cache_rt.mkdir(parents=True)
            alt_cache_rt.mkdir(parents=True)

            def_app_home = home_dir / ".agent-voice-input"
            def_app_home.mkdir()
            (def_app_home / ".env").write_text(f"XDG_CACHE_HOME={alt_cache}\n", encoding="utf-8")

            hits_a: list[dict] = []
            hits_b: list[dict] = []
            ready_a = threading.Event()
            ready_b = threading.Event()
            stop_evt = threading.Event()

            def _serve(sock_path: Path, hits: list[dict], ready: threading.Event, tag: str) -> None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_path))
                    srv.listen(4)
                    srv.settimeout(0.1)
                    ready.set()
                    while not stop_evt.is_set():
                        try:
                            conn, _ = srv.accept()
                        except socket.timeout:
                            continue
                        with conn:
                            raw = conn.recv(4096).decode("utf-8", errors="replace").strip()
                            if raw:
                                hits.append(json.loads(raw))
                            reply = json.dumps({"ok": True, "state": f"from_{tag}", "seq_id": 9}) + "\n"
                            conn.sendall(reply.encode("utf-8"))

            th_a = threading.Thread(
                target=_serve, args=(def_cache_rt / "control.sock", hits_a, ready_a, "A"), daemon=True
            )
            th_b = threading.Thread(
                target=_serve, args=(alt_cache_rt / "control.sock", hits_b, ready_b, "B"), daemon=True
            )
            th_a.start()
            th_b.start()
            self.assertTrue(ready_a.wait(timeout=2.0) and ready_b.wait(timeout=2.0))
            try:
                env_no_xdg_rt = {"HOME": str(home_dir)}
                self.assertIsNone(_entry._try_fast_control_command(["toggle"], env=env_no_xdg_rt))
                out = io.StringIO()
                with mock.patch.dict(os.environ, env_no_xdg_rt, clear=True), mock.patch("sys.stdout", out):
                    self.assertEqual(_entry.main(["toggle"]), 0)
                self.assertEqual(len(hits_a), 0, f"MUST NOT hit default ~/.cache daemon A: {hits_a}")
                self.assertEqual(len(hits_b), 1)
                self.assertIn("from_B", out.getvalue())
            finally:
                stop_evt.set()
                th_a.join(timeout=2.0)
                th_b.join(timeout=2.0)

    def test_fast_path_missing_tmux_value_before_flag_falls_back_without_triggering_socket(self) -> None:
        """Missing value before a '-' flag must fall back to argparse and never hit control.sock."""
        with tempfile.TemporaryDirectory(prefix="avi-flag-", dir="/tmp") as td:
            rt = Path(td)
            hits: list[dict] = []
            ready = threading.Event()
            stop_evt = threading.Event()

            def _serve() -> None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(rt / "control.sock"))
                    srv.listen(4)
                    srv.settimeout(0.1)
                    ready.set()
                    while not stop_evt.is_set():
                        try:
                            conn, _ = srv.accept()
                        except socket.timeout:
                            continue
                        with conn:
                            raw = conn.recv(4096).decode("utf-8", errors="replace").strip()
                            if raw:
                                hits.append(json.loads(raw))
                            conn.sendall((json.dumps({"ok": True, "state": "recording", "seq_id": 1}) + "\n").encode("utf-8"))

            th = threading.Thread(target=_serve, daemon=True)
            th.start()
            self.assertTrue(ready.wait(timeout=2.0))
            try:
                env = {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}
                for argv in (
                    ["toggle", "--tmux-pane", "--help"],
                    ["toggle", "--tmux-socket", "--json"],
                    ["toggle", "--tmux-client-tty", "--desktop-hotkey"],
                ):
                    self.assertIsNone(_entry._try_fast_control_command(argv, env=env))
                    out = io.StringIO()
                    err = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch("sys.stdout", out),
                        mock.patch("sys.stderr", err),
                    ):
                        with self.assertRaises(SystemExit) as cm:
                            _entry.main(argv)
                    self.assertEqual(cm.exception.code, 2, f"argv={argv} stderr={err.getvalue()!r}")
                self.assertEqual(hits, [], f"MUST NOT trigger live daemon socket on malformed flags: {hits}")
            finally:
                stop_evt.set()
                th.join(timeout=2.0)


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
                mock.patch("sys.platform", "linux"),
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
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, gnome_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_gnome_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [{"slot": "toggle", "source": "wm.toggle", "binding": "F9"}],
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
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, gnome_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.get_gnome_hotkey_status",
                    return_value={
                        "ok": True,
                        "configured": True,
                        "toggle": {"registered": True, "binding": "F9", "command": "/bin/avi", "command_valid": True},
                        "cancel": {"registered": True, "binding": "<Shift>F9", "command": "/bin/avi", "command_valid": True},
                        "conflicts": [],
                    },
                ),
                mock.patch("sys.stdout", out_st),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "status"]), 0)
            self.assertIn("F9", out_st.getvalue())

            out_rm = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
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

            # 2. KDE Plasma setup / conflict (with suggested_binding) / status / remove
            kde_env = {**gnome_env, "XDG_CURRENT_DESKTOP": "KDE"}
            out_kde = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={
                        "ok": True,
                        "toggle_binding": "F9",
                        "cancel_binding": "Shift+F9",
                        "toggle_command": "/usr/local/bin/agent-voice-input toggle --desktop-hotkey",
                        "cancel_command": "/usr/local/bin/agent-voice-input cancel",
                        "paths": ["/tmp/agent-voice-input-toggle.desktop"],
                        "conflicts": [],
                        "error": "",
                    },
                ) as m_kde_setup,
                mock.patch("sys.stdout", out_kde),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup"]), 0)
            m_kde_setup.assert_called_once()
            self.assertIn("KDE Plasma", out_kde.getvalue())
            self.assertIn("Dolphin", out_kde.getvalue())
            self.assertIn("toggle --desktop-hotkey", out_kde.getvalue())

            # KDE external conflict prints owner, force rejection note, and suggested free key
            err_kde_conf = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [
                            {
                                "slot": "toggle",
                                "source": "Fake External App",
                                "component": "fake-external.desktop",
                                "binding": "F10",
                            }
                        ],
                        "suggested_binding": "Meta+Shift+V",
                        "force_rejected": True,
                        "paths": [],
                    },
                ),
                mock.patch("sys.stderr", err_kde_conf),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup", "--binding", "F10", "--force"]), 1)
            self.assertIn("Fake External App", err_kde_conf.getvalue())
            self.assertIn("Meta+Shift+V", err_kde_conf.getvalue())
            self.assertIn("--force", err_kde_conf.getvalue())

            # KDE cancel-only conflict suggests --cancel-binding / --no-cancel (NOT only --binding)
            err_kde_cancel_conf = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [
                            {
                                "slot": "cancel",
                                "source": "External Cancel App",
                                "component": "ext-cancel.desktop",
                                "binding": "Shift+F9",
                            }
                        ],
                        "suggested_binding": "Meta+Shift+V",
                        "force_rejected": False,
                        "paths": [],
                    },
                ),
                mock.patch("sys.stderr", err_kde_cancel_conf),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup"]), 1)
            cancel_err_txt = err_kde_cancel_conf.getvalue()
            self.assertIn("--cancel-binding Meta+Shift+V", cancel_err_txt)
            self.assertIn("--no-cancel", cancel_err_txt)
            self.assertNotIn("--binding ", cancel_err_txt)

            # KDE cancel-only conflict with custom --binding F8 MUST preserve --binding F8 in suggestions
            err_kde_custom_t = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [
                            {
                                "slot": "cancel",
                                "source": "External Cancel App",
                                "component": "ext-cancel.desktop",
                                "binding": "Shift+F9",
                            }
                        ],
                        "suggested_binding": "Meta+Shift+V",
                        "force_rejected": False,
                        "paths": [],
                    },
                ),
                mock.patch("sys.stderr", err_kde_custom_t),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup", "--binding", "F8"]), 1)
            custom_t_txt = err_kde_custom_t.getvalue()
            self.assertIn("--binding F8 --cancel-binding Meta+Shift+V", custom_t_txt)
            self.assertIn("--binding F8 --no-cancel", custom_t_txt)

            # Backtick key name (legal in KDE) MUST be shell-quoted via shlex.join for safe copy-paste round-trip
            import shlex as _shlex

            err_kde_backtick = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [
                            {
                                "slot": "cancel",
                                "source": "External Cancel App",
                                "component": "ext-cancel.desktop",
                                "binding": "Shift+F9",
                            }
                        ],
                        "suggested_binding": "Meta+Shift+V",
                        "force_rejected": False,
                        "paths": [],
                    },
                ),
                mock.patch("sys.stderr", err_kde_backtick),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup", "--binding", "Meta+`"]), 1)
            bt_lines = [
                ln.strip() for ln in err_kde_backtick.getvalue().splitlines() if ln.strip().startswith("Fix:")
            ]
            self.assertEqual(len(bt_lines), 1, err_kde_backtick.getvalue())
            bt_body = bt_lines[0].split("e.g. ", 1)[1]
            bt_cmd_alt, bt_cmd_nc = bt_body.split(" or ", 1)
            self.assertEqual(
                _shlex.split(bt_cmd_alt),
                ["agent-voice-input", "hotkey", "setup", "--binding", "Meta+`", "--cancel-binding", "Meta+Shift+V"],
            )
            self.assertEqual(
                _shlex.split(bt_cmd_nc),
                ["agent-voice-input", "hotkey", "setup", "--binding", "Meta+`", "--no-cancel"],
            )

            # KDE toggle-only conflict with custom --cancel-binding or --no-cancel MUST preserve it
            err_kde_custom_c = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [
                            {
                                "slot": "toggle",
                                "source": "External Toggle App",
                                "component": "ext-toggle.desktop",
                                "binding": "F9",
                            }
                        ],
                        "suggested_binding": "Meta+Shift+V",
                        "force_rejected": False,
                        "paths": [],
                    },
                ),
                mock.patch("sys.stderr", err_kde_custom_c),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup", "--cancel-binding", "Shift+F8"]), 1)
            self.assertIn(
                "--binding Meta+Shift+V --cancel-binding Shift+F8",
                err_kde_custom_c.getvalue(),
            )

            err_kde_custom_nc = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [
                            {
                                "slot": "toggle",
                                "source": "External Toggle App",
                                "component": "ext-toggle.desktop",
                                "binding": "F9",
                            }
                        ],
                        "suggested_binding": "Meta+Shift+V",
                        "force_rejected": False,
                        "paths": [],
                    },
                ),
                mock.patch("sys.stderr", err_kde_custom_nc),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup", "--no-cancel"]), 1)
            self.assertIn("--binding Meta+Shift+V --no-cancel", err_kde_custom_nc.getvalue())

            # KDE both toggle & cancel conflict suggests both --binding and --cancel-binding
            err_kde_both_conf = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [
                            {"slot": "toggle", "source": "App A", "component": "a.desktop", "binding": "F9"},
                            {"slot": "cancel", "source": "App B", "component": "b.desktop", "binding": "Shift+F9"},
                        ],
                        "suggested_binding": "Meta+Shift+V",
                        "suggested_cancel_binding": "Alt+Shift+V",
                        "force_rejected": False,
                        "paths": [],
                    },
                ),
                mock.patch("sys.stderr", err_kde_both_conf),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup"]), 1)
            both_err_txt = err_kde_both_conf.getvalue()
            self.assertIn("--binding Meta+Shift+V", both_err_txt)
            self.assertIn("--cancel-binding Alt+Shift+V", both_err_txt)
            self.assertIn("--no-cancel", both_err_txt)

            # KDE status + remove
            out_kde_st = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.get_kde_hotkey_status",
                    return_value={
                        "ok": True,
                        "configured": True,
                        "toggle": {"registered": True, "binding": "F9", "command": "/bin/avi", "command_valid": True},
                        "cancel": {"registered": True, "binding": "Shift+F9", "command": "/bin/avi", "command_valid": True},
                        "conflicts": [],
                    },
                ),
                mock.patch("sys.stdout", out_kde_st),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "status"]), 0)
            self.assertIn("KDE Plasma", out_kde_st.getvalue())
            self.assertIn("F9", out_kde_st.getvalue())

            out_kde_rm = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.remove_kde_hotkeys",
                    return_value={"ok": True, "removed_paths": ["/tmp/a.desktop", "/tmp/b.desktop"], "remaining_paths": [], "error": ""},
                ),
                mock.patch("sys.stdout", out_kde_rm),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "remove"]), 0)
            self.assertIn("removed 2 KDE Plasma shortcut", out_kde_rm.getvalue())

        # 3. macOS gives clear non-Linux message
        out_mac = io.StringIO()
        with (
            mock.patch("sys.platform", "darwin"),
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
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, ssh_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch.object(cli_run_mod, "_cmd_stop") as m_stop,
                mock.patch("sys.stderr", err_rst),
            ):
                rc_rst = cli_mod.main(["restart"])
            self.assertEqual(rc_rst, 1)
            m_stop.assert_not_called()
            self.assertIn("SSH", err_rst.getvalue())
            self.assertFalse(rt.exists())

            err_st = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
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
                mock.patch("sys.platform", "linux"),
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
            self.assertIn(f"already running (v{__version__}, pid=4242", out_alr.getvalue())

            # Existing symlink runtime dir MUST be rejected before probing daemon status
            rt_link = Path(td) / "rt_link"
            rt_link.symlink_to(rt_live)
            err_link = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_link)},
                    clear=True,
                ),
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    return_value={"ok": True, "pid": 4242, "state": "idle"},
                ) as m_probe_link,
                mock.patch("sys.stderr", err_link),
            ):
                rc_link = cli_mod.main(["start"])
            self.assertEqual(rc_link, 2)
            self.assertIn("unsafe runtime directory", err_link.getvalue())
            m_probe_link.assert_not_called()

            # Existing real runtime dir with permissive 0755 mode MUST be tightened to 0700 before returning
            import stat as stat_mod

            for probe_reply in (
                {"ok": True, "pid": 4242, "state": "idle"},
                {"ok": False, "pid": 4242, "state": "unresponsive", "error": "timeout"},
            ):
                os.chmod(rt_live, 0o755)
                self.assertEqual(stat_mod.S_IMODE(os.lstat(rt_live).st_mode), 0o755)
                out_tight = io.StringIO()
                with (
                    mock.patch.dict(
                        os.environ,
                        {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_live)},
                        clear=True,
                    ),
                    mock.patch(
                        "agent_voice_input.control_ipc.probe_daemon_status",
                        return_value=probe_reply,
                    ),
                    mock.patch("sys.stdout", out_tight),
                ):
                    rc_tight = cli_mod.main(["start"])
                self.assertEqual(rc_tight, 0)
                self.assertEqual(stat_mod.S_IMODE(os.lstat(rt_live).st_mode), 0o700)

            # [P1-7] Dead local X11 DISPLAY (socket missing) -> `restart` fails BEFORE calling _cmd_stop!
            stale_x11_env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DISPLAY": ":199",
                "XDG_SESSION_TYPE": "x11",
            }
            err_stale = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(os.environ, stale_x11_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=False),
                mock.patch.object(cli_run_mod, "_cmd_stop") as m_stop_x11,
                mock.patch("sys.stderr", err_stale),
            ):
                rc_stale = cli_mod.main(["restart"])
            self.assertEqual(rc_stale, 1)
            m_stop_x11.assert_not_called()
            self.assertIn("x11_socket_missing", err_stale.getvalue())

            # [P1-R2-4] Live X11 socket with invalid XAUTHORITY -> `restart` fails BEFORE calling _cmd_stop!
            err_auth = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.dict(
                    os.environ,
                    {**stale_x11_env, "DISPLAY": ":0", "XAUTHORITY": str(Path(td) / "stale.Xauthority")},
                    clear=True,
                ),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                mock.patch(
                    "agent_voice_input.platform_linux._probe_x11_display_auth",
                    return_value=("auth_failed", "Authorization required, but no authorization protocol specified"),
                ),
                mock.patch.object(cli_run_mod, "_cmd_stop") as m_stop_auth,
                mock.patch("sys.stderr", err_auth),
            ):
                rc_auth = cli_mod.main(["restart"])
            self.assertEqual(rc_auth, 1)
            m_stop_auth.assert_not_called()
            self.assertIn("x11_auth_failed", err_auth.getvalue())

    def test_p1_r3_2_restart_refuses_unverifiable_x11_and_keeps_live_daemon_alive(self) -> None:
        """[P1-2] Live daemon online + xprop missing or non-English failure -> restart exits 1 and old PID stays alive."""
        import threading
        import time

        from agent_voice_input import control_ipc, daemon as daemon_mod, platform_linux

        with tempfile.TemporaryDirectory(prefix="avi-p1r32-") as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            base_env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DISPLAY": ":0",
                "XDG_SESSION_TYPE": "x11",
                "PATH": "/usr/bin:/bin",
                "GROQ_API_KEY": "gsk_test",
            }
            cfg = Config()
            cfg.audio.beep = False
            plat = platform_linux.LinuxPlatform(cfg, env=base_env)
            d = daemon_mod.VoiceInputDaemon(cfg, platform=plat, runtime_dir=rt, env=base_env)
            d.hud = lambda *a, **kw: None  # type: ignore[method-assign]
            srv_th = threading.Thread(target=d.serve_forever, daemon=True)
            srv_th.start()
            try:
                dl = time.monotonic() + 3.0
                st_before: dict[str, object] = {}
                last_err: Exception | None = None
                while time.monotonic() < dl:
                    try:
                        resp = control_ipc.send_control_command(rt, {"cmd": "status"}, timeout_sec=2.0)
                        if resp.get("ok"):
                            st_before = resp
                            break
                    except Exception as exc:
                        last_err = exc
                    time.sleep(0.01)
                self.assertTrue(st_before.get("ok"), f"control.sock not ready: {st_before or last_err!r}")
                old_pid = st_before.get("pid")
                self.assertEqual(old_pid, os.getpid())

                # Case 1: xprop unavailable (missing from PATH) -> restart exits 1, old daemon still alive!
                err_nox = io.StringIO()
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch.dict(os.environ, base_env, clear=True),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                    mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                    mock.patch("agent_voice_input.platform_linux.shutil.which", return_value=None),
                    mock.patch("sys.stderr", err_nox),
                ):
                    rc_nox = cli_mod.main(["restart"])
                self.assertEqual(rc_nox, 1)
                self.assertIn("x11_auth_unverifiable", err_nox.getvalue())
                self.assertFalse(d._stop_evt.is_set(), "missing xprop restart MUST NOT stop running daemon!")
                st_after_nox = control_ipc.send_control_command(rt, {"cmd": "status"}, timeout_sec=2.0)
                self.assertTrue(st_after_nox.get("ok"))
                self.assertEqual(st_after_nox.get("pid"), old_pid)

                # Case 2: xprop exits non-zero with non-English stderr -> restart exits 1, old daemon still alive!
                err_loc = io.StringIO()
                fake_loc = subprocess.CompletedProcess(
                    args=["/usr/bin/xprop"],
                    returncode=1,
                    stdout=b"",
                    stderr="xprop: 无法打开显示 ':0'\n".encode("utf-8"),
                )
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch.dict(os.environ, base_env, clear=True),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                    mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                    mock.patch("agent_voice_input.platform_linux.shutil.which", return_value="/usr/bin/xprop"),
                    mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=fake_loc),
                    mock.patch("sys.stderr", err_loc),
                ):
                    rc_loc = cli_mod.main(["restart"])
                self.assertEqual(rc_loc, 1)
                self.assertIn("x11_auth_unverifiable", err_loc.getvalue())
                self.assertFalse(d._stop_evt.is_set(), "unrecognized xprop error restart MUST NOT stop running daemon!")
                st_after_loc = control_ipc.send_control_command(rt, {"cmd": "status"}, timeout_sec=2.0)
                self.assertTrue(st_after_loc.get("ok"))
                self.assertEqual(st_after_loc.get("pid"), old_pid)

                # Case 3: Cold start preflight (require_verified_x11=False) still allows missing xprop.
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                    mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                    mock.patch("agent_voice_input.platform_linux.shutil.which", return_value=None),
                ):
                    self.assertIsNone(cli_run_mod._linux_desktop_preflight(base_env))
            finally:
                d._stop_evt.set()
                srv_th.join(timeout=2.0)
                plat.close()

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
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=probe_wl_miss),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_wl),
            ):
                rc = cli_doctor_mod._cmd_doctor(Config(), base_env)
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
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=probe_x11),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_x11),
            ):
                rc_x = cli_doctor_mod._cmd_doctor(Config(), base_env)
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
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=probe_ssh),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_ssh),
            ):
                rc_ssh = cli_doctor_mod._cmd_doctor(Config(), base_env, as_json=True)
            self.assertEqual(rc_ssh, 0)
            doc_json = json.loads(buf_ssh.getvalue())
            self.assertEqual(doc_json["linux"]["session_kind"], "ssh")
            joined = "\n".join(doc_json["lines"])
            self.assertIn("[platform]  SKIP native Linux (ssh", joined)
            self.assertIn("[hotkey]    SKIP (ssh", joined)
            self.assertIn("[clipboard] SKIP (ssh", joined)
            self.assertIn("[hud]       SKIP (ssh", joined)

    def test_p2_r4_2_doctor_x11_reports_auth_failed_and_unverifiable_without_ready(self) -> None:
        """[R4 P2] probe_linux_host reuses tri-state X11 auth within deadline; doctor never claims ready on failure/unverifiable."""
        import time

        from agent_voice_input import platform_linux

        with tempfile.TemporaryDirectory(prefix="avi-p2r42-") as td:
            x11_env = {
                "HOME": td,
                "PATH": "/usr/bin",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(Path(td) / "rt"),
                "DASHSCOPE_API_KEY": "sk-unit-dummy-0001",
                "DISPLAY": ":0",
                "XDG_SESSION_TYPE": "x11",
                "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
            }

            # 1. probe_linux_host calls _probe_x11_display_auth with bounded remaining deadline
            seen_timeouts: list[float] = []

            def _fake_x11_auth(_env, *, timeout_sec: float = 0.3):
                seen_timeouts.append(timeout_sec)
                return "auth_failed", "Authorization required, but no authorization protocol specified"

            with (
                mock.patch("agent_voice_input.platform_linux.shutil.which", side_effect=lambda n, **_kw: f"/usr/bin/{n}"),
                mock.patch("agent_voice_input.platform_linux.resolve_tmux_bin", return_value=""),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", side_effect=_fake_x11_auth),
                mock.patch(
                    "agent_voice_input.platform_linux._probe_pulse_with_pactl",
                    return_value=(True, "mic0", [], ""),
                ),
                mock.patch(
                    "agent_voice_input.platform_linux.get_gnome_hotkey_status",
                    return_value={"ok": True, "configured": True, "conflicts": []},
                ),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    return_value=subprocess.CompletedProcess(["gdbus"], 0, stdout="('gs','G','46','1.2')\n", stderr=""),
                ),
            ):
                info_fail = platform_linux.probe_linux_host(Config(), env=x11_env)
            self.assertEqual(len(seen_timeouts), 1)
            self.assertGreater(seen_timeouts[0], 0.0)
            self.assertLessEqual(seen_timeouts[0], 0.3)
            self.assertEqual(info_fail["x11_auth_status"], "auth_failed")
            self.assertEqual(info_fail["delivery_mode"], "x11_auth_failed")

            # Exhausted deadline -> unverifiable (deadline_exceeded) without invoking _probe_x11_display_auth
            with (
                mock.patch("agent_voice_input.platform_linux.shutil.which", side_effect=lambda n, **_kw: f"/usr/bin/{n}"),
                mock.patch("agent_voice_input.platform_linux.resolve_tmux_bin", return_value=""),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth") as m_auth_expired,
            ):
                info_exp = platform_linux.probe_linux_host(
                    Config(), env=x11_env, deadline=time.monotonic() - 0.1
                )
            m_auth_expired.assert_not_called()
            self.assertEqual(info_exp["x11_auth_status"], "unverifiable")
            self.assertEqual(info_exp["x11_auth_error"], "deadline_exceeded")
            self.assertEqual(info_exp["delivery_mode"], "x11_unverifiable")

            # Missing xprop (with xclip & xdotool present) -> doctor --json MUST report x11_clipboard_only, never x11_auto_paste
            buf_noxprop = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch(
                    "agent_voice_input.platform_linux.shutil.which",
                    side_effect=lambda n, **_kw: None if n == "xprop" else f"/usr/bin/{n}",
                ),
                mock.patch("agent_voice_input.platform_linux.resolve_tmux_bin", return_value=""),
                mock.patch("agent_voice_input._tmux.resolve_tmux_bin", return_value=""),
                mock.patch(
                    "agent_voice_input.platform_linux._probe_pulse_with_pactl",
                    return_value=(True, "mic0", [platform_linux.PulseSourceInfo(name="mic0", is_monitor=False)], ""),
                ),
                mock.patch(
                    "agent_voice_input.platform_linux.get_gnome_hotkey_status",
                    return_value={"ok": True, "configured": True, "conflicts": []},
                ),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=("('gs','G','46','1.2')\n" if kw.get("text") else b""),
                        stderr=("" if kw.get("text") else b""),
                    ),
                ),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_noxprop),
            ):
                rc_noxprop = cli_doctor_mod._cmd_doctor(Config(), x11_env, as_json=True)
            self.assertEqual(rc_noxprop, 0)
            doc_noxprop = json.loads(buf_noxprop.getvalue())
            self.assertEqual(doc_noxprop["linux"]["x11_auth_status"], "unverifiable")
            self.assertEqual(doc_noxprop["linux"]["x11_auth_error"], "xprop_missing")
            self.assertEqual(doc_noxprop["linux"]["delivery_mode"], "x11_clipboard_only")
            noxprop_lines = "\n".join(doc_noxprop["lines"])
            self.assertIn("clipboard-only, display authorization unverified: xprop_missing", noxprop_lines)
            self.assertIn("missing xprop", noxprop_lines)
            self.assertNotIn("auto-paste & clipboard restore ready", noxprop_lines)
            self.assertNotIn("auto-paste & window routing ready", noxprop_lines)

            # Missing ONLY xclip (xprop & xdotool present, display auth ok) ->
            # delivery_mode MUST be x11_clipboard_missing (never x11_clipboard_only),
            # doctor --json and plain text both fail with rc=1 and consistent [platform]/[clipboard] FAIL lines.
            buf_noxclip_json = io.StringIO()
            buf_noxclip_txt = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch(
                    "agent_voice_input.platform_linux.shutil.which",
                    side_effect=lambda n, **_kw: None if n == "xclip" else f"/usr/bin/{n}",
                ),
                mock.patch("agent_voice_input.platform_linux.resolve_tmux_bin", return_value=""),
                mock.patch("agent_voice_input._tmux.resolve_tmux_bin", return_value=""),
                mock.patch(
                    "agent_voice_input.platform_linux._probe_pulse_with_pactl",
                    return_value=(True, "mic0", [platform_linux.PulseSourceInfo(name="mic0", is_monitor=False)], ""),
                ),
                mock.patch(
                    "agent_voice_input.platform_linux.get_gnome_hotkey_status",
                    return_value={"ok": True, "configured": True, "conflicts": []},
                ),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=("('gs','G','46','1.2')\n" if kw.get("text") else b"_NET_ACTIVE_WINDOW(WINDOW): window id # 0x1\n"),
                        stderr=("" if kw.get("text") else b""),
                    ),
                ),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
            ):
                with mock.patch("sys.stdout", buf_noxclip_json):
                    rc_noxclip_json = cli_doctor_mod._cmd_doctor(Config(), x11_env, as_json=True)
                with mock.patch("sys.stdout", buf_noxclip_txt):
                    rc_noxclip_txt = cli_doctor_mod._cmd_doctor(Config(), x11_env, as_json=False)
            self.assertEqual(rc_noxclip_json, 1)
            self.assertEqual(rc_noxclip_txt, 1)
            doc_noxclip = json.loads(buf_noxclip_json.getvalue())
            self.assertFalse(doc_noxclip["ok"])
            self.assertEqual(doc_noxclip["linux"]["x11_auth_status"], "ok")
            self.assertEqual(doc_noxclip["linux"]["delivery_mode"], "x11_clipboard_missing")
            noxclip_json_lines = "\n".join(doc_noxclip["lines"])
            noxclip_txt = buf_noxclip_txt.getvalue()
            for rendered in (noxclip_json_lines, noxclip_txt):
                self.assertIn("[platform]  FAIL Ubuntu/Linux (gnome / x11; xclip not found", rendered)
                self.assertIn("[clipboard] FAIL xclip not found (required for X11 clipboard delivery)", rendered)
                self.assertNotIn("clipboard-only", rendered)
                self.assertNotIn("auto-paste & clipboard restore ready", rendered)

            # 2. doctor on X11 auth_failed (even with all tools installed) -> rc=1, FAIL, never says ready
            probe_auth_fail = _make_linux_probe(
                session_kind="x11",
                desktop="gnome",
                x11_auth_status="auth_failed",
                x11_auth_error="Invalid MIT-MAGIC-COOKIE-1 key",
            )
            buf_fail = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=probe_auth_fail),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_fail),
            ):
                rc_fail = cli_doctor_mod._cmd_doctor(Config(), x11_env)
            self.assertEqual(rc_fail, 1)
            out_fail = buf_fail.getvalue()
            self.assertIn("[platform]  FAIL Ubuntu/Linux (gnome / x11; X11 display authorization failed", out_fail)
            self.assertIn("[clipboard] FAIL X11 display authorization failed", out_fail)
            self.assertNotIn("auto-paste & clipboard restore ready", out_fail)
            self.assertNotIn("auto-paste & window routing ready", out_fail)

            # 3. doctor on X11 unverifiable (all tools installed, e.g. localized/unknown error) -> WARN, never says ready
            probe_unver = _make_linux_probe(
                session_kind="x11",
                desktop="gnome",
                x11_auth_status="unverifiable",
                x11_auth_error="xprop_rc_1",
            )
            buf_unver = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=probe_unver),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_unver),
            ):
                rc_unver = cli_doctor_mod._cmd_doctor(Config(), x11_env)
            self.assertEqual(rc_unver, 0)
            out_unver = buf_unver.getvalue()
            self.assertIn("[platform]  WARN Ubuntu/Linux (gnome / x11; tools installed, display authorization unverified", out_unver)
            self.assertIn("[clipboard] WARN xclip + xdotool + xprop installed, but X11 display authorization unverified", out_unver)
            self.assertNotIn("auto-paste & clipboard restore ready", out_unver)
            self.assertNotIn("auto-paste & window routing ready", out_unver)

            # 4. doctor on X11 ok (all tools installed) -> OK + ready
            probe_ok = _make_linux_probe(
                session_kind="x11",
                desktop="gnome",
                x11_auth_status="ok",
            )
            buf_ok = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=probe_ok),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_ok),
            ):
                rc_ok = cli_doctor_mod._cmd_doctor(Config(), x11_env)
            self.assertEqual(rc_ok, 0)
            out_ok = buf_ok.getvalue()
            self.assertIn("[platform]  OK Ubuntu/Linux (gnome / x11; window routing + auto-paste & clipboard restore ready)", out_ok)
            self.assertIn("[clipboard] OK xclip + xdotool + xprop (X11 auto-paste & window routing ready)", out_ok)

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
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.linux_hotkeys.setup_gnome_hotkeys") as m_hk,
                mock.patch("sys.stdout", out_no),
            ):
                rc = cli_setup_mod._cmd_init(setup_hotkey=False, env=gnome_env, home_dir=home)
            self.assertEqual(rc, 0)
            m_hk.assert_not_called()

            # 2. --setup-hotkey registers GNOME shortcuts non-interactively and shows tmux snippet
            out_yes = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input._tmux.resolve_tmux_bin", return_value="/usr/bin/tmux"),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_gnome_hotkeys",
                    return_value={"ok": True, "toggle_binding": "F9", "cancel_binding": "<Shift>F9"},
                ) as m_hk_yes,
                mock.patch("sys.stdout", out_yes),
            ):
                rc = cli_setup_mod._cmd_init(setup_hotkey=True, env=gnome_env, home_dir=home)
            self.assertEqual(rc, 0)
            m_hk_yes.assert_called_once()
            self.assertIn("registered GNOME shortcuts", out_yes.getvalue())
            self.assertIn("--tmux-pane", out_yes.getvalue())
            self.assertIn("agent-voice-input integrate", out_yes.getvalue())

            # 3. Interactive init writes ~/.tmux.conf once; second run is idempotent (no duplicate line)
            answers = iter(["y", "y"])
            out_int = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input._tmux.resolve_tmux_bin", return_value="/usr/bin/tmux"),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_gnome_hotkeys",
                    return_value={"ok": True, "toggle_binding": "F9", "cancel_binding": "<Shift>F9"},
                ),
                mock.patch("sys.stdout", out_int),
            ):
                self.assertEqual(
                    cli_setup_mod._cmd_init(env=gnome_env, home_dir=home, input_fn=lambda _p: next(answers)),
                    0,
                )
            tmux_conf = home / ".tmux.conf"
            first_text = tmux_conf.read_text(encoding="utf-8")
            self.assertEqual(first_text.count(cli_setup_mod._TMUX_SHORTCUT_MARKER), 1)
            self.assertIn("--tmux-socket", first_text)
            # Second idempotent call keeps file unchanged
            self.assertEqual(cli_setup_mod._ensure_tmux_conf_hotkey(tmux_conf, gnome_env), "kept")
            self.assertEqual(tmux_conf.read_text(encoding="utf-8"), first_text)

            # 4. KDE Plasma init runs full hotkey setup + optional tmux Alt+V onboarding (no early return)
            kde_home = Path(td) / "kde_home"
            kde_home.mkdir()
            kde_env = {**gnome_env, "HOME": str(kde_home), "XDG_CURRENT_DESKTOP": "KDE"}
            kde_answers = iter(["y", "y"])
            out_kde_init = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input._tmux.resolve_tmux_bin", return_value="/usr/bin/tmux"),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={"ok": True, "toggle_binding": "F9", "cancel_binding": "Shift+F9"},
                ) as m_kde_init,
                mock.patch("sys.stdout", out_kde_init),
            ):
                self.assertEqual(
                    cli_setup_mod._cmd_init(env=kde_env, home_dir=kde_home, input_fn=lambda _p: next(kde_answers)),
                    0,
                )
            m_kde_init.assert_called_once()
            self.assertIn("registered KDE Plasma shortcuts", out_kde_init.getvalue())
            kde_tmux = kde_home / ".tmux.conf"
            self.assertTrue(kde_tmux.is_file())
            self.assertIn(cli_setup_mod._TMUX_SHORTCUT_MARKER, kde_tmux.read_text(encoding="utf-8"))

            # 5. KDE Plasma init when ONLY cancel conflicts suggests --cancel-binding / --no-cancel
            kde_home2 = Path(td) / "kde_home_cancel_conf"
            kde_home2.mkdir()
            kde_env2 = {**kde_env, "HOME": str(kde_home2)}
            out_kde_init_conf = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input._tmux.resolve_tmux_bin", return_value=""),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_kde_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [
                            {
                                "slot": "cancel",
                                "source": "External App",
                                "component": "ext.desktop",
                                "binding": "Shift+F9",
                            }
                        ],
                        "suggested_binding": "Meta+Shift+V",
                        "paths": [],
                    },
                ),
                mock.patch("sys.stdout", out_kde_init_conf),
            ):
                self.assertEqual(
                    cli_setup_mod._cmd_init(env=kde_env2, home_dir=kde_home2, setup_hotkey=True),
                    0,
                )
            init_conf_txt = out_kde_init_conf.getvalue()
            self.assertIn("--cancel-binding Meta+Shift+V", init_conf_txt)
            self.assertIn("--no-cancel", init_conf_txt)
            self.assertNotIn("--binding ", init_conf_txt)

    def test_doctor_kde_real_hotkey_status_and_no_gsettings_required(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            (home / ".agent-voice-input").mkdir()
            (home / ".agent-voice-input" / "config.toml").write_text("", encoding="utf-8")
            kde_info = _make_linux_probe(
                session_kind="wayland",
                desktop="kde",
                tools={
                    "ffmpeg": "/usr/bin/ffmpeg",
                    "pactl": "/usr/bin/pactl",
                    "wl_copy": "/usr/bin/wl-copy",
                    "xclip": "",
                    "xdotool": "",
                    "xprop": "",
                    "gdbus": "/usr/bin/gdbus",
                    "gsettings": "",
                    "tmux": "/usr/bin/tmux",
                    "pacat": "/usr/bin/pacat",
                    "pw_cat": "",
                },
                hotkey_status={
                    "ok": True,
                    "gdbus_available": True,
                    "configured": True,
                    "toggle": {"registered": True, "binding": "F9", "command": "/bin/avi", "command_valid": True},
                    "cancel": {"registered": True, "binding": "Shift+F9", "command": "/bin/avi", "command_valid": True},
                    "conflicts": [],
                },
            )
            out_ok = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=kde_info),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False}),
                mock.patch("sys.stdout", out_ok),
            ):
                cli_doctor_mod._cmd_doctor(Config(), {"HOME": str(home), "OPENAI_API_KEY": "sk-test"})
            txt_ok = out_ok.getvalue()
            self.assertIn("[hotkey]    OK KDE Plasma global shortcut (toggle=F9, cancel=Shift+F9)", txt_ok)
            self.assertNotIn("libglib2.0-bin", txt_ok)
            self.assertNotIn("gsettings", txt_ok)

            # Unconfigured KDE -> WARN + Fix + Next suggests hotkey setup && start
            kde_unreg = dict(
                kde_info,
                hotkey_status={
                    "ok": True,
                    "gdbus_available": True,
                    "configured": False,
                    "toggle": {},
                    "cancel": {},
                    "conflicts": [],
                },
            )
            out_warn = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=kde_unreg),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False}),
                mock.patch("sys.stdout", out_warn),
            ):
                cli_doctor_mod._cmd_doctor(Config(), {"HOME": str(home), "OPENAI_API_KEY": "sk-test"})
            txt_warn = out_warn.getvalue()
            self.assertIn("[hotkey]    WARN KDE Plasma global shortcut not registered yet", txt_warn)
            self.assertIn("Next: run 'agent-voice-input hotkey setup && agent-voice-input start'", txt_warn)

    def test_key_test_native_linux_and_once_headless_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            headless_env = {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": td}
            out_kt = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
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
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.daemon.create_platform") as m_plat,
                mock.patch("sys.stderr", err_once),
            ):
                rc_once = cli_run_mod._run_wav_or_live(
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
            # Simulate native Linux (non-WSL) even when running tests on a WSL2 host:
            # intercept install.sh's `/proc/version` probe via a PATH shim for `grep`.
            real_grep = shutil.which("grep") or "/usr/bin/grep"
            grep_shim = (
                "#!/bin/sh\n"
                'for arg in "$@"; do\n'
                '  [ "$arg" = "/proc/version" ] && exit 1\n'
                "done\n"
                f'exec {shlex.quote(real_grep)} "$@"\n'
            )
            (fake_bin / "grep").write_text(grep_shim, encoding="utf-8")
            (fake_bin / "grep").chmod(0o755)
            # Symlink minimal POSIX helpers needed by install.sh
            for helper in ("printf", "sed", "mktemp", "rm", "dirname"):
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

            # [P1-8] Bare Debian/Fedora headless containers (no DISPLAY/WAYLAND_DISPLAY) MUST hit exact CI assertions.
            headless_apt_env = {"HOME": str(root / "h"), "PATH": str(fake_bin)}
            p_deb = subprocess.run(
                ["/bin/sh", str(script), "--dry-run"], env=headless_apt_env, capture_output=True, text=True
            )
            self.assertEqual(p_deb.returncode, 0, p_deb.stderr)
            self.assertIn("Missing ffmpeg.", p_deb.stdout)
            self.assertIn("sudo apt update && sudo apt install -y ffmpeg", p_deb.stdout)

            # Bare Fedora headless container (dnf only, no apt-get, no ffmpeg)
            fake_bin_dnf = root / "bin_dnf"
            fake_bin_dnf.mkdir()
            (fake_bin_dnf / "uname").write_text("#!/bin/sh\necho Linux\n", encoding="utf-8")
            (fake_bin_dnf / "dnf").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (fake_bin_dnf / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for name in ("uname", "dnf", "uv"):
                (fake_bin_dnf / name).chmod(0o755)
            (fake_bin_dnf / "grep").write_text(grep_shim, encoding="utf-8")
            (fake_bin_dnf / "grep").chmod(0o755)
            for helper in ("printf", "sed", "mktemp", "rm", "dirname"):
                real = subprocess.run(["which", helper], capture_output=True, text=True).stdout.strip()
                if real and not (fake_bin_dnf / helper).exists():
                    os.symlink(real, fake_bin_dnf / helper)
            p_fed = subprocess.run(
                ["/bin/sh", str(script), "--dry-run"],
                env={"HOME": str(root / "h"), "PATH": str(fake_bin_dnf)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_fed.returncode, 0, p_fed.stderr)
            self.assertIn("Missing ffmpeg.", p_fed.stdout)
            self.assertIn("sudo dnf install -y ffmpeg", p_fed.stdout)

            # When all Wayland tools exist -> prints ready instead of sudo apt install
            for tool in ("ffmpeg", "pactl", "wl-copy", "gdbus", "tmux"):
                tp = fake_bin / tool
                tp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                tp.chmod(0o755)
            # KDE Plasma MUST NOT require gsettings (gdbus alone suffices)
            kde_wl_env = {**wl_env, "XDG_CURRENT_DESKTOP": "KDE"}
            p_kde_ready = subprocess.run(
                ["/bin/sh", str(script), "--dry-run"], env=kde_wl_env, capture_output=True, text=True
            )
            self.assertEqual(p_kde_ready.returncode, 0, p_kde_ready.stderr)
            self.assertIn("Host dependencies (wayland): ready", p_kde_ready.stdout)
            self.assertNotIn("libglib2.0-bin", p_kde_ready.stdout)

            # GNOME still requires gsettings in addition to gdbus
            gnome_wl_env = {**wl_env, "XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}
            p_gnome_miss = subprocess.run(
                ["/bin/sh", str(script), "--dry-run"], env=gnome_wl_env, capture_output=True, text=True
            )
            self.assertEqual(p_gnome_miss.returncode, 0, p_gnome_miss.stderr)
            self.assertIn("libglib2.0-bin", p_gnome_miss.stdout)

            gs_tp = fake_bin / "gsettings"
            gs_tp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            gs_tp.chmod(0o755)
            p_ready = subprocess.run(["/bin/sh", str(script), "--dry-run"], env=wl_env, capture_output=True, text=True)
            self.assertEqual(p_ready.returncode, 0, p_ready.stderr)
            self.assertIn("Host dependencies (wayland): ready", p_ready.stdout)
            self.assertNotIn("sudo apt install -y", p_ready.stdout)

    def test_wayland_once_file_and_retry_dry_run_skip_background_session_scan(self) -> None:
        """[P0-2] Wayland `once --file --dry-run` and `retry --dry-run` MUST NOT scan background sessions."""
        from agent_voice_input.asr_providers import AsrResult
        from agent_voice_input.audio_proc import AudioGateResult
        from agent_voice_input.refiner_core import RefinerResult
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory(prefix="avi-p02-") as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            app_home = home / ".agent-voice-input"
            app_home.mkdir()
            (app_home / "config.toml").write_text(
                '[refiner]\nprovider = "openai"\n',
                encoding="utf-8",
            )
            rt = root / "rt"
            rt.mkdir()
            failed_dir = rt / "failed"
            failed_dir.mkdir()
            wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
            wav_file = root / "sample.wav"
            wav_file.write_bytes(wav_bytes)
            (failed_dir / "20261201-010101-1.wav").write_bytes(wav_bytes)

            xdg = root / "xdg"
            xdg.mkdir()
            os.chmod(xdg, 0o700)
            wl_sock = xdg / "wayland-0"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(str(wl_sock))
                wl_env = {
                    "HOME": str(home),
                    "XDG_RUNTIME_DIR": str(xdg),
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                    "WAYLAND_DISPLAY": "wayland-0",
                    "XDG_SESSION_TYPE": "wayland",
                    "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
                    "GROQ_API_KEY": "gsk_test",
                    "OPENAI_API_KEY": "sk-test",
                }
                refine_calls: list[dict[str, object]] = []

                class _FakeAsr:
                    def transcribe(self, *_a, **_kw):
                        return AsrResult(text="hello world", provider="groq", model="whisper", latency_ms=5)

                    def close(self) -> None:
                        pass

                class _FakeRefiner:
                    def refine(self, raw_text, *, session=None, mode="agent", vocabulary_hints="", **_kw):
                        refine_calls.append(
                            {
                                "raw_text": raw_text,
                                "session": session,
                                "mode": mode,
                                "vocabulary_hints": vocabulary_hints,
                            }
                        )
                        return RefinerResult(
                            text="hello world",
                            provider="openai",
                            model="gpt-5-mini",
                            latency_ms=5,
                        )

                    def close(self) -> None:
                        pass

                fake_gate = AudioGateResult(
                    passed=True,
                    reason="ok",
                    wav_bytes=wav_bytes,
                    duration_sec=1.0,
                    voiced_sec=0.8,
                    rms_dbfs=-20.0,
                    gain_db=0.0,
                )

                for argv in (
                    ["once", "--file", str(wav_file), "--dry-run"],
                    ["once", "--file", str(wav_file), "--dry-run", "--title", ""],
                    ["retry", "--dry-run"],
                ):
                    refine_calls.clear()
                    out_buf = io.StringIO()
                    err_buf = io.StringIO()
                    with (
                        mock.patch("sys.platform", "linux"),
                        mock.patch("sys.platform", "linux"),
                        mock.patch.dict(os.environ, wl_env, clear=True),
                        mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                        mock.patch("agent_voice_input.daemon_pipeline._effective_is_wsl", return_value=False),
                        mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=fake_gate),
                        mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_FakeAsr()),
                        mock.patch("agent_voice_input.daemon_pipeline.create_refiner", return_value=_FakeRefiner()),
                        mock.patch.object(
                            SessionTracker,
                            "sync_session",
                            side_effect=AssertionError("MUST NOT scan background sessions on Wayland"),
                        ) as m_sync,
                        mock.patch("sys.stdout", out_buf),
                        mock.patch("sys.stderr", err_buf),
                    ):
                        rc = cli_mod.main(argv)
                    self.assertEqual(rc, 0, f"argv={argv} stderr={err_buf.getvalue()!r}")
                    self.assertEqual(m_sync.call_count, 0, f"argv={argv} called sync_session!")
                    self.assertEqual(len(refine_calls), 1)
                    self.assertEqual(refine_calls[0]["mode"], "general", f"argv={argv} got {refine_calls[0]!r}")
                    self.assertIsNone(refine_calls[0]["session"])
                    self.assertNotIn("SECRET_BG_REPO", str(refine_calls[0]["vocabulary_hints"]))
            finally:
                srv.close()

            # [P0-R2-2] Close and unlink the Wayland socket (e.g. stale tmux shell after desktop relogin):
            # detect_linux_session returns kind="inconsistent" ("wayland_socket_missing"), yet
            # once --file --dry-run and retry --dry-run MUST STILL fail-closed to general mode!
            wl_sock.unlink(missing_ok=True)
            stale_envs = (
                wl_env,  # WAYLAND_DISPLAY=wayland-0 (socket gone) + XDG_SESSION_TYPE=wayland
                {**{k: v for k, v in wl_env.items() if k != "WAYLAND_DISPLAY"}, "DISPLAY": ":0"},  # XDG_SESSION_TYPE=wayland + XWayland DISPLAY
            )
            for s_env in stale_envs:
                for argv in (
                    ["once", "--file", str(wav_file), "--dry-run"],
                    ["retry", "--dry-run"],
                ):
                    refine_calls.clear()
                    out_buf = io.StringIO()
                    err_buf = io.StringIO()
                    with (
                        mock.patch("sys.platform", "linux"),
                        mock.patch("sys.platform", "linux"),
                        mock.patch.dict(os.environ, s_env, clear=True),
                        mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                        mock.patch("agent_voice_input.daemon_pipeline._effective_is_wsl", return_value=False),
                        mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=fake_gate),
                        mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_FakeAsr()),
                        mock.patch("agent_voice_input.daemon_pipeline.create_refiner", return_value=_FakeRefiner()),
                        mock.patch.object(
                            SessionTracker,
                            "sync_session",
                            side_effect=AssertionError("MUST NOT scan background sessions on stale Wayland"),
                        ) as m_sync_stale,
                        mock.patch("sys.stdout", out_buf),
                        mock.patch("sys.stderr", err_buf),
                    ):
                        rc = cli_mod.main(argv)
                    self.assertEqual(rc, 0, f"stale Wayland argv={argv} stderr={err_buf.getvalue()!r}")
                    self.assertEqual(m_sync_stale.call_count, 0)
                    self.assertEqual(len(refine_calls), 1)
                    self.assertEqual(refine_calls[0]["mode"], "general")
                    self.assertIsNone(refine_calls[0]["session"])


if __name__ == "__main__":
    unittest.main()
