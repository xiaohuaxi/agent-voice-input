"""Offline unit tests for Tier 1 linux_env and Phase 1 Linux desktop platform primitives."""
from __future__ import annotations

from dataclasses import dataclass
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

from agent_voice_input import _tmux as tmux_mod  # noqa: E402
from agent_voice_input._tmux import (  # noqa: E402
    TmuxBufferDeliveryResult,
    deliver_via_tmux_buffer,
)
from agent_voice_input.app_scope import (  # noqa: E402
    LINUX_NO_CTRL_SHIFT_V_TERMINALS,
    LINUX_ONLY_TERMINALS,
    LINUX_TERMINALS,
    _is_windows_or_wsl_host,
    classify_window_category,
    is_dedicated_ssh_client_window,
    is_linux_no_ctrl_shift_v_terminal,
    is_linux_terminal_window,
    is_terminal_window,
)
from agent_voice_input.config import (  # noqa: E402
    DEFAULT_LINUX_TAIL_DRAIN_SEC,
    DEFAULT_MACOS_TAIL_DRAIN_SEC,
    DEFAULT_WSL_TAIL_DRAIN_SEC,
    AudioConfig,
    Config,
    ConfigError,
    load_config,
    validate_hotkey_for_platform,
)
from agent_voice_input.hud import format_copied_hud_text  # noqa: E402
from agent_voice_input.linux_env import (  # noqa: E402
    AVI_GNOME_CANCEL_PATH,
    AVI_GNOME_TOGGLE_PATH,
    DEFAULT_GNOME_CANCEL_BINDING,
    DEFAULT_GNOME_TOGGLE_BINDING,
    DEFAULT_KDE_CANCEL_BINDING,
    DEFAULT_KDE_TOGGLE_BINDING,
    KDE_CANCEL_COMPONENT,
    KDE_FALLBACK_BINDING_CANDIDATES,
    KDE_MANAGED_DESKTOP_MARKER,
    KDE_TOGGLE_COMPONENT,
    QT_ALT_MOD,
    QT_CTRL_MOD,
    QT_META_MOD,
    QT_SHIFT_MOD,
    X11_CONTROL_MASK,
    X11_MOD1_MASK,
    X11_MOD4_MASK,
    X11_SHIFT_MASK,
    PulseSourceInfo,
    detect_linux_desktop,
    detect_linux_session,
    escape_gvariant_string,
    filter_non_monitor_sources,
    find_gnome_binding_conflicts,
    format_gnome_accel_for_display,
    format_gsettings_str_list,
    format_gvariant_hints_dict,
    format_kde_accel_for_display,
    format_kde_desktop_entry,
    format_kde_exec_line,
    format_kde_key_sequence_tuple,
    format_kde_key_tuple,
    is_bluetooth_source,
    is_kde_no_such_component_error,
    is_kde_notification_throttled_error,
    is_local_x11_display,
    is_managed_kde_desktop_entry,
    is_monitor_source_name,
    is_x11_modifier_held,
    merge_gnome_custom_keybinding_paths,
    normalize_gnome_accel,
    normalize_kde_accel,
    parse_accel_to_qt_key,
    parse_desktop_exec_line,
    parse_gdbus_notify_id,
    parse_gsettings_str_list,
    parse_kde_action_list,
    parse_kde_shortcut_keys,
    parse_kde_shortcut_sequences,
    parse_pactl_default_source,
    parse_pactl_short_sources,
    parse_pactl_sources,
    parse_x11_keymap_held_modifiers,
    parse_xprop_active_window,
    parse_xprop_window_props,
    qt_key_sequence_to_display_label,
    qt_key_to_display_label,
    remove_gnome_custom_keybinding_paths,
    resolve_wayland_socket_path,
    resolve_x11_socket_path,
    select_pulse_input_source,
)
from agent_voice_input.ffmpeg_recorder import classify_ffmpeg_startup_error  # noqa: E402
from agent_voice_input.platform_common import (  # noqa: E402
    JsonlShimMixin,
    NoMicrophoneError,
)


@dataclass
class _Win:
    process: str = ""
    bundle_id: str = ""
    title: str = ""


class LinuxSessionDetectionTests(unittest.TestCase):
    def test_detect_linux_desktop_variants(self) -> None:
        self.assertEqual(detect_linux_desktop({"XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}), "gnome")
        self.assertEqual(detect_linux_desktop({"XDG_CURRENT_DESKTOP": "GNOME-Flashback:Unity"}), "gnome")
        self.assertEqual(detect_linux_desktop({"XDG_CURRENT_DESKTOP": "pop-gnome"}), "gnome")
        self.assertEqual(detect_linux_desktop({"XDG_CURRENT_DESKTOP": "KDE"}), "kde")
        self.assertEqual(detect_linux_desktop({"XDG_CURRENT_DESKTOP": "plasmawayland"}), "kde")
        self.assertEqual(detect_linux_desktop({"XDG_SESSION_DESKTOP": "gnome"}), "gnome")
        self.assertEqual(detect_linux_desktop({"XDG_SESSION_DESKTOP": "plasma"}), "kde")
        self.assertEqual(detect_linux_desktop({"XDG_CURRENT_DESKTOP": "XFCE"}), "other")
        self.assertEqual(detect_linux_desktop({}), "other")

    def test_display_and_wayland_socket_helpers(self) -> None:
        for good in (":0", ":1", ":0.0", ":99", "unix:0", "unix:1.0", " :2 "):
            self.assertTrue(is_local_x11_display(good), msg=good)
        for bad in ("", "localhost:10.0", "127.0.0.1:0", "host:0.0", ":abc", "unix:", ":0:1"):
            self.assertFalse(is_local_x11_display(bad), msg=bad)

        self.assertEqual(resolve_wayland_socket_path("", "/run/user/1000"), "")
        self.assertEqual(resolve_wayland_socket_path("wayland-0", ""), "")
        self.assertEqual(
            resolve_wayland_socket_path("wayland-0", "/run/user/1000"),
            "/run/user/1000/wayland-0",
        )
        self.assertEqual(
            resolve_wayland_socket_path("/tmp/custom-wayland-0", ""),
            "/tmp/custom-wayland-0",
        )
        self.assertEqual(resolve_x11_socket_path(":0"), "/tmp/.X11-unix/X0")
        self.assertEqual(resolve_x11_socket_path("unix:12.0"), "/tmp/.X11-unix/X12")
        self.assertEqual(resolve_x11_socket_path("localhost:10.0"), "")
        self.assertEqual(resolve_x11_socket_path(""), "")

        # X11 socket check (check_x11_socket=True) rejects stale DISPLAY when socket is missing
        x11_ok = detect_linux_session(
            {"DISPLAY": ":7", "XDG_SESSION_TYPE": "x11"},
            path_exists=lambda p: p == "/tmp/.X11-unix/X7",
            check_x11_socket=True,
        )
        self.assertEqual(x11_ok.kind, "x11")
        x11_missing = detect_linux_session(
            {"DISPLAY": ":99", "XDG_SESSION_TYPE": "x11"},
            path_exists=lambda _p: False,
            check_x11_socket=True,
        )
        self.assertEqual(x11_missing.kind, "inconsistent")
        self.assertEqual(x11_missing.reason, "x11_socket_missing")

    def test_detect_linux_session_priority_matrix(self) -> None:
        # 1. SSH overrides everything (including ssh -X and stale WAYLAND_DISPLAY)
        ssh_sess = detect_linux_session(
            {
                "SSH_CONNECTION": "10.0.0.2 50000 10.0.0.1 22",
                "DISPLAY": "localhost:10.0",
                "WAYLAND_DISPLAY": "wayland-0",
                "XDG_RUNTIME_DIR": "/run/user/1000",
                "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
            },
            path_exists=lambda _p: True,
        )
        self.assertEqual(ssh_sess.kind, "ssh")
        self.assertEqual(ssh_sess.desktop, "gnome")
        self.assertEqual(ssh_sess.reason, "ssh_session")

        ssh_tty = detect_linux_session({"SSH_TTY": "/dev/pts/2", "DISPLAY": ":0"})
        self.assertEqual(ssh_tty.kind, "ssh")

        # 2. Headless when both WAYLAND_DISPLAY and DISPLAY are absent
        headless = detect_linux_session({"XDG_SESSION_TYPE": "wayland"})
        self.assertEqual(headless.kind, "headless")
        self.assertEqual(headless.reason, "no_display")

        # 3. Wayland checked BEFORE XWayland DISPLAY
        wl_sess = detect_linux_session(
            {
                "WAYLAND_DISPLAY": "wayland-0",
                "DISPLAY": ":0",
                "XDG_RUNTIME_DIR": "/run/user/1000",
                "XDG_SESSION_TYPE": "wayland",
                "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
            },
            path_exists=lambda p: p == "/run/user/1000/wayland-0",
        )
        self.assertEqual(wl_sess.kind, "wayland")
        self.assertEqual(wl_sess.desktop, "gnome")
        self.assertEqual(wl_sess.wayland_display, "wayland-0")
        self.assertEqual(wl_sess.x11_display, ":0")

        # Wayland socket missing -> inconsistent (never silently downgrade to X11!)
        stale_wl = detect_linux_session(
            {
                "WAYLAND_DISPLAY": "wayland-0",
                "DISPLAY": ":0",
                "XDG_RUNTIME_DIR": "/run/user/1000",
                "XDG_SESSION_TYPE": "wayland",
            },
            path_exists=lambda _p: False,
        )
        self.assertEqual(stale_wl.kind, "inconsistent")
        self.assertEqual(stale_wl.reason, "wayland_socket_missing")

        # WAYLAND_DISPLAY conflicting with XDG_SESSION_TYPE=x11 or tty -> inconsistent
        for bad_st in ("x11", "tty"):
            conflict = detect_linux_session(
                {
                    "WAYLAND_DISPLAY": "wayland-0",
                    "XDG_RUNTIME_DIR": "/run/user/1000",
                    "XDG_SESSION_TYPE": bad_st,
                },
                path_exists=lambda _p: True,
            )
            self.assertEqual(conflict.kind, "inconsistent")
            self.assertIn(bad_st, conflict.reason)

        # 4. Local X11 (including startx from tty)
        x11_sess = detect_linux_session(
            {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11", "XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}
        )
        self.assertEqual(x11_sess.kind, "x11")
        self.assertEqual(x11_sess.x11_display, ":0")

        startx_sess = detect_linux_session({"DISPLAY": "unix:0", "XDG_SESSION_TYPE": "tty"})
        self.assertEqual(startx_sess.kind, "x11")

        # 5. X11 DISPLAY with XDG_SESSION_TYPE=wayland -> inconsistent
        x11_conflict = detect_linux_session({"DISPLAY": ":0", "XDG_SESSION_TYPE": "wayland"})
        self.assertEqual(x11_conflict.kind, "inconsistent")
        self.assertIn("wayland", x11_conflict.reason)

        # Remote DISPLAY without SSH_* -> inconsistent
        remote_disp = detect_linux_session({"DISPLAY": "localhost:10.0"})
        self.assertEqual(remote_disp.kind, "inconsistent")
        self.assertEqual(remote_disp.reason, "non_local_x11_display")


class PactlParsingTests(unittest.TestCase):
    def test_bluetooth_and_monitor_predicates(self) -> None:
        self.assertTrue(is_bluetooth_source("bluez_source.AA_BB_CC.handsfree_head_unit"))
        self.assertTrue(is_bluetooth_source("bluez_input.AA_BB_CC.0"))
        self.assertFalse(is_bluetooth_source("alsa_input.pci-0000_00_1f.3.analog-stereo"))
        self.assertTrue(is_monitor_source_name("alsa_output.pci.monitor"))
        self.assertFalse(is_monitor_source_name("alsa_input.usb.mono-fallback"))

    def test_parse_pactl_default_source(self) -> None:
        self.assertEqual(parse_pactl_default_source(""), "")
        self.assertEqual(parse_pactl_default_source("   \n  "), "")
        self.assertEqual(
            parse_pactl_default_source("alsa_input.usb-mic.mono-fallback\n"),
            "alsa_input.usb-mic.mono-fallback",
        )
        self.assertEqual(parse_pactl_default_source("@DEFAULT_SOURCE@\n"), "")
        pactl_info = (
            "Server String: /run/user/1000/pulse/native\n"
            "Server Name: PulseAudio (on PipeWire 1.0.5)\n"
            "Default Sink: alsa_output.pci.analog-stereo\n"
            "Default Source: bluez_input.11_22_33.0\n"
        )
        self.assertEqual(parse_pactl_default_source(pactl_info), "bluez_input.11_22_33.0")
        self.assertEqual(parse_pactl_default_source("Default Source: n/a\n"), "")
        self.assertEqual(parse_pactl_default_source("Server Name: PA\nDefault Sink: s0\n"), "")

    def test_parse_pactl_sources_and_short_sources_and_selection(self) -> None:
        self.assertEqual(parse_pactl_sources(""), ())
        self.assertEqual(parse_pactl_short_sources(""), ())

        full_out = (
            "Header noise: ignored\n"
            "Source #0\n"
            "\tState: SUSPENDED\n"
            "\tName: alsa_output.pci.analog-stereo.monitor\n"
            "\tDescription: Monitor of Built-in Audio Analog Stereo\n"
            "\tMonitor of Sink: alsa_output.pci.analog-stereo\n"
            "\tProperties:\n"
            "\t\tname: should_not_overwrite\n"
            "Source #1\n"
            "\tState: IDLE\n"
            "\tName: custom_loopback_source\n"
            "\tDescription: Loopback without suffix\n"
            "\tMonitor of Sink: null_sink\n"
            "Source #2\n"
            "\tState: SUSPENDED\n"
            "\tName: alsa_input.usb-mic.mono\n"
            "\tDescription: USB Microphone\n"
            "\tMonitor of Sink: n/a\n"
            "Source #3\n"
            "\tState: RUNNING\n"
            "\tName: bluez_input.AA_BB.0\n"
            "\tDescription: BT Headset\n"
            "\tMonitor of Sink: n/a\n"
        )
        sources = parse_pactl_sources(full_out)
        self.assertEqual(len(sources), 4)
        self.assertTrue(sources[0].is_monitor)
        self.assertEqual(sources[0].name, "alsa_output.pci.analog-stereo.monitor")
        self.assertTrue(sources[1].is_monitor)
        self.assertEqual(sources[1].monitor_of_sink, "null_sink")
        self.assertFalse(sources[2].is_monitor)
        self.assertFalse(sources[2].is_bluetooth)
        self.assertEqual(sources[2].state, "SUSPENDED")
        self.assertFalse(sources[3].is_monitor)
        self.assertTrue(sources[3].is_bluetooth)

        non_mon = filter_non_monitor_sources(sources)
        self.assertEqual([s.name for s in non_mon], ["alsa_input.usb-mic.mono", "bluez_input.AA_BB.0"])

        # Short format parsing (tab + space separated + malformed lines)
        short_out = (
            "\n"
            "malformed_single_col\n"
            "0\t\tdriver\n"
            "1\talsa_output.pci.monitor\tmodule-alsa\ts16le\tSUSPENDED\n"
            "2 bluez_source.AA.hfp module-bluez s16le\n"
        )
        short_srcs = parse_pactl_short_sources(short_out)
        self.assertEqual(len(short_srcs), 2)
        self.assertTrue(short_srcs[0].is_monitor)
        self.assertEqual(short_srcs[0].state, "SUSPENDED")
        self.assertTrue(short_srcs[1].is_bluetooth)
        self.assertEqual(short_srcs[1].state, "")

        # Source selection matrix
        sel, why = select_pulse_input_source(sources, configured_source="alsa_output.pci.analog-stereo.monitor")
        self.assertEqual(why, "configured")
        self.assertIsNotNone(sel)
        assert sel is not None
        self.assertEqual(sel.name, "alsa_output.pci.analog-stereo.monitor")

        sel_missing, why_missing = select_pulse_input_source(sources, configured_source="missing_dev")
        self.assertIsNone(sel_missing)
        self.assertEqual(why_missing, "configured_not_found")

        # Default is monitor -> strictly rejected unless allow_monitor=True
        sel_mon, why_mon = select_pulse_input_source(
            sources, default_source="alsa_output.pci.analog-stereo.monitor"
        )
        self.assertIsNone(sel_mon)
        self.assertEqual(why_mon, "default_is_monitor")

        sel_mon_ok, why_mon_ok = select_pulse_input_source(
            sources,
            default_source="alsa_output.pci.analog-stereo.monitor",
            allow_monitor=True,
        )
        self.assertEqual(why_mon_ok, "default")
        assert sel_mon_ok is not None
        self.assertEqual(sel_mon_ok.name, "alsa_output.pci.analog-stereo.monitor")

        # Default monitor name not even in source list -> still rejected
        sel_ghost_mon, why_ghost_mon = select_pulse_input_source(
            sources, default_source="ghost.monitor"
        )
        self.assertIsNone(sel_ghost_mon)
        self.assertEqual(why_ghost_mon, "default_is_monitor")

        # Default physical mic selected cleanly
        sel_def, why_def = select_pulse_input_source(sources, default_source="alsa_input.usb-mic.mono")
        self.assertEqual(why_def, "default")
        assert sel_def is not None
        self.assertEqual(sel_def.name, "alsa_input.usb-mic.mono")

        # Fallback prioritizes RUNNING over SUSPENDED
        sel_fb, why_fb = select_pulse_input_source(sources, default_source="")
        self.assertEqual(why_fb, "fallback_non_monitor")
        assert sel_fb is not None
        self.assertEqual(sel_fb.name, "bluez_input.AA_BB.0")

        # Only monitors present -> no_non_monitor_source
        only_mon = (PulseSourceInfo(name="null.monitor", state="IDLE", is_monitor=True),)
        sel_none, why_none = select_pulse_input_source(only_mon, default_source="")
        self.assertIsNone(sel_none)
        self.assertEqual(why_none, "no_non_monitor_source")


class GnomeGsettingsAndGdbusTests(unittest.TestCase):
    def test_gvariant_escaping_hints_and_gdbus_notify_id(self) -> None:
        self.assertEqual(
            escape_gvariant_string("O'Brien \\ path\nline\r\t\x00\x07\x7f中文"),
            "'O\\'Brien \\\\ path\\nline\\r\\t中文'",
        )
        self.assertEqual(format_gvariant_hints_dict({}), "@a{sv} {}")
        hints = format_gvariant_hints_dict(
            {
                "transient": True,
                "resident": False,
                "urgency": ("byte", 1),
                "timeout": 1200,
                "category": "device's",
            }
        )
        self.assertEqual(
            hints,
            "{'transient': <true>, 'resident': <false>, 'urgency': <byte 1>, "
            "'timeout': <int32 1200>, 'category': <'device\\'s'>}",
        )
        self.assertEqual(parse_gdbus_notify_id("(uint32 42,)"), 42)
        self.assertEqual(parse_gdbus_notify_id("(uint32 7)"), 7)
        self.assertIsNone(parse_gdbus_notify_id(""))
        self.assertIsNone(parse_gdbus_notify_id("Error: GDBus.Error"))

    def test_gsettings_list_parsing_formatting_and_idempotent_path_ops(self) -> None:
        self.assertEqual(parse_gsettings_str_list("@as []"), [])
        self.assertEqual(parse_gsettings_str_list("[]"), [])
        self.assertEqual(parse_gsettings_str_list("   "), [])
        self.assertEqual(parse_gsettings_str_list("not-a-list"), [])
        self.assertEqual(parse_gsettings_str_list("[unquoted]"), [])
        self.assertEqual(parse_gsettings_str_list("['unclosed]"), [])
        self.assertEqual(
            parse_gsettings_str_list(r"""['a\'b\\c\n\r\t', "two", ]"""),
            ["a'b\\c\n\r\t", "two"],
        )

        self.assertEqual(format_gsettings_str_list([]), "@as []")
        roundtrip = ["/org/gnome/custom0/", AVI_GNOME_TOGGLE_PATH]
        self.assertEqual(
            parse_gsettings_str_list(format_gsettings_str_list(roundtrip)),
            roundtrip,
        )

        existing = [
            "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0",
            "",
            "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom1/",
            "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/",
        ]
        owned = [AVI_GNOME_TOGGLE_PATH, AVI_GNOME_CANCEL_PATH, ""]
        merged1 = merge_gnome_custom_keybinding_paths(existing, owned)
        merged2 = merge_gnome_custom_keybinding_paths(merged1, owned)
        self.assertEqual(merged1, merged2)
        self.assertEqual(
            merged1,
            [
                "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/",
                "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom1/",
                AVI_GNOME_TOGGLE_PATH,
                AVI_GNOME_CANCEL_PATH,
            ],
        )

        removed = remove_gnome_custom_keybinding_paths(merged1, owned)
        self.assertEqual(
            removed,
            [
                "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/",
                "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom1/",
            ],
        )

    def test_gnome_accel_normalization_and_conflict_detection(self) -> None:
        self.assertEqual(normalize_gnome_accel(""), "")
        self.assertEqual(normalize_gnome_accel("disabled"), "")
        self.assertEqual(normalize_gnome_accel("<Super>"), "")
        self.assertEqual(normalize_gnome_accel("<>v"), "")
        self.assertEqual(normalize_gnome_accel("<Unclosed"), "")
        self.assertEqual(normalize_gnome_accel("<Super>a<Alt>"), "")

        self.assertEqual(DEFAULT_GNOME_TOGGLE_BINDING, "F9")
        self.assertEqual(DEFAULT_GNOME_CANCEL_BINDING, "<Shift>F9")
        self.assertEqual(normalize_gnome_accel(DEFAULT_GNOME_TOGGLE_BINDING), "F9")
        self.assertEqual(normalize_gnome_accel("f9"), "F9")
        self.assertEqual(normalize_gnome_accel(DEFAULT_GNOME_CANCEL_BINDING), "<Shift>F9")
        self.assertEqual(normalize_gnome_accel("<shift>f9"), "<Shift>F9")
        self.assertEqual(normalize_gnome_accel("<Super><Alt>v"), "<Alt><Super>v")
        self.assertEqual(normalize_gnome_accel("<Mod4><Mod1>V"), "<Alt><Super>v")
        self.assertEqual(normalize_gnome_accel("<Meta><Alt>v"), "<Alt><Super>v")
        self.assertEqual(normalize_gnome_accel("<Primary><Shift>Esc"), "<Control><Shift>Escape")
        self.assertEqual(normalize_gnome_accel("<Ctrl>f12"), "<Control>F12")
        self.assertEqual(normalize_gnome_accel("<CustomMod>1"), "<CustomMod>1")
        self.assertEqual(normalize_gnome_accel("<Super><Alt>x"), "<Alt><Super>x")

        existing = {
            "shell/toggle-message-tray": ["<Super>v"],
            "custom/user0": ["<Mod1><Meta>V", "disabled"],
            "wm/close": ["<Alt>F4"],
            "custom/user1": ["f9"],
            "custom/user2": ["<shift>f9"],
        }
        self.assertEqual(
            find_gnome_binding_conflicts("F9", existing),
            [("custom/user1", "f9")],
        )
        self.assertEqual(
            find_gnome_binding_conflicts("<Shift>F9", existing),
            [("custom/user2", "<shift>f9")],
        )
        self.assertEqual(find_gnome_binding_conflicts("F10", existing), [])
        self.assertEqual(
            find_gnome_binding_conflicts("<Super><Alt>v", existing),
            [("custom/user0", "<Mod1><Meta>V")],
        )
        self.assertEqual(find_gnome_binding_conflicts("<Super><Alt>x", existing), [])
        self.assertEqual(find_gnome_binding_conflicts("disabled", existing), [])

    def test_format_gnome_accel_for_display(self) -> None:
        self.assertEqual(format_gnome_accel_for_display("F9"), "F9")
        self.assertEqual(format_gnome_accel_for_display("f9"), "F9")
        self.assertEqual(format_gnome_accel_for_display("<Shift>F9"), "Shift+F9")
        self.assertEqual(format_gnome_accel_for_display("<Super>z"), "Super+Z")
        self.assertEqual(format_gnome_accel_for_display("<Super><Alt>v"), "Super+Alt+V")
        self.assertEqual(format_gnome_accel_for_display("<Primary><Alt>v"), "Ctrl+Alt+V")
        self.assertEqual(format_gnome_accel_for_display("<Control><Shift>space"), "Ctrl+Shift+Space")
        self.assertEqual(format_gnome_accel_for_display("<Alt>Esc"), "Alt+Escape")
        self.assertEqual(format_gnome_accel_for_display("<CustomMod>1"), "CustomMod+1")
        for bad in ("", "   ", "disabled", "<Super>", "<>v", "<Unclosed", "<Super>a<Alt>"):
            self.assertEqual(format_gnome_accel_for_display(bad), "", msg=bad)

    def test_kde_accel_qt_key_conversion_and_four_element_tuple(self) -> None:
        self.assertEqual(KDE_TOGGLE_COMPONENT, "agent-voice-input-toggle.desktop")
        self.assertEqual(KDE_CANCEL_COMPONENT, "agent-voice-input-cancel.desktop")
        self.assertEqual(DEFAULT_KDE_TOGGLE_BINDING, "F9")
        self.assertEqual(DEFAULT_KDE_CANCEL_BINDING, "Shift+F9")
        self.assertNotIn("Meta+V", KDE_FALLBACK_BINDING_CANDIDATES)
        self.assertNotIn("Ctrl+Alt+V", KDE_FALLBACK_BINDING_CANDIDATES)

        # Spike-verified exact Qt codes
        self.assertEqual(parse_accel_to_qt_key("F9"), 16777272)
        self.assertEqual(parse_accel_to_qt_key("f9"), 16777272)
        self.assertEqual(parse_accel_to_qt_key("<Shift>F9"), 50331704)
        self.assertEqual(parse_accel_to_qt_key("Shift+F9"), 50331704)
        self.assertEqual(parse_accel_to_qt_key("F1"), 0x01000030)
        self.assertEqual(parse_accel_to_qt_key("F24"), 0x01000030 + 23)

        # Modifiers (GTK & Qt & mixed), letters, digits, named keys, and common symbols
        meta_shift_v = QT_META_MOD | QT_SHIFT_MOD | ord("V")
        self.assertEqual(parse_accel_to_qt_key("<Super><Shift>v"), meta_shift_v)
        self.assertEqual(parse_accel_to_qt_key("Meta+Shift+V"), meta_shift_v)
        self.assertEqual(parse_accel_to_qt_key("Shift+Win+v"), meta_shift_v)
        self.assertEqual(parse_accel_to_qt_key("<Primary><Alt>Space"), QT_CTRL_MOD | QT_ALT_MOD | 0x20)
        self.assertEqual(parse_accel_to_qt_key("<Control>9"), QT_CTRL_MOD | ord("9"))
        self.assertEqual(parse_accel_to_qt_key("Ctrl++"), QT_CTRL_MOD | ord("+"))
        self.assertEqual(parse_accel_to_qt_key("+"), ord("+"))
        self.assertEqual(parse_accel_to_qt_key("Alt+-"), QT_ALT_MOD | ord("-"))
        self.assertEqual(parse_accel_to_qt_key("Ctrl+,"), QT_CTRL_MOD | ord(","))
        self.assertEqual(parse_accel_to_qt_key("Ctrl+Esc"), QT_CTRL_MOD | 0x01000000)

        # Strictly 4-element tuple (REDLINE: prevents KF5 KCrash)
        self.assertEqual(format_kde_key_tuple(16777272), "([16777272, 0, 0, 0],)")
        self.assertEqual(format_kde_key_tuple(50331704), "([50331704, 0, 0, 0],)")
        self.assertEqual(
            format_kde_key_sequence_tuple((QT_CTRL_MOD | ord("K"), QT_CTRL_MOD | ord("C"))),
            f"([{QT_CTRL_MOD | ord('K')}, {QT_CTRL_MOD | ord('C')}, 0, 0],)",
        )
        for bad_qt in (0, -1, True, False, "16777272"):
            with self.assertRaises(ValueError):
                format_kde_key_tuple(bad_qt)  # type: ignore[arg-type]
        for bad_seq in ((), (1, 2, 3, 4, 5), (16777272, 0)):
            with self.assertRaises(ValueError):
                format_kde_key_sequence_tuple(bad_seq)

        # Display label & normalization round-trips (incl. fallback_hex and multi-chord)
        self.assertEqual(qt_key_to_display_label(16777272), "F9")
        self.assertEqual(qt_key_to_display_label(50331704), "Shift+F9")
        self.assertEqual(qt_key_to_display_label(meta_shift_v), "Meta+Shift+V")
        self.assertEqual(
            qt_key_to_display_label(QT_META_MOD | QT_CTRL_MOD | QT_ALT_MOD | QT_SHIFT_MOD | ord("9")),
            "Meta+Ctrl+Alt+Shift+9",
        )
        self.assertEqual(qt_key_to_display_label(QT_CTRL_MOD | 0x20), "Ctrl+Space")
        self.assertEqual(qt_key_to_display_label(QT_ALT_MOD | ord("-")), "Alt+-")
        self.assertEqual(qt_key_to_display_label(0), "")
        self.assertEqual(qt_key_to_display_label(-5), "")
        self.assertEqual(qt_key_to_display_label(True), "")  # type: ignore[arg-type]
        self.assertEqual(qt_key_to_display_label(0x01009999), "")
        self.assertEqual(qt_key_to_display_label(0x01000080, fallback_hex=True), "0x1000080")
        self.assertEqual(
            qt_key_to_display_label(QT_CTRL_MOD | 0x01000080, fallback_hex=True),
            "Ctrl+0x1000080",
        )
        self.assertEqual(qt_key_to_display_label(QT_CTRL_MOD, fallback_hex=True), f"0x{QT_CTRL_MOD:x}")
        self.assertEqual(
            qt_key_sequence_to_display_label((QT_CTRL_MOD | ord("K"), QT_CTRL_MOD | ord("C"))),
            "Ctrl+K, Ctrl+C",
        )
        self.assertEqual(qt_key_sequence_to_display_label((0x01000080,)), "0x1000080")
        self.assertEqual(qt_key_sequence_to_display_label(()), "")

        self.assertEqual(normalize_kde_accel("<Super><Shift>v"), "Meta+Shift+V")
        self.assertEqual(normalize_kde_accel("<Shift>f9"), "Shift+F9")
        self.assertEqual(format_kde_accel_for_display("<Primary><Alt>f9"), "Ctrl+Alt+F9")
        self.assertEqual(normalize_kde_accel("bad+key"), "")

        # Non-ASCII digits in function key names (e.g. F²) MUST NOT raise ValueError
        self.assertEqual(normalize_gnome_accel("<Super>F²"), "<Super>f²")
        self.assertEqual(normalize_gnome_accel("F²"), "f²")

        # Invalid / malformed / unsupported accelerators
        for bad in (
            "",
            "   ",
            "disabled",
            "none",
            "<Unclosed",
            "<Hyper>a",
            "<Super>",
            "<Super>a<Alt>",
            "+F9",
            "Ctrl+",
            "Ctrl+++",
            "++",
            "Ctrl+ +A",
            "Ctrl+ +",
            "UnknownMod+A",
            "F0",
            "F25",
            "F²",
            "Ctrl+F²",
            "Ctrl+K, Ctrl+C",
            "Ctrl+NotAKey",
        ):
            self.assertIsNone(parse_accel_to_qt_key(bad), msg=bad)
            self.assertEqual(format_kde_accel_for_display(bad), "", msg=bad)

    def test_kde_desktop_entry_exec_serialization_and_parsers(self) -> None:
        exec_line = format_kde_exec_line(
            [
                "/usr/bin/env",
                "AGENT_VOICE_INPUT_HOME=/tmp/dir with space/a'b",
                "/home/u/.local/bin/agent-voice-input",
                "toggle",
                "--desktop-hotkey",
            ]
        )
        self.assertEqual(
            exec_line,
            '/usr/bin/env "AGENT_VOICE_INPUT_HOME=/tmp/dir with space/a\'b" '
            "/home/u/.local/bin/agent-voice-input toggle --desktop-hotkey",
        )

        # Fail-fast on empty argv, empty token, %, \, ", `, $, control chars
        for bad_argv in (
            [],
            [""],
            ["/usr/bin/avi", "bad%f"],
            ["/usr/bin/avi", "bad\\slash"],
            ["/usr/bin/avi", 'bad"quote'],
            ["/usr/bin/avi", "bad`tick"],
            ["/usr/bin/avi", "bad$var"],
            ["/usr/bin/avi", "bad\nline"],
            ["/usr/bin/avi", "bad\x7fdel"],
        ):
            with self.assertRaises(ValueError, msg=repr(bad_argv)):
                format_kde_exec_line(bad_argv)

        desktop_txt = format_kde_desktop_entry(
            name="Agent Voice Input (Toggle)",
            exec_line=exec_line,
        )
        self.assertIn("Type=Application", desktop_txt)
        self.assertIn("NoDisplay=true", desktop_txt)
        self.assertIn("StartupNotify=false", desktop_txt)
        self.assertIn(KDE_MANAGED_DESKTOP_MARKER, desktop_txt)
        self.assertNotIn("X-KDE-Shortcuts", desktop_txt)
        self.assertTrue(is_managed_kde_desktop_entry(desktop_txt))
        self.assertEqual(parse_desktop_exec_line(desktop_txt), exec_line)

        # Stop parsing at subsequent sections; ignore comments & non-KV lines
        multi_sec = (
            "# leading comment\n"
            "[Other Section]\n"
            "X-AgentVoiceInput-Managed=1\n"
            "[Desktop Entry]\n"
            "# comment\n"
            "not-a-kv-line\n"
            "Exec=/usr/bin/avi toggle\n"
            "[Desktop Action Extra]\n"
            "Exec=/usr/bin/other\n"
            "X-AgentVoiceInput-Managed=1\n"
        )
        self.assertFalse(is_managed_kde_desktop_entry(multi_sec))
        self.assertEqual(parse_desktop_exec_line(multi_sec), "/usr/bin/avi toggle")

        for bad_name, bad_exec in (
            ("", "/bin/true"),
            ("bad\nname", "/bin/true"),
            ("ok", ""),
            ("ok", "/bin/true\r\nX-KDE-Shortcuts=F9"),
        ):
            with self.assertRaises(ValueError):
                format_kde_desktop_entry(name=bad_name, exec_line=bad_exec)

    def test_kde_gdbus_output_and_error_parsers(self) -> None:
        self.assertIsNone(parse_kde_action_list("(@as [],)"))
        self.assertIsNone(parse_kde_action_list("([],)"))
        self.assertIsNone(parse_kde_action_list("(['only', 'two'],)"))
        self.assertIsNone(parse_kde_action_list("(['', '_launch', 'A', 'B'],)"))
        self.assertEqual(
            parse_kde_action_list(
                "(['fake-external.desktop', '_launch', 'Fake External App', 'Fake External App'],)"
            ),
            ("fake-external.desktop", "_launch", "Fake External App", "Fake External App"),
        )
        self.assertEqual(
            parse_kde_action_list("['comp.desktop', '_launch', 'Comp', 'Launch']"),
            ("comp.desktop", "_launch", "Comp", "Launch"),
        )

        # shortcutKeys MUST filter [0, 0, 0, 0] and <=0 placeholder items
        self.assertEqual(parse_kde_shortcut_keys("(@a(ai) [],)"), [])
        self.assertEqual(parse_kde_shortcut_keys("([([0, 0, 0, 0],)],)"), [])
        self.assertEqual(parse_kde_shortcut_keys("([([-1, 0, 0, 0],)],)"), [])
        self.assertEqual(parse_kde_shortcut_keys("([([],)],)"), [])
        self.assertEqual(parse_kde_shortcut_keys("([([bad, 0, 0, 0],)],)"), [])
        self.assertEqual(parse_kde_shortcut_keys("([([16777272, 0, 0, 0],)],)"), [16777272])
        self.assertEqual(
            parse_kde_shortcut_keys(
                "([([16777272, 0, 0, 0],), ([0, 0, 0, 0],), ([16777273, 0, 0, 0],)],)"
            ),
            [16777272, 16777273],
        )
        # Multi-chord sequences preserve all positive strokes (up to 4)
        k_ctrl_k = QT_CTRL_MOD | ord("K")
        k_ctrl_c = QT_CTRL_MOD | ord("C")
        self.assertEqual(
            parse_kde_shortcut_sequences(
                f"([([{k_ctrl_k}, {k_ctrl_c}, 0, 0],), ([0, 0, 0, 0],), ([1, 2, 3, 4],)],)"
            ),
            [(k_ctrl_k, k_ctrl_c), (1, 2, 3, 4)],
        )

        self.assertTrue(
            is_kde_no_such_component_error(
                "Error: GDBus.Error:org.kde.kglobalaccel.NoSuchComponent: Component not found"
            )
        )
        self.assertFalse(is_kde_no_such_component_error("org.freedesktop.DBus.Error.ServiceUnknown"))

        self.assertTrue(
            is_kde_notification_throttled_error(
                "Error: GDBus.Error:org.freedesktop.Notifications.Error.ExcessNotificationGeneration: ..."
            )
        )
        self.assertFalse(is_kde_notification_throttled_error("org.freedesktop.DBus.Error.NoReply"))


class XpropAndModifierTests(unittest.TestCase):
    def test_parse_xprop_active_window_and_window_props(self) -> None:
        self.assertEqual(parse_xprop_active_window(""), 0)
        self.assertEqual(parse_xprop_active_window("_NET_ACTIVE_WINDOW:  not found."), 0)
        self.assertEqual(
            parse_xprop_active_window("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0"),
            0,
        )
        self.assertEqual(
            parse_xprop_active_window("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2400007"),
            0x2400007,
        )

        # Full EWMH xprop output (prefers _NET_WM_NAME over WM_NAME)
        ewmh_out = (
            "_NET_WM_PID(CARDINAL) = 7133\n"
            'WM_CLASS(STRING) = "xterm", "XTerm"\n'
            '_NET_WM_NAME(UTF8_STRING) = "AVI-OSC2-Title-中文"\n'
            'WM_NAME(COMPOUND_TEXT) = "Fallback Title"\n'
        )
        props = parse_xprop_window_props(ewmh_out, xid=0x2400007)
        self.assertEqual(props.xid, 0x2400007)
        self.assertEqual(props.pid, 7133)
        self.assertEqual(props.wm_class_instance, "xterm")
        self.assertEqual(props.wm_class, "XTerm")
        self.assertEqual(props.title, "AVI-OSC2-Title-中文")
        self.assertEqual(props.net_wm_name, "AVI-OSC2-Title-中文")
        self.assertEqual(props.wm_name, "Fallback Title")

        # xterm -T only writes WM_NAME while _NET_WM_NAME is not found
        xterm_t_out = (
            "_NET_WM_PID(CARDINAL) = not_a_num\n"
            'WM_CLASS(STRING) = "kitty"\n'
            "_NET_WM_NAME:  not found.\n"
            'WM_NAME(STRING) = "xterm \\"quoted\\"\\n\\t\\\\title"\n'
        )
        props_fb = parse_xprop_window_props(xterm_t_out, xid=123)
        self.assertEqual(props_fb.pid, 0)
        self.assertEqual(props_fb.wm_class_instance, "kitty")
        self.assertEqual(props_fb.wm_class, "kitty")
        self.assertEqual(props_fb.net_wm_name, "")
        self.assertEqual(props_fb.title, 'xterm "quoted"\n\t\\title')

        # Unquoted / empty values stay empty cleanly
        empty_props = parse_xprop_window_props(
            "_NET_WM_NAME(UTF8_STRING) = unquoted\nWM_CLASS(STRING) = \nWM_NAME(STRING) = \n"
        )
        self.assertEqual(empty_props.title, "")
        self.assertEqual(empty_props.wm_class, "")

    def test_x11_modifier_helpers(self) -> None:
        # CapsLock (0x02) and NumLock (0x10) must NOT count as held modifiers
        self.assertFalse(is_x11_modifier_held(0))
        self.assertFalse(is_x11_modifier_held(0x02 | 0x10))
        for mask in (X11_SHIFT_MASK, X11_CONTROL_MASK, X11_MOD1_MASK, X11_MOD4_MASK):
            self.assertTrue(is_x11_modifier_held(mask))

        km = bytearray(32)
        # Set keycode 37 (Control_L) and 64 (Alt_L)
        km[37 >> 3] |= 1 << (37 & 7)
        km[64 >> 3] |= 1 << (64 & 7)
        held = parse_x11_keymap_held_modifiers(
            km,
            {"ctrl": (37, 105), "alt": (64, 108), "super": (133, 999)},
        )
        self.assertEqual(held, frozenset({"ctrl", "alt"}))
        self.assertEqual(parse_x11_keymap_held_modifiers(b"\xff" * 16, {"ctrl": (37,)}), frozenset())


class Phase1PrimitivesTests(unittest.TestCase):
    def test_app_scope_linux_terminals_and_kitty_fix(self) -> None:
        self.assertIn("gnome-terminal-server", LINUX_ONLY_TERMINALS)
        self.assertIn("kitty", LINUX_TERMINALS)
        self.assertIn("xterm", LINUX_NO_CTRL_SHIFT_V_TERMINALS)
        self.assertNotIn("kate", LINUX_TERMINALS)
        self.assertNotIn("kdevelop", LINUX_TERMINALS)
        self.assertFalse(is_linux_terminal_window(_Win(process="kate", bundle_id="org.kde.kate")))
        self.assertFalse(is_linux_terminal_window(_Win(process="kdevelop", bundle_id="org.kde.kdevelop")))
        self.assertEqual(
            classify_window_category(_Win(process="kate", bundle_id="org.kde.kate"), is_terminal=is_linux_terminal_window),
            "coding_gui",
        )
        self.assertEqual(
            classify_window_category(_Win(process="kdevelop", bundle_id="org.kde.kdevelop"), is_terminal=is_linux_terminal_window),
            "coding_gui",
        )

        self.assertTrue(is_linux_terminal_window(_Win(process="gnome-terminal-server")))
        self.assertTrue(is_linux_terminal_window(_Win(process="python3", bundle_id="terminator")))
        self.assertTrue(is_linux_terminal_window(_Win(process="kgx", bundle_id="org.gnome.Console")))
        self.assertFalse(is_linux_terminal_window(_Win(process="firefox", bundle_id="firefox")))
        self.assertTrue(is_terminal_window(_Win(process="ptyxis")))

        self.assertTrue(is_linux_no_ctrl_shift_v_terminal(_Win(process="xterm")))
        self.assertTrue(is_linux_no_ctrl_shift_v_terminal(_Win(process="foo", bundle_id="URxvt")))
        self.assertFalse(is_linux_no_ctrl_shift_v_terminal(_Win(process="gnome-terminal-server")))

        # _is_windows_or_wsl_host branches
        self.assertTrue(_is_windows_or_wsl_host(platform_name="win32"))
        self.assertFalse(_is_windows_or_wsl_host(platform_name="darwin"))
        self.assertTrue(_is_windows_or_wsl_host(platform_name="linux", env={"WSL_DISTRO_NAME": "Ubuntu"}))
        with tempfile.TemporaryDirectory() as td:
            wsl_rel = Path(td) / "osrelease_wsl"
            wsl_rel.write_text("5.15.146.1-microsoft-standard-WSL2\n", encoding="utf-8")
            self.assertTrue(
                _is_windows_or_wsl_host(platform_name="linux", env={}, osrelease_path=wsl_rel)
            )
            linux_rel = Path(td) / "osrelease_linux"
            linux_rel.write_text("5.15.0-179-generic\n", encoding="utf-8")
            self.assertFalse(
                _is_windows_or_wsl_host(platform_name="linux", env={}, osrelease_path=linux_rel)
            )
            self.assertFalse(
                _is_windows_or_wsl_host(
                    platform_name="linux", env={}, osrelease_path=Path(td) / "missing"
                )
            )

        # Native Linux kitty MUST NOT be misclassified as Windows KiTTY SSH client!
        linux_kitty_bare = _Win(process="kitty", title="zsh")
        linux_kitty_cls = _Win(process="kitty", bundle_id="kitty", title="zsh")
        win_kitty_exe = _Win(process="kitty.exe", title="devbox")
        self.assertFalse(is_dedicated_ssh_client_window(linux_kitty_cls, is_macos=False))
        self.assertFalse(is_dedicated_ssh_client_window(linux_kitty_bare, is_windows=False))
        self.assertTrue(is_dedicated_ssh_client_window(linux_kitty_bare, is_windows=True))
        self.assertTrue(is_dedicated_ssh_client_window(win_kitty_exe, is_macos=False))
        self.assertTrue(is_dedicated_ssh_client_window(win_kitty_exe, is_macos=True))
        self.assertFalse(is_dedicated_ssh_client_window(linux_kitty_bare, is_macos=True))
        with mock.patch("agent_voice_input.app_scope._is_windows_or_wsl_host", return_value=False):
            self.assertFalse(is_dedicated_ssh_client_window(linux_kitty_bare, is_macos=False))
        with mock.patch("agent_voice_input.app_scope._is_windows_or_wsl_host", return_value=True):
            self.assertTrue(is_dedicated_ssh_client_window(linux_kitty_bare, is_macos=False))
        self.assertEqual(
            classify_window_category(linux_kitty_cls, is_terminal=is_linux_terminal_window),
            "terminal",
        )

    def test_config_linux_source_tail_drain_and_hotkey_validation(self) -> None:
        self.assertEqual(DEFAULT_LINUX_TAIL_DRAIN_SEC, 0.20)
        self.assertEqual(DEFAULT_MACOS_TAIL_DRAIN_SEC, 0.20)
        self.assertEqual(DEFAULT_WSL_TAIL_DRAIN_SEC, 0.65)

        au = AudioConfig()
        self.assertEqual(au.linux_source, "default")
        self.assertEqual(au.effective_tail_drain_sec(platform="linux"), 0.20)
        self.assertEqual(au.effective_tail_drain_sec(platform="ubuntu"), 0.20)
        self.assertEqual(au.effective_tail_drain_sec(platform="darwin"), 0.20)
        self.assertEqual(au.effective_tail_drain_sec(platform="wsl"), 0.65)
        self.assertEqual(au.effective_tail_drain_sec(macos=True), 0.20)
        self.assertEqual(au.effective_tail_drain_sec(macos=False), 0.65)
        self.assertEqual(AudioConfig(tail_drain_sec=0.33).effective_tail_drain_sec(platform="linux"), 0.33)

        # Hotkey validation for native Linux accepts defaults and rejects macOS-only Fn
        self.assertEqual(validate_hotkey_for_platform("RControl", "linux"), "RControl")
        self.assertEqual(validate_hotkey_for_platform("F24", "ubuntu"), "F24")
        with self.assertRaises(ConfigError):
            validate_hotkey_for_platform("Fn", "linux")

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg_dir = home / ".agent-voice-input"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.toml").write_text(
                '[audio]\nlinux_source = "alsa_input.usb.mono"\n',
                encoding="utf-8",
            )
            cfg, _ = load_config(
                env={"HOME": td, "AGENT_VOICE_INPUT_AUDIO_LINUX_SOURCE": "ignored_env"},
                home_dir=home,
            )
            self.assertEqual(cfg.audio.linux_source, "alsa_input.usb.mono")

            (cfg_dir / "config.toml").write_text('[audio]\nlinux_source = "   "\n', encoding="utf-8")
            with self.assertRaises(ConfigError) as ctx:
                load_config(env={"HOME": td}, home_dir=home)
            self.assertIn("audio.linux_source", str(ctx.exception))

    def test_hud_manual_paste_copy(self) -> None:
        zh_mp = format_copied_hud_text("manual_paste", "zh")
        en_mp = format_copied_hud_text("manual_paste", "en")
        self.assertIn("Ctrl+Shift+V", zh_mp)
        self.assertIn("Ctrl+V", zh_mp)
        self.assertIn("Ctrl+Shift+V", en_mp)
        self.assertEqual(format_copied_hud_text("focus_unknown", "zh"), zh_mp)
        self.assertEqual(format_copied_hud_text("focus_unknown", "en"), en_mp)

    def test_shared_deliver_via_tmux_buffer_and_deadlines(self) -> None:
        calls: list[list[str]] = []

        def _ok_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        res_ok = deliver_via_tmux_buffer(
            ["/usr/bin/tmux", "-S", "/tmp/t.sock"],
            "hello tmux",
            seq_id=7,
            target_pane="%3",
            env={"LANG": "C.UTF-8"},
            run_fn=_ok_run,
        )
        self.assertIsInstance(res_ok, TmuxBufferDeliveryResult)
        self.assertTrue(res_ok.ok)
        self.assertFalse(res_ok.definitely_not_pasted)
        self.assertFalse(res_ok.outcome_unknown)
        self.assertEqual(len(calls), 2)
        self.assertIn("load-buffer", calls[0])
        self.assertEqual(calls[1][-2:], ["-t", "%3"])

        # Deadline already expired before load -> zero calls, definitely_not_pasted=True
        calls.clear()
        clock = [100.0]
        with mock.patch.object(tmux_mod.time, "monotonic", side_effect=lambda: clock[0]):
            res_exp = deliver_via_tmux_buffer(
                ["/usr/bin/tmux"],
                "expired",
                seq_id=8,
                deadline=100.02,
                run_fn=_ok_run,
            )
        self.assertEqual(res_exp.status, "deadline_exceeded")
        self.assertTrue(res_exp.definitely_not_pasted)
        self.assertEqual(calls, [])

        # Deadline expires between load-buffer and paste-buffer -> cleans up buffer, definitely_not_pasted=True
        calls.clear()
        clock[0] = 200.0

        def _slow_load_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if "load-buffer" in cmd:
                clock[0] += 0.98
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(tmux_mod.time, "monotonic", side_effect=lambda: clock[0]):
            res_mid = deliver_via_tmux_buffer(
                ["/usr/bin/tmux"],
                "mid-expire",
                seq_id=9,
                deadline=201.0,
                run_fn=_slow_load_run,
            )
        self.assertEqual(res_mid.status, "deadline_exceeded")
        self.assertTrue(res_mid.definitely_not_pasted)
        self.assertEqual([c[1] for c in calls], ["load-buffer", "delete-buffer"])

        # load-buffer failure (rc=1 / OSError / TimeoutExpired)
        calls.clear()
        res_lrc = deliver_via_tmux_buffer(
            ["/usr/bin/tmux"],
            "x",
            seq_id=10,
            run_fn=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", ""),
        )
        self.assertEqual(res_lrc.status, "load_failed")
        self.assertTrue(res_lrc.definitely_not_pasted)

        res_los = deliver_via_tmux_buffer(
            ["/usr/bin/tmux"],
            "x",
            seq_id=11,
            run_fn=mock.Mock(side_effect=OSError("no tmux")),
        )
        self.assertEqual(res_los.status, "load_failed")
        self.assertTrue(res_los.definitely_not_pasted)

        calls.clear()

        def _load_timeout_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if "load-buffer" in cmd:
                raise subprocess.TimeoutExpired(cmd, 1.0)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        res_lto = deliver_via_tmux_buffer(
            ["/usr/bin/tmux"], "x", seq_id=12, run_fn=_load_timeout_run
        )
        self.assertEqual(res_lto.status, "load_failed")
        self.assertEqual([c[1] for c in calls], ["load-buffer", "delete-buffer"])

        # paste-buffer timeout -> paste_timeout_unknown (outcome_unknown=True) + cleanup
        calls.clear()

        def _paste_timeout_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if "paste-buffer" in cmd:
                raise subprocess.TimeoutExpired(cmd, 1.0)
            if "delete-buffer" in cmd:
                raise OSError("cleanup ignored")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        res_pto = deliver_via_tmux_buffer(
            ["/usr/bin/tmux"], "x", seq_id=13, run_fn=_paste_timeout_run
        )
        self.assertEqual(res_pto.status, "paste_timeout_unknown")
        self.assertTrue(res_pto.outcome_unknown)
        self.assertFalse(res_pto.definitely_not_pasted)
        self.assertEqual([c[1] for c in calls], ["load-buffer", "paste-buffer", "delete-buffer"])

        # paste-buffer non-zero & OSError -> paste_failed + cleanup
        calls.clear()

        def _paste_rc1_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1 if "paste-buffer" in cmd else 0, "", "")

        res_prc = deliver_via_tmux_buffer(["/usr/bin/tmux"], "x", seq_id=14, run_fn=_paste_rc1_run)
        self.assertEqual(res_prc.status, "paste_failed")
        self.assertEqual([c[1] for c in calls], ["load-buffer", "paste-buffer", "delete-buffer"])

        calls.clear()

        def _paste_oserr_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if "paste-buffer" in cmd:
                raise OSError("broken")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        res_pos = deliver_via_tmux_buffer(["/usr/bin/tmux"], "x", seq_id=15, run_fn=_paste_oserr_run)
        self.assertEqual(res_pos.status, "paste_failed")
        self.assertEqual([c[1] for c in calls], ["load-buffer", "paste-buffer", "delete-buffer"])

    def test_platform_common_no_such_entity_and_abort_hook(self) -> None:
        err = classify_ffmpeg_startup_error(
            "pulse: No such entity",
            1,
            diagnostic="ffmpeg_empty(rc=1)",
            has_known_input=True,
        )
        self.assertIsInstance(err, NoMicrophoneError)
        mixin = JsonlShimMixin()
        self.assertFalse(hasattr(mixin, "arm_recording_startup"))
        self.assertFalse(hasattr(mixin, "abort_recording_startup"))
        self.assertFalse(hasattr(mixin, "disarm_recording_startup"))


if __name__ == "__main__":
    unittest.main()
