"""Cross-platform offline focus-drift & delivery contract matrix (macOS, Windows/WSL2, Linux X11, deferred_paste).

100% pure offline Python, zero subprocesses, zero skips, zero POSIX-only assumptions
(runs identically on macOS, Linux, and native Windows CI).
"""
from __future__ import annotations

from pathlib import Path
import sys
import threading
import unittest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input.app_scope import (
    GHOSTTY_BUNDLE_ID,
    WINDOWS_TERMINALS,
)
from agent_voice_input.cancel import CancelToken
from agent_voice_input.config import Config
from agent_voice_input.deferred_paste import DeferredPasteController
from agent_voice_input.platform_common import (
    DeferredProbeResult,
    ForegroundWindow,
    is_terminal_title_drifted,
    normalize_terminal_title_for_drift,
    normalize_title_for_drift,
)
from agent_voice_input.platform_linux import LinuxPlatform, _x11_terminal_title_drifted
from agent_voice_input.platform_macos import (
    MacOSPlatform,
    _is_claude_desktop_page_url_drifted,
)
from agent_voice_input.platform_win_shim import (
    WinShimPlatformBase,
    normalize_explicit_windows_shell_title,
)
from agent_voice_input.session_model import parse_window_title_hint
from agent_voice_input._tmux import TmuxClientInfo, TmuxPaneInfo, TmuxServerSnapshot


class TestSharedTerminalTitleDriftMatrix(unittest.TestCase):
    """Shared platform_common normalization & fail-closed drift truth table."""

    def test_normalize_terminal_title_for_drift_and_alias_matrix(self) -> None:
        cases: list[tuple[str, str]] = [
            ("", ""),
            ("   \t  ", ""),
            # Pure spinners / elevation-only collapse to empty
            ("\u280b \u2819 \u25d0 \u2733 \u2734", ""),
            ("Administrator:", ""),
            ("Administrator:   \u280b", ""),
            ("\u7ba1\u7406\u5458: \u25cf", ""),
            # Leading & inline spinner glyphs cleaned
            ("\u280b agent-voice-input", "agent-voice-input"),
            ("\u2819 agent-voice-input", "agent-voice-input"),
            ("\u25d0   build   task  ", "build task"),
            ("\u25d1 build task", "build task"),
            ("\u25d2 build task", "build task"),
            ("\u25d3 build task", "build task"),
            ("\u2733 Claude Code", "Claude Code"),
            ("\u2734 Claude Code", "Claude Code"),
            ("\u2722 Claude Code", "Claude Code"),
            ("\u2736 Claude Code", "Claude Code"),
            ("\u273b Claude Code", "Claude Code"),
            ("\u273d Claude Code", "Claude Code"),
            ("\u00b7 Claude Code", "Claude Code"),
            ("\u2022 Claude Code", "Claude Code"),
            ("\u25cf Claude Code", "Claude Code"),
            ("repo \u280b build", "repo build"),
            # Inline '*' preserved; leading '*' stripped
            ("foo * bar", "foo * bar"),
            ("* foo * bar", "foo * bar"),
            # Tab & tmux index prefixes preserved and distinguishable
            ("[1/2] \u280b bash", "[1/2] bash"),
            ("[2/2] \u2819 bash", "[2/2] bash"),
            ("Administrator: [1/2] \u280b zsh", "[1/2] zsh"),
            ("[1/2] Administrator: \u280b repo", "[1/2] repo"),
            ("0:0.0 bash", "0:0.0 bash"),
            ("0:0.1 bash", "0:0.1 bash"),
            ("0:0.0 \u280b bash", "0:0.0 bash"),
            ("[1/2] 0:0.1 \u280b zsh", "[1/2] 0:0.1 zsh"),
            ("[1/2] \u280b", "[1/2]"),
            ("1:2* \u7ba1\u7406\u5458: \u25cf repo", "1:2* repo"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_terminal_title_for_drift(raw), expected)
                self.assertEqual(normalize_title_for_drift(raw), expected)

        self.assertNotEqual(
            normalize_terminal_title_for_drift("[1/2] bash"),
            normalize_terminal_title_for_drift("[2/2] bash"),
        )
        self.assertNotEqual(
            normalize_terminal_title_for_drift("0:0.0 bash"),
            normalize_terminal_title_for_drift("0:0.1 bash"),
        )
        self.assertNotEqual(
            normalize_terminal_title_for_drift("foo * bar"),
            normalize_terminal_title_for_drift("foo bar"),
        )

    def test_is_terminal_title_drifted_full_truth_table(self) -> None:
        # 1. Source has neither token nor non-empty normalized title -> allow (False)
        for origin_raw in ("", "   ", "\u280b \u25d0", "Administrator:", "\u7ba1\u7406\u5458: \u25cf"):
            for cur_raw, cur_tok in (
                ("", ""),
                ("[1/2] bash", ""),
                ("claude [#a1b2c3d4]", "a1b2c3d4"),
            ):
                with self.subTest(case="origin_empty", origin=origin_raw, cur=cur_raw):
                    self.assertFalse(
                        is_terminal_title_drifted(
                            origin_raw, cur_raw, origin_token="", current_token=cur_tok
                        )
                    )

        # 2. Source non-empty title (no token) -> fail-closed when current is empty / pure spinner / elevation-only
        for cur_empty in ("", "   ", "\u280b \u2733", "Administrator:", "Administrator: \u280b", "\u7ba1\u7406\u5458:"):
            with self.subTest(case="cur_empty_fail_closed", cur=cur_empty):
                self.assertTrue(
                    is_terminal_title_drifted("[1/2] bash", cur_empty)
                )

        # 3. Title index & inline '*' distinctions vs spinner invariance
        self.assertFalse(is_terminal_title_drifted("[1/2] \u280b bash", "[1/2] \u2819 bash"))
        self.assertFalse(is_terminal_title_drifted("Administrator: [1/2] bash", "[1/2] \u25d0 bash"))
        self.assertTrue(is_terminal_title_drifted("[1/2] bash", "[2/2] bash"))
        self.assertTrue(is_terminal_title_drifted("0:0.0 bash", "0:0.1 bash"))
        self.assertTrue(is_terminal_title_drifted("foo * bar", "foo bar"))
        self.assertFalse(is_terminal_title_drifted("* foo * bar", "foo * bar"))

        # 4. Token priority over normalized title + fail-closed token transitions
        self.assertFalse(
            is_terminal_title_drifted(
                "claude \u00b7 repoA [#A1B2C3D4] thinking",
                "claude \u00b7 repoB [#a1b2c3d4] done",
                origin_token="A1B2C3D4",
                current_token="a1b2c3d4",
            )
        )
        # Token lost -> fail-closed even if normalized title text happens to match
        self.assertTrue(
            is_terminal_title_drifted(
                "same title",
                "same title",
                origin_token="a1b2c3d4",
                current_token="",
            )
        )
        # Token mismatched -> fail-closed
        self.assertTrue(
            is_terminal_title_drifted(
                "same title",
                "same title",
                origin_token="a1b2c3d4",
                current_token="deadbeef",
            )
        )
        # Token newly appears when origin had title-only identity -> fail-closed
        self.assertTrue(
            is_terminal_title_drifted(
                "Claude Code",
                "Claude Code [#a1b2c3d4]",
                origin_token="",
                current_token="a1b2c3d4",
            )
        )


class TestMacOSFocusDriftAndExpectationsMatrix(unittest.TestCase):
    """macOS _is_focus_drifted, _populate_paste_expectations, and Claude Desktop page_url guard."""

    def setUp(self) -> None:
        self.plat = MacOSPlatform(Config(), env={"PATH": ""})

    def test_no_tty_terminal_tab_drift_and_spinner_invariance(self) -> None:
        origin = ForegroundWindow(
            hwnd=101,
            process="Alacritty",
            bundle_id="org.alacritty",
            title="[1/2] \u280b zsh",
            raw_ax_title="[1/2] \u280b zsh",
        )
        # Spinner-only change -> allowed
        same_spin = ForegroundWindow(
            hwnd=101,
            process="Alacritty",
            bundle_id="org.alacritty",
            title="[1/2] \u2819 zsh",
            raw_ax_title="[1/2] \u2819 zsh",
        )
        self.assertFalse(self.plat._is_focus_drifted(origin, same_spin))

        # Tab index change -> drifted
        tab2 = ForegroundWindow(
            hwnd=101,
            process="Alacritty",
            bundle_id="org.alacritty",
            title="[2/2] zsh",
            raw_ax_title="[2/2] zsh",
        )
        self.assertTrue(self.plat._is_focus_drifted(origin, tab2))

        # Empty current title -> fail-closed
        cur_empty = ForegroundWindow(
            hwnd=101,
            process="Alacritty",
            bundle_id="org.alacritty",
            title="",
            raw_ax_title="",
        )
        self.assertTrue(self.plat._is_focus_drifted(origin, cur_empty))

        # Empty origin title -> allowed
        orig_empty = ForegroundWindow(
            hwnd=101,
            process="Alacritty",
            bundle_id="org.alacritty",
            title="",
        )
        self.assertFalse(self.plat._is_focus_drifted(orig_empty, tab2))

    def test_secondary_ghostty_fallback_drift_and_paste_expectations(self) -> None:
        orig_fb = ForegroundWindow(
            hwnd=202,
            pid=9001,
            process="Ghostty",
            bundle_id=GHOSTTY_BUNDLE_ID,
            title="[1/2] \u280b bash",
            raw_ax_title="[1/2] \u280b bash",
            app_instances=2,
            ghostty_window_fallback=True,
        )
        cur_fb_spin = ForegroundWindow(
            hwnd=202,
            pid=9001,
            process="Ghostty",
            bundle_id=GHOSTTY_BUNDLE_ID,
            title="[1/2] \u2819 bash",
            raw_ax_title="[1/2] \u2819 bash",
            app_instances=2,
            ghostty_window_fallback=True,
        )
        cur_fb_tab2 = ForegroundWindow(
            hwnd=202,
            pid=9001,
            process="Ghostty",
            bundle_id=GHOSTTY_BUNDLE_ID,
            title="[2/2] bash",
            raw_ax_title="[2/2] bash",
            app_instances=2,
            ghostty_window_fallback=True,
        )
        cur_fb_empty = ForegroundWindow(
            hwnd=202,
            pid=9001,
            process="Ghostty",
            bundle_id=GHOSTTY_BUNDLE_ID,
            title="",
            raw_ax_title="",
            app_instances=2,
            ghostty_window_fallback=True,
        )
        self.assertFalse(self.plat._is_focus_drifted(orig_fb, cur_fb_spin))
        self.assertTrue(self.plat._is_focus_drifted(orig_fb, cur_fb_tab2))
        self.assertTrue(self.plat._is_focus_drifted(orig_fb, cur_fb_empty))

        # Secondary Ghostty fallback populates expect_title from raw_ax_title (even if tty is present)
        req_fb: dict[str, object] = {}
        self.plat._populate_paste_expectations(
            req_fb,
            origin_window=ForegroundWindow(
                hwnd=202,
                pid=9001,
                process="Ghostty",
                bundle_id=GHOSTTY_BUNDLE_ID,
                tty="/dev/ttys009",
                title="tmux-appended-ignored",
                raw_ax_title="[1/2] \u280b bash",
                app_instances=2,
                ghostty_window_fallback=True,
            ),
            expected_fg=None,
        )
        self.assertEqual(req_fb.get("expect_title"), "[1/2] bash")
        self.assertNotIn("expect_session_token", req_fb)

    def test_populate_paste_expectations_gating_boundaries(self) -> None:
        # 1. Terminal with surface_id -> no expect_title / expect_session_token
        req_surface: dict[str, object] = {}
        self.plat._populate_paste_expectations(
            req_surface,
            origin_window=ForegroundWindow(
                hwnd=301,
                process="Ghostty",
                bundle_id=GHOSTTY_BUNDLE_ID,
                surface_id="surf-123",
                raw_ax_title="claude [#a1b2c3d4]",
            ),
            expected_fg=None,
        )
        self.assertNotIn("expect_title", req_surface)
        self.assertNotIn("expect_session_token", req_surface)

        # 2. Terminal with live tty (non-fallback) -> no expect_title / expect_session_token
        req_tty: dict[str, object] = {}
        self.plat._populate_paste_expectations(
            req_tty,
            origin_window=ForegroundWindow(
                hwnd=302,
                process="Terminal",
                bundle_id="com.apple.Terminal",
                tty="/dev/ttys003",
                raw_ax_title="[1/2] zsh",
            ),
            expected_fg=None,
        )
        self.assertNotIn("expect_title", req_tty)
        self.assertNotIn("expect_session_token", req_tty)

        # 3. Non-terminal GUI app -> no expect_title / expect_session_token
        req_gui: dict[str, object] = {}
        self.plat._populate_paste_expectations(
            req_gui,
            origin_window=ForegroundWindow(
                hwnd=303,
                process="Notes",
                bundle_id="com.apple.Notes",
                raw_ax_title="Weekly Plan [#a1b2c3d4]",
            ),
            expected_fg=None,
        )
        self.assertNotIn("expect_title", req_gui)
        self.assertNotIn("expect_session_token", req_gui)

        # 4. No-TTY terminal with token in raw_ax_title -> expect_session_token only (mutually exclusive)
        req_tok: dict[str, object] = {}
        self.plat._populate_paste_expectations(
            req_tok,
            origin_window=ForegroundWindow(
                hwnd=304,
                process="Alacritty",
                bundle_id="org.alacritty",
                raw_ax_title="claude \u00b7 repo [#DEADBEEF]",
            ),
            expected_fg=None,
        )
        self.assertEqual(req_tok.get("expect_session_token"), "deadbeef")
        self.assertNotIn("expect_title", req_tok)

        # 5. No-TTY terminal with pure spinner raw_ax_title -> emits neither
        req_spin: dict[str, object] = {}
        self.plat._populate_paste_expectations(
            req_spin,
            origin_window=ForegroundWindow(
                hwnd=305,
                process="Alacritty",
                bundle_id="org.alacritty",
                raw_ax_title="\u280b \u25d0",
            ),
            expected_fg=None,
        )
        self.assertNotIn("expect_title", req_spin)
        self.assertNotIn("expect_session_token", req_spin)

        # 6. M1/M2: Path UUID & explicit Windows shell titles emit expect_title (never expect_session_token)
        for raw_title in (
            "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444",
            r"dev@win:C:\mnt\12345678-1111-4222-8333-444444444444",
            "pwsh | C:/work/[#12345678]",
            "PS ~/work/12345678-1111-4222-8333-444444444444",
        ):
            req_path: dict[str, object] = {}
            self.plat._populate_paste_expectations(
                req_path,
                origin_window=ForegroundWindow(
                    hwnd=306,
                    process="Alacritty",
                    bundle_id="org.alacritty",
                    raw_ax_title=raw_title,
                ),
                expected_fg=None,
            )
            self.assertEqual(req_path.get("expect_title"), raw_title, msg=raw_title)
            self.assertNotIn("expect_session_token", req_path, msg=raw_title)

    def test_claude_desktop_page_url_drift_matrix(self) -> None:
        uid_a = "11111111-2222-4333-8444-555555555555"
        uid_b = "99999999-2222-4333-8444-555555555555"

        def _claude_win(url: str, title: str = "Claude") -> ForegroundWindow:
            return ForegroundWindow(
                hwnd=401,
                process="Claude",
                bundle_id="com.anthropic.claudefordesktop",
                title=title,
                page_url=url,
            )

        # Cloud /chat/a -> /chat/b intercepted (fail-closed)
        self.assertTrue(
            self.plat._is_focus_drifted(
                _claude_win("https://claude.ai/chat/aaa"),
                _claude_win("https://claude.ai/chat/bbb"),
            )
        )
        # Cloud /chat/a -> empty or about:rejected or /new intercepted (fail-closed)
        for cur_bad in ("", "about:rejected", "https://claude.ai/new", "app://localhost/new"):
            with self.subTest(cur_bad=cur_bad):
                self.assertTrue(
                    self.plat._is_focus_drifted(
                        _claude_win("app://localhost/chat/aaa"),
                        _claude_win(cur_bad),
                    )
                )

        # Cloud same chat across case / trailing slash / trusted host equivalence -> allowed
        self.assertFalse(
            self.plat._is_focus_drifted(
                _claude_win("app://localhost/chat/AAA"),
                _claude_win("https://claude.ai/chat/aaa/"),
            )
        )

        # Origin empty / about:rejected / /new -> never false-positive
        for orig_unscoped in ("", "about:rejected", "app://localhost/new", "https://claude.ai/settings"):
            with self.subTest(orig_unscoped=orig_unscoped):
                self.assertFalse(
                    self.plat._is_focus_drifted(
                        _claude_win(orig_unscoped),
                        _claude_win("https://claude.ai/chat/bbb"),
                    )
                )
                self.assertFalse(_is_claude_desktop_page_url_drifted(orig_unscoped, ""))

        # Local equivalent routes (epitaxy <-> code, app://localhost <-> https://claude.ai, trailing slash) -> allowed
        self.assertFalse(
            self.plat._is_focus_drifted(
                _claude_win(f"app://localhost/epitaxy/local_{uid_a}"),
                _claude_win(f"https://claude.ai/code/local_{uid_a}/"),
            )
        )
        # Local different session UUID or kind (code vs cowork) -> intercepted
        self.assertTrue(
            self.plat._is_focus_drifted(
                _claude_win(f"app://localhost/code/local_{uid_a}"),
                _claude_win(f"app://localhost/code/local_{uid_b}"),
            )
        )
        self.assertTrue(
            self.plat._is_focus_drifted(
                _claude_win(f"app://localhost/code/local_{uid_a}"),
                _claude_win(f"app://localhost/cowork/local_{uid_a}"),
            )
        )

    def test_dedicated_ssh_clients_enable_title_guard_and_paste_expectations(self) -> None:
        ssh_clients = (
            ("Termius", "com.termius-dmg.mac"),
            ("SecureCRT", "com.vandyke.SecureCRT"),
            ("WindTerm", "com.kingtoolbox.windterm"),
            ("Royal TSX", "com.lemonmojo.royaltsx.app"),
            ("Blink", "sh.blink.blinkshell"),
        )
        for proc, bid in ssh_clients:
            with self.subTest(proc=proc, bid=bid):
                orig = ForegroundWindow(
                    hwnd=410,
                    process=proc,
                    bundle_id=bid,
                    title="[1/2] \u280b prod",
                    raw_ax_title="[1/2] \u280b prod",
                )
                self.assertFalse(self.plat.is_allowed_terminal(orig))
                # Same-window remote tab switch (prod -> dev) -> intercepted
                cur_dev = ForegroundWindow(
                    hwnd=410,
                    process=proc,
                    bundle_id=bid,
                    title="[2/2] \u280b dev",
                    raw_ax_title="[2/2] \u280b dev",
                )
                self.assertTrue(self.plat._is_focus_drifted(orig, cur_dev))
                # Empty current title -> fail-closed
                cur_empty = ForegroundWindow(
                    hwnd=410, process=proc, bundle_id=bid, title="", raw_ax_title=""
                )
                self.assertTrue(self.plat._is_focus_drifted(orig, cur_empty))
                # Same tab with spinner variation -> allowed
                cur_spin = ForegroundWindow(
                    hwnd=410,
                    process=proc,
                    bundle_id=bid,
                    title="[1/2] \u2819 prod",
                    raw_ax_title="[1/2] \u2819 prod",
                )
                self.assertFalse(self.plat._is_focus_drifted(orig, cur_spin))
                # Untitled origin -> allowed
                orig_empty = ForegroundWindow(
                    hwnd=410, process=proc, bundle_id=bid, title="", raw_ax_title=""
                )
                self.assertFalse(self.plat._is_focus_drifted(orig_empty, cur_dev))

                # _populate_paste_expectations emits normalized expect_title (even when raw_ax_title is omitted)
                req_title: dict[str, object] = {}
                self.plat._populate_paste_expectations(
                    req_title,
                    origin_window=ForegroundWindow(hwnd=410, process=proc, bundle_id=bid, title="[1/2] \u280b prod"),
                    expected_fg=None,
                )
                self.assertEqual(req_title.get("expect_title"), "[1/2] prod")
                self.assertNotIn("expect_session_token", req_title)

                # Tokenized SSH title emits expect_session_token exclusively
                req_tok: dict[str, object] = {}
                self.plat._populate_paste_expectations(
                    req_tok,
                    origin_window=ForegroundWindow(
                        hwnd=410,
                        process=proc,
                        bundle_id=bid,
                        title="prod [codex:#A1B2C3D4]",
                        raw_ax_title="prod [codex:#A1B2C3D4]",
                    ),
                    expected_fg=None,
                )
                self.assertEqual(req_tok.get("expect_session_token"), "a1b2c3d4")
                self.assertNotIn("expect_title", req_tok)


class TestWindowsAndWsl2FocusDriftMatrix(unittest.TestCase):
    """Windows/WSL2 SSH clients, explicit shell index preservation, and expect_desktop_title boundaries."""

    def test_seven_ssh_clients_and_royalts_enable_title_guard(self) -> None:
        captured: list[dict[str, object]] = []

        class _StubWinPlat(WinShimPlatformBase):
            def _dispatch_paste_rpc(self, req: dict[str, object], **_kw: object) -> dict[str, object]:
                captured.append(dict(req))
                if req.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                return {
                    "ok": True,
                    "pasted": True,
                    "clipboard": True,
                    "reason": "ok",
                    "fg_process": str(req.get("expect_process") or ""),
                }

        plat = _StubWinPlat(Config())
        ssh_procs = (
            "MobaXterm.exe",
            "WindTerm.exe",
            "SecureCRT.exe",
            "Termius.exe",
            "electerm.exe",
            "Xshell.exe",
            "FinalShell.exe",
            "RoyalTS.exe",
            "RoyalTS64.exe",
        )
        for proc in ssh_procs:
            with self.subTest(proc=proc):
                self.assertNotIn(proc[:-4].lower(), WINDOWS_TERMINALS)
                captured.clear()
                res = plat.deliver_text(
                    "ssh payload",
                    seq_id=1,
                    target_hwnd=88,
                    origin_window=ForegroundWindow(88, proc, "[1/2] \u280b prod@host: ~/srv"),
                )
                self.assertTrue(res.pasted)
                req = captured[-1]
                self.assertIs(req.get("expect_terminal"), False)
                self.assertEqual(req.get("expect_title"), "[1/2] prod@host: ~/srv")
                self.assertNotIn("expect_desktop_title", req)

        # Non-SSH GUI does NOT get terminal title guard when no verifier ran
        captured.clear()
        plat.deliver_text(
            "notes payload",
            seq_id=2,
            target_hwnd=89,
            origin_window=ForegroundWindow(89, "notepad.exe", "[1/2] notes.txt"),
        )
        self.assertNotIn("expect_title", captured[-1])
        self.assertNotIn("expect_desktop_title", captured[-1])

    def test_explicit_windows_shell_preserves_tab_and_tmux_indices(self) -> None:
        self.assertEqual(
            normalize_explicit_windows_shell_title(r"[1/2] Administrator: pwsh | C:\repoA"),
            "[1/2] pwsh | c:/repoa",
        )
        self.assertEqual(
            normalize_explicit_windows_shell_title(r"[2/2] pwsh | C:\repoA"),
            "[2/2] pwsh | c:/repoa",
        )
        self.assertNotEqual(
            normalize_explicit_windows_shell_title(r"[1/2] pwsh | C:\repoA"),
            normalize_explicit_windows_shell_title(r"[2/2] pwsh | C:\repoA"),
        )
        self.assertEqual(
            normalize_explicit_windows_shell_title(r"0:0.0 PS C:\repoA"),
            "0:0.0 ps c:/repoa",
        )
        self.assertEqual(
            normalize_explicit_windows_shell_title(r"0:0.1 PS C:\repoA"),
            "0:0.1 ps c:/repoa",
        )
        self.assertNotEqual(
            normalize_explicit_windows_shell_title(r"0:0.0 PS C:\repoA"),
            normalize_explicit_windows_shell_title(r"0:0.1 PS C:\repoA"),
        )
        # Non-shell CLI title returns "" from shell normalizer; explicit shell title vetoes token hint
        self.assertEqual(
            normalize_explicit_windows_shell_title("claude [claude:#DEADBEEF]"),
            "",
        )
        self.assertIsNone(parse_window_title_hint(r"pwsh | C:\repoA [#a1b2c3d4]"))

    def test_expect_desktop_title_mutual_exclusion_boundaries(self) -> None:
        captured: list[dict[str, object]] = []
        fg_queue: list[ForegroundWindow] = []

        class _StubDesktopWinPlat(WinShimPlatformBase):
            def _query_paste_foreground_window(self, *, deadline: float | None = None) -> ForegroundWindow:
                del deadline
                return fg_queue.pop(0)

            def _dispatch_paste_rpc(self, req: dict[str, object], **_kw: object) -> dict[str, object]:
                captured.append(dict(req))
                if req.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                return {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": "Claude.exe"}

        plat = _StubDesktopWinPlat(Config())
        claude_win = ForegroundWindow(90, "Claude.exe", "Weekly Plan - Claude")

        # 1. Verified non-terminal desktop window -> expect_desktop_title emitted exclusively
        fg_queue[:] = [claude_win, claude_win]
        captured.clear()
        plat.deliver_text(
            "hi",
            seq_id=1,
            target_hwnd=90,
            origin_window=claude_win,
            same_window_verifier=lambda _w: True,
        )
        self.assertEqual(captured[-1].get("expect_desktop_title"), "Weekly Plan - Claude")
        self.assertNotIn("expect_title", captured[-1])
        self.assertNotIn("expect_shell_title", captured[-1])
        self.assertNotIn("expect_session_token", captured[-1])

        # 2. Terminal window with same_window_verifier -> keeps terminal guard, NEVER sets expect_desktop_title
        wt_win = ForegroundWindow(91, "WindowsTerminal.exe", "[1/2] bash")
        fg_queue[:] = [wt_win, wt_win]
        captured.clear()
        plat.deliver_text(
            "hi",
            seq_id=2,
            target_hwnd=91,
            origin_window=wt_win,
            same_window_verifier=lambda _w: True,
        )
        self.assertEqual(captured[-1].get("expect_title"), "[1/2] bash")
        self.assertNotIn("expect_desktop_title", captured[-1])

        # 3. Dedicated SSH client with same_window_verifier -> keeps terminal guard, NEVER sets expect_desktop_title
        ssh_win = ForegroundWindow(92, "Termius.exe", "prod-ssh")
        fg_queue[:] = [ssh_win, ssh_win]
        captured.clear()
        plat.deliver_text(
            "hi",
            seq_id=3,
            target_hwnd=92,
            origin_window=ssh_win,
            same_window_verifier=lambda _w: True,
        )
        self.assertEqual(captured[-1].get("expect_title"), "prod-ssh")
        self.assertNotIn("expect_desktop_title", captured[-1])

        # 4. No verifier / drifted post_fg / empty post_fg title -> omits expect_desktop_title
        captured.clear()
        plat.deliver_text("hi", seq_id=4, target_hwnd=90, origin_window=claude_win)
        self.assertNotIn("expect_desktop_title", captured[-1])

        other_win = ForegroundWindow(99, "notepad.exe", "Other")
        fg_queue[:] = [other_win, other_win]
        captured.clear()
        plat.deliver_text(
            "hi",
            seq_id=5,
            target_hwnd=90,
            origin_window=claude_win,
            same_window_verifier=lambda _w: True,
        )
        self.assertNotIn("expect_desktop_title", captured[-1])

        empty_claude = ForegroundWindow(90, "Claude.exe", "   ")
        fg_queue[:] = [empty_claude, empty_claude]
        captured.clear()
        plat.deliver_text(
            "hi",
            seq_id=6,
            target_hwnd=90,
            origin_window=claude_win,
            same_window_verifier=lambda _w: True,
        )
        self.assertNotIn("expect_desktop_title", captured[-1])


class TestLinuxX11FocusDriftAndTmuxTriggerMatrix(unittest.TestCase):
    """Linux X11 terminal title drift truth table and explicit tmux_trigger hwnd=0 contract."""

    def test_x11_terminal_title_drifted_matrix(self) -> None:
        # Empty / pure spinner current title -> fail-closed
        self.assertTrue(_x11_terminal_title_drifted("[1/2] bash", ""))
        self.assertTrue(_x11_terminal_title_drifted("[1/2] bash", "   "))
        self.assertTrue(_x11_terminal_title_drifted("[1/2] bash", "\u280b \u25d0"))
        # Source empty / pure spinner -> allowed
        self.assertFalse(_x11_terminal_title_drifted("", "[1/2] bash"))
        self.assertFalse(_x11_terminal_title_drifted("\u280b", "[1/2] bash"))
        # Spinner-only change -> allowed
        self.assertFalse(_x11_terminal_title_drifted("[1/2] \u280b bash", "[1/2] \u2819 bash"))
        # Tab / tmux index change -> intercepted
        self.assertTrue(_x11_terminal_title_drifted("[1/2] bash", "[2/2] bash"))
        self.assertTrue(_x11_terminal_title_drifted("0:0.0 bash", "0:0.1 bash"))
        # Same [#token] with dynamic status suffix -> allowed
        self.assertFalse(
            _x11_terminal_title_drifted(
                "claude \u00b7 repo [#a1b2c3d4] thinking",
                "claude \u00b7 repo [#a1b2c3d4] done",
            )
        )
        # Different [#token] or lost token -> intercepted
        self.assertTrue(
            _x11_terminal_title_drifted(
                "claude \u00b7 repo [#a1b2c3d4]",
                "claude \u00b7 repo [#deadbeef]",
            )
        )
        self.assertTrue(
            _x11_terminal_title_drifted(
                "claude \u00b7 repo [#a1b2c3d4]",
                "claude \u00b7 repo",
            )
        )
        # M1: Bare UUID inside POSIX/Windows path segments must NOT be treated as a session token
        uid = "12345678-1111-4222-8333-444444444444"
        self.assertTrue(
            _x11_terminal_title_drifted(
                f"[1/2] dev@box:/mnt/{uid}",
                f"[2/2] root@box:/mnt/{uid}",
            )
        )
        self.assertTrue(
            _x11_terminal_title_drifted(
                rf"[1/2] dev@win:C:\mnt\{uid}",
                rf"[2/2] root@win:C:\mnt\{uid}",
            )
        )
        self.assertTrue(
            _x11_terminal_title_drifted(
                f"[1/2] ~/{uid}/sub",
                f"[2/2] ~/{uid}/sub",
            )
        )
        # Standalone Codex thread-id & explicit tags still allow dynamic status updates
        codex_uid = "0196abcd-1111-4222-8333-444444444444"
        self.assertFalse(
            _x11_terminal_title_drifted(
                f"codex {codex_uid} thinking",
                f"{codex_uid} - codex done",
            )
        )
        self.assertFalse(
            _x11_terminal_title_drifted(
                f"dev@box:/mnt/{uid} [codex:#a1b2c3d4] thinking",
                f"root@box:/mnt/{uid} [codex:#a1b2c3d4] done",
            )
        )

    def test_explicit_tmux_trigger_preserves_hwnd_zero_without_x11_probe(self) -> None:
        x11_probe_called = False

        class _StubLinuxPlat(LinuxPlatform):
            def _validate_owned_tmux_socket(self, sock_path: str) -> bool:
                return bool(sock_path)

            def _query_x11_active_xid(self, *, deadline=None, cap_sec: float = 0.25) -> int:
                nonlocal x11_probe_called
                del deadline, cap_sec
                x11_probe_called = True
                return 0x12345

        snap = TmuxServerSnapshot(
            panes=(
                TmuxPaneInfo(
                    socket_path="/virtual/tmux/default",
                    pane_id="%7",
                    pane_pid=4321,
                    pane_title="claude \u00b7 repo [#a1b2c3d4]",
                    current_path="/repo",
                    pane_tty="/dev/pts/3",
                    session_id="$0",
                    window_id="@1",
                    window_active=True,
                    pane_active=True,
                ),
            ),
            clients=(
                TmuxClientInfo(
                    socket_path="/virtual/tmux/default",
                    client_tty="/dev/pts/1",
                    session_id="$0",
                    pane_id="%7",
                    focused=True,
                ),
            ),
        )
        plat = _StubLinuxPlat(
            Config(),
            env={"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"},
            tmux_probe_fn=lambda **_kw: snap,
        )
        win = plat.resolve_tmux_trigger(
            tmux_socket="/virtual/tmux/default",
            tmux_pane="%7",
            tmux_client_tty="/dev/pts/1",
        )
        self.assertFalse(win.origin_drifted)
        self.assertEqual(win.hwnd, 0)
        self.assertEqual(win.process, "tmux")
        self.assertEqual(win.tmux_pane, "%7")
        self.assertEqual(win.tmux_socket, "/virtual/tmux/default")
        self.assertFalse(x11_probe_called)

    def test_dedicated_ssh_clients_enable_x11_title_guard_without_ctrl_shift_v(self) -> None:
        from unittest import mock

        plat = LinuxPlatform(Config(), env={"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"})
        try:
            for proc in ("termius", "securecrt", "windterm", "electerm", "royalts"):
                with self.subTest(proc=proc):
                    orig = ForegroundWindow(hwnd=0x555, process=proc, bundle_id=proc, title="prod")
                    self.assertFalse(plat.is_allowed_terminal(orig))
                    with (
                        mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                        mock.patch.object(plat, "_query_x11_active_xid", return_value=0x555),
                        mock.patch.object(plat, "_query_x11_window_title", return_value="dev"),
                        mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                        mock.patch.object(plat, "_write_persistent_clipboard", return_value=True),
                        mock.patch.object(plat, "beep"),
                        mock.patch(
                            "agent_voice_input.platform_linux.subprocess.run",
                            side_effect=AssertionError("xdotool must not fire on SSH tab switch"),
                        ),
                    ):
                        res = plat.deliver_text("ssh msg", seq_id=1, origin_window=orig)
                    self.assertFalse(res.pasted)
                    self.assertTrue(res.clipboard)
                    self.assertEqual(res.reason, "focus_changed")

            # Same-tab SSH client still uses ctrl+v (not ctrl+shift+v)
            cmds: list[list[str]] = []
            cp_ok = mock.Mock(returncode=0)
            orig_termius = ForegroundWindow(hwnd=0x555, process="termius", bundle_id="termius", title="prod")
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x555),
                mock.patch.object(plat, "_query_x11_window_title", return_value="prod"),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=b"ssh msg",
                ),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: (cmds.append(list(cmd)), cp_ok)[1],
                ),
            ):
                res_ok = plat.deliver_text("ssh msg", seq_id=2, origin_window=orig_termius)
            self.assertTrue(res_ok.pasted)
            self.assertEqual(cmds, [["/usr/bin/xdotool", "key", "ctrl+v"]])
        finally:
            plat.close()


class TestDeferredPasteSharedNormalizationConsistency(unittest.TestCase):
    """Verify deferred_paste uses the same shared normalization semantics as focus drift guards."""

    def test_same_window_away_preserves_tab_indices_ignores_spinners_and_fails_closed_on_empty(self) -> None:
        origin = ForegroundWindow(
            hwnd=501,
            process="Ghostty",
            bundle_id=GHOSTTY_BUNDLE_ID,
            title="[1/2] \u280b zsh",
            raw_ax_title="[1/2] \u280b zsh",
            surface_id="surf-tab-1",
            tty="/dev/ttys001",
            app_instances=1,
        )
        # Mutable probe script controlled deterministically via events (zero fixed sleeps)
        current_title = ["[2/2] \u280b zsh"]
        delivered_evt = threading.Event()
        delivered_texts: list[str] = []

        def _probe(shim_id: int, **_kw: object) -> DeferredProbeResult:
            del shim_id
            return DeferredProbeResult(
                bundle_id=GHOSTTY_BUNDLE_ID,
                app_pid=100,
                hwnd=501,
                title=current_title[0],
                clipboard_seq=42,
                mouse_buttons_down=False,
                modifiers_down=False,
                key_down_count=5,
                key_count_available=True,
                paste_shortcut_seq=0,
                app_instances=1,
            )

        def _deliver(text: str, origin_win: ForegroundWindow, **_kw: object) -> bool:
            del origin_win
            delivered_texts.append(text)
            delivered_evt.set()
            return True

        now = [100.0]
        ctrl = DeferredPasteController(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_probe,
            deliver_fn=_deliver,
            root_cancel_token=CancelToken(),
            clock_fn=lambda: now[0],
            wall_clock_fn=lambda: now[0],
            poll_interval_sec=0.01,
            input_release_step_sec=0.005,
            input_release_max_sec=0.05,
            settle_sec=0.0,
        )
        self.addCleanup(ctrl.close)

        # 1. Same window on [2/2] (with spinner) enters same_window_away with normalized away_title="[2/2] zsh"
        armed = ctrl.enqueue(
            origin_win=origin,
            text="deferred hello",
            seq_id=1,
            fallback_id=42,
            shim_instance_id=1,
            timeout_sec=30,
        )
        self.assertTrue(armed)
        slot = next(iter(ctrl._slots.values()))
        head = slot.items[0]
        self.assertEqual(slot.mode, "same_window_away")
        self.assertEqual(slot.away_title, "[2/2] zsh")

        # 2. Staying on [2/2] with only spinner changing -> still not matched (stays in mailbox)
        self.assertEqual(
            ctrl._probe_matches_slot(
                DeferredProbeResult(
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    hwnd=501,
                    title="[2/2] \u2819 zsh",
                    clipboard_seq=42,
                    current_fallback_id=42,
                    key_down_count=5,
                    key_count_available=True,
                    app_instances=1,
                ),
                slot.key,
                head,
                slot.mode,
                slot.away_title,
            ),
            (False, ""),
        )

        # 3. Empty title probe -> fail-closed (not matched)
        self.assertEqual(
            ctrl._probe_matches_slot(
                DeferredProbeResult(
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    hwnd=501,
                    title="",
                    clipboard_seq=42,
                    current_fallback_id=42,
                    key_down_count=5,
                    key_count_available=True,
                    app_instances=1,
                ),
                slot.key,
                head,
                slot.mode,
                slot.away_title,
            ),
            (False, ""),
        )

        # 4. Returning to [1/2] with spinner variation -> allowed & delivered once
        current_title[0] = "[1/2] \u2819 zsh"
        self.assertTrue(
            delivered_evt.wait(timeout=3.0),
            "expected deferred_paste to deliver when returning from [2/2] to [1/2] with spinner",
        )
        self.assertEqual(delivered_texts, ["deferred hello"])

        # 5. Consistency check: parse_window_title_hint token extraction agrees on standard formats
        for title, want_tok in (
            ("claude [claude:#DEADBEEF]", "deadbeef"),
            ("agy \u00b7 repo [#a1b2c3d4]", "a1b2c3d4"),
            ("codex [\u00a7AbCdEf] [@devbox]", "abcdef"),
            ("old [#11112222] new [#33334444]", "33334444"),
            ("codex 12345678-1111-2222-3333-444444444444", "12345678-1111-2222-3333-444444444444"),
            ("0196abcd-1111-4222-8333-444444444444 - codex", "0196abcd-1111-4222-8333-444444444444"),
            ("dev@box:/mnt/12345678-1111-4222-8333-444444444444 [codex:#a1b2c3d4]", "a1b2c3d4"),
            ("dev@box:/mnt/12345678-1111-4222-8333-444444444444 [#a1b2c3d4]", "a1b2c3d4"),
        ):
            hint = parse_window_title_hint(title)
            self.assertIsNotNone(hint, msg=title)
            assert hint is not None
            self.assertEqual(hint.session_token, want_tok, msg=title)

        # Bare path UUIDs and explicit Windows shell titles must return None (fallback to title comparison)
        for no_tok_title in (
            "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444",
            "[2/2] root@box:/mnt/12345678-1111-4222-8333-444444444444",
            r"C:\mnt\12345678-1111-4222-8333-444444444444",
            r"dev@win:C:\work\12345678-1111-4222-8333-444444444444",
            "~/12345678-1111-4222-8333-444444444444/sub",
            "12345678-1111-4222-8333-444444444444/sub",
            r"12345678-1111-4222-8333-444444444444\sub",
            "pwsh | C:/work/[#12345678]",
            "PS ~/work/12345678-1111-4222-8333-444444444444",
        ):
            self.assertIsNone(parse_window_title_hint(no_tok_title), msg=no_tok_title)


if __name__ == "__main__":
    unittest.main()
