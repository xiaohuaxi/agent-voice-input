"""Offline unit tests for v0.10.0 batch 1: start/status/drift, explain_pipeline_selection, aliases, Doubao ping, and diagnose."""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from agent_voice_input import __version__, cli as cli_mod, http_transport as http_mod  # noqa: E402
from agent_voice_input import cli_run as cli_run_mod  # noqa: E402
from agent_voice_input import cli_common as cli_common_mod  # noqa: E402
from agent_voice_input import cli_doctor as cli_doctor_mod  # noqa: E402
from agent_voice_input import cli_ping as cli_ping_mod  # noqa: E402
from agent_voice_input.asr_doubao import DoubaoAsrProvider  # noqa: E402
from agent_voice_input.http_transport import HttpRequest, HttpResponse  # noqa: E402
from agent_voice_input.audio_proc import pack_pcm16_mono_wav, save_failed_audio  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    OPENAI_DEFAULT_BASE_URL,
    AsrConfig,
    Config,
    RefinerConfig,
    explain_pipeline_selection,
    inspect_chatgpt_oauth_status,
    is_loopback_url,
    load_config,
    normalize_asr_provider,
    resolve_asr_api,
    resolve_credentials,
    sanitize_base_url,
    select_asr_provider,
    select_refiner_provider,
)
from agent_voice_input.daemon import (  # noqa: E402
    VoiceInputDaemon,
    append_diag_record,
    compute_package_build_id,
    describe_daemon_drift,
    probe_daemon_status,
    send_control_command,
)
from agent_voice_input.diagnose import (  # noqa: E402
    _DELIVER_STALL_MS,
    collect_live_diagnostics,
    diagnose_record_flags,
    format_live_diagnostics_markdown,
    mask_session_key,
    probe_optional_legacy_codex_sqlite,
    read_redacted_log_tail,
    summarize_diag_records,
)
from agent_voice_input.refiner_core import NoopRefiner  # noqa: E402
from tests._win_test_helpers import harden_private_path  # noqa: E402


def _fake_jwt(exp_offset_sec: int = 7200) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').decode("ascii").rstrip("=")
    body = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "exp": int(time.time()) + exp_offset_sec,
                    "https://api.openai.com/auth": {"chatgpt_account_id": "acct-test-v010"},
                }
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    return f"{hdr}.{body}.sig"


class StartStatusDriftAndHelpTests(unittest.TestCase):
    def test_build_id_and_drift_detection_cover_version_and_code_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td)
            (pkg / "a.py").write_text("X = 1\n", encoding="utf-8")
            (pkg / "ignore.txt").write_text("ignored\n", encoding="utf-8")
            bid1 = compute_package_build_id(pkg)
            self.assertEqual(len(bid1), 12)
            # Editing non-.py does not change fingerprint
            (pkg / "ignore.txt").write_text("changed\n", encoding="utf-8")
            self.assertEqual(compute_package_build_id(pkg), bid1)
            # Editing .py changes fingerprint deterministically
            (pkg / "a.py").write_text("X = 2\n", encoding="utf-8")
            bid2 = compute_package_build_id(pkg)
            self.assertNotEqual(bid1, bid2)
            # Editing bridge assets (mac_shim/*.swift / win_shim.ps1 / win_shim/*.cs) also changes fingerprint
            mac_dir = pkg / "mac_shim"
            mac_dir.mkdir()
            (mac_dir / "BridgeMain.swift").write_text("let v = 1\n", encoding="utf-8")
            bid3 = compute_package_build_id(pkg)
            self.assertNotEqual(bid2, bid3)
            # Editing/adding another Swift file under mac_shim/ also changes fingerprint
            (mac_dir / "HotkeyEngine.swift").write_text("let k = 1\n", encoding="utf-8")
            bid3b = compute_package_build_id(pkg)
            self.assertNotEqual(bid3, bid3b)
            (mac_dir / "HotkeyEngine.swift").write_text("let k = 2\n", encoding="utf-8")
            bid3c = compute_package_build_id(pkg)
            self.assertNotEqual(bid3b, bid3c)
            (pkg / "win_shim.ps1").write_text("$v = 1\n", encoding="utf-8")
            bid4 = compute_package_build_id(pkg)
            self.assertNotEqual(bid3c, bid4)
            # Adding/editing C# files under win_shim/ also changes fingerprint
            win_dir = pkg / "win_shim"
            win_dir.mkdir()
            (win_dir / "NativeBridge.cs").write_text("public static partial class VoiceWinShim {}\n", encoding="utf-8")
            bid4b = compute_package_build_id(pkg)
            self.assertNotEqual(bid4, bid4b)
            (win_dir / "NativeBridge.cs").write_text("public static partial class VoiceWinShim { int x; }\n", encoding="utf-8")
            bid4c = compute_package_build_id(pkg)
            self.assertNotEqual(bid4b, bid4c)
            # Adding/editing vendored Python modules under _vendor/**/*.py also changes fingerprint
            vendor_sub = pkg / "_vendor" / "py_zerokit" / "_tomli"
            vendor_sub.mkdir(parents=True)
            (vendor_sub / "LICENSE").write_text("MIT\n", encoding="utf-8")
            self.assertEqual(compute_package_build_id(pkg), bid4c)
            (vendor_sub / "_parser.py").write_text("VER = 1\n", encoding="utf-8")
            bid5 = compute_package_build_id(pkg)
            self.assertNotEqual(bid4c, bid5)
            (vendor_sub / "_parser.py").write_text("VER = 2\n", encoding="utf-8")
            bid5b = compute_package_build_id(pkg)
            self.assertNotEqual(bid5, bid5b)

            # Drift matrix
            same = describe_daemon_drift(
                {"version": __version__, "build_id": bid1},
                current_version=__version__,
                current_build_id=bid1,
            )
            self.assertFalse(same["drifted"])
            self.assertEqual(same["reason"], "")

            code_only = describe_daemon_drift(
                {"version": __version__, "build_id": bid1},
                current_version=__version__,
                current_build_id=bid2,
            )
            self.assertTrue(code_only["drifted"])
            self.assertIn("code updated on disk", code_only["reason"])

            ver_only = describe_daemon_drift(
                {"version": "0.8.0"},
                current_version=__version__,
                current_build_id=bid2,
            )
            self.assertTrue(ver_only["drifted"])
            self.assertIn("version upgraded", ver_only["reason"])

            both = describe_daemon_drift(
                {"version": "0.8.0", "build_id": bid1},
                current_version=__version__,
                current_build_id=bid2,
            )
            self.assertTrue(both["drifted"])
            self.assertIn("version upgraded (0.8.0 ->", both["reason"])

            legacy_mock = describe_daemon_drift(
                {"ok": True, "pid": 123, "state": "idle"},
                current_version=__version__,
                current_build_id=bid2,
            )
            self.assertFalse(legacy_mock["drifted"])

    def test_start_idempotent_drift_hint_status_unresponsive_and_doctor_drift(self) -> None:
        parser = cli_mod._build_parser()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            harden_private_path(rt, mode=0o700, is_dir=True)
            env = {
                "HOME": str(root / "home"),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-dash-unit-0001",
            }
            cfg = Config()

            # 1. `start` when already running with drifted code/version: returns 0, no Popen, warns restart + prints pipeline
            out_start = io.StringIO()
            with (
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={
                        "ok": True,
                        "pid": 5678,
                        "state": "idle",
                        "version": "0.8.0",
                        "build_id": "000000000000",
                    },
                ),
                mock.patch.object(cli_run_mod.subprocess, "Popen", side_effect=AssertionError("must not spawn")),
                mock.patch("sys.stdout", out_start),
            ):
                rc_start = cli_run_mod._cmd_start(parser.parse_args(["start"]), env, cfg=cfg)
            self.assertEqual(rc_start, 0)
            txt_start = out_start.getvalue()
            self.assertIn("Daemon    already running (v0.8.0, pid=5678, idle)", txt_start)
            self.assertIn("Notice    version upgraded (0.8.0 ->", txt_start)
            self.assertIn("agent-voice-input restart", txt_start)
            self.assertIn("ASR       dashscope / qwen3-asr-flash", txt_start)
            self.assertIn("Refiner   dashscope / ", txt_start)

            # 1b. `start` with CLI overrides prefers running daemon's pipeline (does NOT show unapplied override!)
            out_ov = io.StringIO()
            with (
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={
                        "ok": True,
                        "pid": 5678,
                        "state": "idle",
                        "version": __version__,
                        "pipeline": {"summary": "ASR dashscope/qwen3-asr-flash (running)"},
                    },
                ),
                mock.patch("sys.stdout", out_ov),
            ):
                rc_ov = cli_run_mod._cmd_start(parser.parse_args(["start", "--asr", "groq"]), env, cfg=cfg)
            self.assertEqual(rc_ov, 0)
            self.assertIn("ASR dashscope/qwen3-asr-flash (running)", out_ov.getvalue())
            self.assertNotIn("groq", out_ov.getvalue())

            # 1e. Unlocked control socket PermissionError -> state="error", `start` returns 1 (NOT 0 / already running!)
            out_perm, err_perm = io.StringIO(), io.StringIO()
            with (
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    side_effect=PermissionError("EACCES sk-dash-unit-0001"),
                ),
                mock.patch.object(cli_run_mod.subprocess, "Popen", side_effect=AssertionError("must not spawn")),
                mock.patch("sys.stdout", out_perm),
                mock.patch("sys.stderr", err_perm),
            ):
                rc_perm = cli_run_mod._cmd_start(parser.parse_args(["start"]), env, cfg=cfg)
            self.assertEqual(rc_perm, 1)
            self.assertEqual(out_perm.getvalue(), "")
            self.assertIn("cannot verify daemon state", err_perm.getvalue())
            self.assertNotIn("sk-dash-unit-0001", err_perm.getvalue())

            out_doc_perm = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("agent_voice_input.cli_doctor._os_compat.host_platform_tag", return_value="linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    side_effect=PermissionError("EACCES"),
                ),
                mock.patch("sys.stdout", out_doc_perm),
            ):
                rc_doc_perm = cli_doctor_mod._cmd_doctor(cfg, env, as_json=True)
            self.assertEqual(rc_doc_perm, 1)
            self.assertEqual(json.loads(out_doc_perm.getvalue())["daemon"]["state"], "error")

            # 2. `status` & `doctor` when daemon is online with drifted build_id -> surfaces code_drift + pipeline
            drifted_resp = {
                "ok": True,
                "pid": 7777,
                "state": "idle",
                "version": __version__,
                "build_id": "deadbeef0000",
                "asr_provider": "dashscope",
                "refiner_provider": "dashscope",
                "pipeline": {
                    "asr": {"provider": "dashscope", "model": "qwen3-asr-flash"},
                    "refiner": {"provider": "dashscope", "model": "qwen3-max"},
                    "summary": "ASR dashscope -> Refiner dashscope",
                },
            }
            out_st_drift = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.control_ipc.send_control_command", return_value=dict(drifted_resp)),
                mock.patch("sys.stdout", out_st_drift),
            ):
                rc_st_drift = cli_mod.main(["status", "--json"])
            self.assertEqual(rc_st_drift, 0)
            obj_drift = json.loads(out_st_drift.getvalue())
            self.assertTrue(obj_drift["code_drift"])
            self.assertIn("restart", obj_drift["drift_warning"])
            self.assertIn("pipeline", obj_drift)

            out_st_drift_h = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.control_ipc.send_control_command", return_value=dict(drifted_resp)),
                mock.patch("sys.stdout", out_st_drift_h),
            ):
                rc_st_drift_h = cli_mod.main(["status"])
            self.assertEqual(rc_st_drift_h, 0)
            txt_drift_h = out_st_drift_h.getvalue()
            self.assertIn("Daemon    running (pid=7777, state=idle", txt_drift_h)
            self.assertIn("Notice    ", txt_drift_h)
            self.assertIn("agent-voice-input restart", txt_drift_h)

            out_doc_drift = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("agent_voice_input.cli_doctor._os_compat.host_platform_tag", return_value="linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.send_control_command", return_value=dict(drifted_resp)),
                mock.patch("sys.stdout", out_doc_drift),
            ):
                rc_doc_drift = cli_doctor_mod._cmd_doctor(cfg, env, as_json=True)
            self.assertEqual(rc_doc_drift, 0)
            doc_d = json.loads(out_doc_drift.getvalue())
            self.assertTrue(doc_d["daemon"]["code_drift"])
            self.assertEqual(doc_d["daemon"]["build_id"], "deadbeef0000")
            self.assertIn("pipeline", doc_d)
            self.assertTrue(any("agent-voice-input restart" in ln for ln in doc_d["lines"]))

            # 3. Daemon with injected refiner freezes `active_pipeline` at startup even if chatgpt.json disappears later
            from agent_voice_input.openai_oauth import REQUIRED_SCOPE, STORE_FILENAME, STORE_VERSION

            iso_h = root / "iso_daemon_home"
            a_dir = iso_h / ".agent-voice-input" / "auth"
            a_dir.mkdir(parents=True, mode=0o700)
            harden_private_path(a_dir, mode=0o700, is_dir=True)
            auth_f = a_dir / STORE_FILENAME
            auth_f.write_text(
                json.dumps(
                    {
                        "version": STORE_VERSION,
                        "active_profile": "default",
                        "profiles": {
                            "default": {
                                "client_id": "oaiapp_freeze_1234",
                                "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                                "status": "connected",
                                "access_token": "tok-freeze-123",
                                "refresh_token": "rt-freeze-123",
                                "token_type": "Bearer",
                                "scope": f"openid profile offline_access {REQUIRED_SCOPE}",
                                "expires_at": int(time.time()) + 3600,
                                "earliest_refresh_at": int(time.time()) + 1800,
                                "obtained_at": int(time.time()),
                                "refreshed_at": int(time.time()),
                                "account_sub": "sub-freeze",
                                "account_email": "alice@example.com",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            harden_private_path(auth_f, mode=0o600, is_dir=False)
            env_d = {
                "HOME": str(iso_h),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-dash-freeze-1111",
            }
            class _MinPlat:
                _shim_disabled = False
                last_shim_error = ""
                def close(self, *, deadline: float | None = None) -> None:
                    pass
            d_freeze = VoiceInputDaemon(
                Config(), env=env_d, runtime_dir=rt, platform=_MinPlat(), refiner=NoopRefiner()
            )
            try:
                auth_f.unlink()  # Delete chatgpt.json after startup
                st_fr = d_freeze.handle_control({"cmd": "status"})
                self.assertEqual(st_fr["refiner_provider"], "chatgpt")
                self.assertEqual(st_fr["pipeline"]["refiner"]["provider"], "chatgpt")
            finally:
                d_freeze.close()

    @unittest.skipIf(os.name == "nt", "POSIX-only: fcntl.flock daemon.lock and AF_UNIX control.sock")
    def test_start_status_doctor_unresponsive_flock_and_af_unix_control_socket(self) -> None:
        import fcntl

        parser = cli_mod._build_parser()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            harden_private_path(rt, mode=0o700, is_dir=True)
            env = {
                "HOME": str(root / "home"),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-dash-unit-0001",
            }
            cfg = Config()

            # 1. `status` when daemon.lock is actively held but control.sock is missing -> reports "unresponsive" (NOT "stopped"!)
            lock_path = rt / "daemon.lock"
            lfd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            os.fchmod(lfd, 0o600)
            os.write(lfd, f"{os.getpid()}\n".encode("ascii"))
            fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                # Idempotent `start` when daemon holds lock / socket unresponsive -> returns 0, NEVER spawns Popen!
                out_start_unresp = io.StringIO()
                with (
                    mock.patch.object(cli_run_mod.subprocess, "Popen", side_effect=AssertionError("must not spawn")),
                    mock.patch("sys.stdout", out_start_unresp),
                ):
                    rc_su = cli_run_mod._cmd_start(parser.parse_args(["start"]), env, cfg=cfg)
                self.assertEqual(rc_su, 0)
                self.assertIn("Daemon    already running (pid=", out_start_unresp.getvalue())
                self.assertIn("unresponsive)", out_start_unresp.getvalue())
                self.assertIn("Detail    ", out_start_unresp.getvalue())
                self.assertIn("diagnose", out_start_unresp.getvalue())

                out_unresp = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("sys.stdout", out_unresp),
                ):
                    rc_unresp = cli_mod.main(["status", "--json"])
                self.assertEqual(rc_unresp, 1)
                st_unresp = json.loads(out_unresp.getvalue())
                self.assertFalse(st_unresp["ok"])
                self.assertEqual(st_unresp["state"], "unresponsive")
                self.assertEqual(st_unresp["pid"], os.getpid())
                self.assertIn("daemon.lock", st_unresp["error"])

                out_unresp_human = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("sys.stdout", out_unresp_human),
                ):
                    rc_unresp_h = cli_mod.main(["status"])
                self.assertEqual(rc_unresp_h, 1)
                self.assertIn("unresponsive", out_unresp_human.getvalue())
                self.assertIn("Fix:", out_unresp_human.getvalue())

                # `doctor` also reports WARN unresponsive (not stopped!)
                out_doc_unresp = io.StringIO()
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch("sys.stdout", out_doc_unresp),
                ):
                    cli_doctor_mod._cmd_doctor(cfg, env, as_json=True)
                doc_u = json.loads(out_doc_unresp.getvalue())
                self.assertEqual(doc_u["daemon"]["state"], "unresponsive")
                self.assertEqual(doc_u["daemon"]["pid"], os.getpid())
                self.assertTrue(any("unresponsive" in ln for ln in doc_u["lines"]))
            finally:
                fcntl.flock(lfd, fcntl.LOCK_UN)
                os.close(lfd)

            # 2. `probe_daemon_status` rejects EOF/malformed/incomplete responses as `unresponsive` (never `stopped`),
            #    and `send_control_command` handles >64 KiB responses cleanly (up to 1 MiB).
            sock_p = rt / "control.sock"
            sock_p.write_text("placeholder", encoding="utf-8")
            try:
                for bad_resp in ({}, {"ok": False, "error": "busy"}, {"ok": True}):
                    with mock.patch("agent_voice_input.control_ipc.send_control_command", return_value=bad_resp):
                        pr_bad = probe_daemon_status(rt, timeout_sec=0.5)
                    self.assertEqual(pr_bad["state"], "unresponsive")
                    self.assertFalse(pr_bad["ok"])
            finally:
                sock_p.unlink(missing_ok=True)

            # Real AF_UNIX socket: (a) abrupt EOF -> unresponsive; (b) 100 KiB valid JSON -> succeeds!
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_p))
            srv.listen(4)
            srv_mode = ["eof"]

            def _serve_two() -> None:
                for _ in range(2):
                    conn, _ = srv.accept()
                    with conn:
                        conn.recv(4096)
                        if srv_mode[0] == "eof":
                            pass  # close immediately -> EOF
                        else:
                            big_payload = {"ok": True, "state": "idle", "pad": "x" * 90000}
                            conn.sendall((json.dumps(big_payload) + "\n").encode("utf-8"))

            th = threading.Thread(target=_serve_two, daemon=True)
            th.start()
            try:
                pr_eof = probe_daemon_status(rt, timeout_sec=1.0)
                self.assertEqual(pr_eof["state"], "unresponsive")
                srv_mode[0] = "big"
                pr_big = probe_daemon_status(rt, timeout_sec=2.0)
                self.assertTrue(pr_big["ok"])
                self.assertEqual(len(pr_big["pad"]), 90000)
            finally:
                th.join(timeout=2.0)
                srv.close()
                sock_p.unlink(missing_ok=True)

    def test_all_cli_subcommands_expose_help_summaries(self) -> None:
        parser = cli_mod._build_parser()
        top_help = parser.format_help()
        expected_cmds = (
            "init",
            "integrate",
            "daemon",
            "start",
            "restart",
            "stop",
            "toggle",
            "doctor",
            "diagnose",
            "cancel",
            "status",
            "once",
            "retry",
            "key-test",
            "session-hook",
            "remote-ctx",
        )
        for cmd in expected_cmds:
            self.assertIn(cmd, top_help)
        # Inspect subparsers action directly to confirm every subcommand has non-empty help
        sub_actions = [a for a in parser._actions if hasattr(a, "_choices_actions")]
        self.assertEqual(len(sub_actions), 1)
        help_map = {ca.dest: (ca.help or "").strip() for ca in sub_actions[0]._choices_actions}
        for cmd in expected_cmds:
            self.assertTrue(help_map.get(cmd), f"subcommand {cmd!r} is missing help= text")


class PipelineExplainAliasesAndDoubaoPingTests(unittest.TestCase):
    def test_auto_prefers_chatgpt_oauth_and_explain_covers_all_modes(self) -> None:
        from agent_voice_input.openai_oauth import REQUIRED_SCOPE, STORE_FILENAME, STORE_VERSION

        def _write_oauth(
            home_dir: Path,
            *,
            status: str = "connected",
            scope: str = f"openid profile offline_access {REQUIRED_SCOPE}",
            file_mode: int = 0o600,
        ) -> Path:
            auth_dir = home_dir / ".agent-voice-input" / "auth"
            auth_dir.mkdir(parents=True, exist_ok=True)
            harden_private_path(auth_dir, mode=0o700, is_dir=True)
            store_path = auth_dir / STORE_FILENAME
            store_path.write_text(
                json.dumps(
                    {
                        "version": STORE_VERSION,
                        "active_profile": "default",
                        "profiles": {
                            "default": {
                                "client_id": "oaiapp_explain_1234",
                                "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                                "status": status,
                                "access_token": "tok-exp-123" if status == "connected" else "",
                                "refresh_token": "rt-exp-123" if status == "connected" else "",
                                "token_type": "Bearer",
                                "scope": scope,
                                "expires_at": int(time.time()) + 3600 if status == "connected" else 0,
                                "earliest_refresh_at": int(time.time()) + 1800 if status == "connected" else 0,
                                "obtained_at": int(time.time()),
                                "refreshed_at": int(time.time()),
                                "account_sub": "sub-exp",
                                "account_email": "alice@example.com",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            harden_private_path(store_path, mode=file_mode, is_dir=False)
            return store_path

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_oauth(home, status="connected")
            env_multi = {
                "HOME": str(home),
                "PATH": "",
                "DASHSCOPE_API_KEY": "sk-dash-1111",
                "DOUBAO_ASR_API_KEY": "db-key-2222",
                "DEEPSEEK_API_KEY": "sk-ds-3333",
                "OPENROUTER_API_KEY": "sk-or-4444",
            }
            cfg_auto = Config()
            sel = explain_pipeline_selection(cfg_auto, env=env_multi)
            self.assertEqual(sel["asr"]["provider"], "openrouter")
            self.assertEqual(sel["asr"]["model"], "microsoft/mai-transcribe-2.5")
            self.assertTrue(sel["asr"]["ready"])
            self.assertEqual(sel["asr"]["alternatives"], ["dashscope", "doubao", "deepseek"])
            # Connected ChatGPT OAuth MUST win over paid DEEPSEEK/OPENROUTER/DASHSCOPE keys
            self.assertEqual(inspect_chatgpt_oauth_status(env_multi)["status"], "connected")
            self.assertEqual(sel["refiner"]["provider"], "chatgpt")
            self.assertEqual(sel["refiner"]["auth_status"], "connected")
            self.assertEqual(sel["refiner"]["base_url"], OPENAI_DEFAULT_BASE_URL)
            self.assertTrue(sel["refiner"]["ready"])
            self.assertIn("official subscription quota", sel["refiner"]["reason"])
            self.assertEqual(sel["refiner"]["alternatives"], ["openrouter", "deepseek", "dashscope"])
            self.assertIn("alternatives:", sel["summary"])

            # reauth_required locks auto on chatgpt (never silently falls through to paid API keys)
            _write_oauth(home, status="reauth_required")
            sel_reauth = explain_pipeline_selection(cfg_auto, env=env_multi)
            self.assertEqual(sel_reauth["refiner"]["provider"], "chatgpt")
            self.assertFalse(sel_reauth["refiner"]["ready"])
            self.assertIn("not falling back to paid API key", sel_reauth["refiner"]["reason"])

            # Missing required scope also locks auto on chatgpt with ready=False
            _write_oauth(home, status="connected", scope="openid profile email")
            sel_noscope = explain_pipeline_selection(cfg_auto, env=env_multi)
            self.assertEqual(sel_noscope["refiner"]["provider"], "chatgpt")
            self.assertFalse(sel_noscope["refiner"]["ready"])
            self.assertIn("missing direct scope", sel_noscope["refiner"]["reason"])

            # Explicitly logged_out falls through to paid API key priority (openrouter)
            _write_oauth(home, status="logged_out", scope="")
            sel_logout = explain_pipeline_selection(cfg_auto, env=env_multi)
            self.assertEqual(sel_logout["refiner"]["provider"], "openrouter")
            self.assertNotIn("chatgpt", sel_logout["refiner"]["alternatives"])

            # Restore connected ChatGPT OAuth for subsequent assertions
            _write_oauth(home, status="connected")

            # Single-hop Gemini bypasses Stage 2 and lists ready refiner alternatives
            cfg_gem = Config(asr=AsrConfig(provider="gemini"))
            sel_gem = explain_pipeline_selection(cfg_gem, env={**env_multi, "GEMINI_API_KEY": "dummy-gemini-key"})
            self.assertTrue(sel_gem["asr"]["single_hop"])
            self.assertTrue(sel_gem["refiner"]["bypassed"])
            self.assertEqual(sel_gem["refiner"]["api"], "off")
            self.assertIn("chatgpt", sel_gem["refiner"]["alternatives"])
            self.assertIn("bypassed", sel_gem["summary"])

            # Explicit refiner.provider="off" & empty credentials auto fallback
            cfg_off = Config(refiner=RefinerConfig(provider="off"))
            sel_off = explain_pipeline_selection(cfg_off, env={"HOME": str(home / "empty"), "PATH": ""})
            self.assertFalse(sel_off["asr"]["ready"])
            self.assertIn("no ASR credentials", sel_off["asr"]["reason"])
            self.assertEqual(sel_off["refiner"]["reason"], "explicit refiner.provider=off")
            self.assertIn("Refiner off", sel_off["summary"])

            # Auto refiner degrades to off when no Stage 2 credentials exist
            sel_no_ref = explain_pipeline_selection(
                Config(),
                env={"HOME": str(home / "empty"), "PATH": "", "DOUBAO_ASR_API_KEY": "db-only-key"},
            )
            self.assertEqual(sel_no_ref["asr"]["provider"], "doubao")
            self.assertEqual(sel_no_ref["refiner"]["provider"], "off")
            self.assertIn("degraded to off", sel_no_ref["refiner"]["reason"])

            # Explicit hints (loopback openai-compatible & custom api_key_env)
            cfg_hints = Config(
                asr=AsrConfig(provider="auto", base_url="http://127.0.0.1:8000/v1"),
                refiner=RefinerConfig(
                    provider="auto",
                    base_url="http://localhost:8001/v1",
                    model="local-llm",
                ),
            )
            sel_hints = explain_pipeline_selection(cfg_hints, env={"HOME": str(home / "empty"), "PATH": ""})
            self.assertEqual(sel_hints["asr"]["provider"], "openai-compatible")
            self.assertTrue(sel_hints["asr"]["ready"])
            self.assertIn("inferred from explicit asr config", sel_hints["asr"]["reason"])
            self.assertEqual(sel_hints["refiner"]["provider"], "openai-compatible")
            self.assertTrue(sel_hints["refiner"]["ready"])
            self.assertIn("inferred from explicit refiner config", sel_hints["refiner"]["reason"])

            cfg_custom_env = Config(
                asr=AsrConfig(provider="dashscope", api_key_env="MY_ASR_KEY"),
                refiner=RefinerConfig(provider="deepseek", api_key_env="MY_REF_KEY"),
            )
            sel_cust = explain_pipeline_selection(
                cfg_custom_env,
                env={"HOME": str(home / "empty"), "PATH": "", "MY_ASR_KEY": "k1", "MY_REF_KEY": "k2"},
            )
            self.assertTrue(sel_cust["asr"]["ready"])
            self.assertTrue(sel_cust["refiner"]["ready"])
            self.assertEqual(sel_cust["asr"]["reason"], "explicit asr.provider=dashscope")
            self.assertEqual(sel_cust["refiner"]["reason"], "explicit refiner.provider=deepseek")

            # Auto priority paid refiner (no chatgpt oauth)
            sel_paid = explain_pipeline_selection(
                Config(),
                env={"HOME": str(home / "empty"), "PATH": "", "DEEPSEEK_API_KEY": "sk-ds-paid"},
            )
            self.assertEqual(sel_paid["refiner"]["provider"], "deepseek")
            self.assertIn("DEEPSEEK_API_KEY", sel_paid["refiner"]["reason"])

            # Unified `is_loopback_url` (shared with http_transport) and `sanitize_base_url` (strips userinfo & query)
            self.assertIs(http_mod._is_loopback_url, is_loopback_url)
            self.assertFalse(is_loopback_url(""))
            self.assertTrue(is_loopback_url("http://127.0.0.1:9000/v1"))
            self.assertTrue(is_loopback_url("http://[::1]:8000/v1"))
            self.assertFalse(is_loopback_url("http://127.0.0.2:9000/v1"))
            self.assertFalse(is_loopback_url("https://api.openai.com/v1"))

            self.assertEqual(
                sanitize_base_url("https://alice:topsecret@gw.example.com:8443/v1?api_key=leak#frag"),
                "https://gw.example.com:8443/v1",
            )
            self.assertEqual(sanitize_base_url("http://[::1]:8000/v1?tok=abc"), "http://[::1]:8000/v1")
            self.assertEqual(sanitize_base_url(""), "")
            self.assertEqual(sanitize_base_url("not-a-url"), "")
            cfg_secret_url = Config(
                asr=AsrConfig(
                    provider="openai-compatible",
                    base_url="https://u1:gwpass123@gw.example.test:8443/v1?token=qsleak",
                ),
                refiner=RefinerConfig(
                    provider="openai-compatible",
                    base_url="https://u2:refpass456@gw.example.test/v1?key=refqsleak",
                    model="m1",
                ),
            )
            sel_sec_url = explain_pipeline_selection(cfg_secret_url, env={"HOME": str(home / "empty"), "PATH": ""})
            self.assertEqual(sel_sec_url["asr"]["base_url"], "https://gw.example.test:8443/v1")
            self.assertEqual(sel_sec_url["refiner"]["base_url"], "https://gw.example.test/v1")
            dumped_sel = json.dumps(sel_sec_url)
            for leaked in ("gwpass123", "qsleak", "refpass456", "refqsleak"):
                self.assertNotIn(leaked, dumped_sel)

    def test_cross_stage_provider_aliases_normalize_cleanly(self) -> None:
        self.assertEqual(normalize_asr_provider("volcengine"), "doubao")
        self.assertEqual(normalize_asr_provider("volc"), "doubao")
        self.assertEqual(normalize_asr_provider("bailian"), "dashscope")
        self.assertEqual(AsrConfig(provider="volcengine").provider, "doubao")
        self.assertEqual(AsrConfig(provider="volc").effective_model(), "bigmodel")
        self.assertIn("bytedance.com", AsrConfig(provider="volcengine").effective_base_url())
        self.assertEqual(resolve_asr_api("volcengine", "bigmodel"), "doubao-native")

        ref_db = RefinerConfig(provider="doubao")
        self.assertEqual(ref_db.provider, "volcengine")
        self.assertEqual(ref_db.effective_api("ark"), "chat-completions")
        self.assertEqual(ref_db.effective_effort("doubao"), "none")
        self.assertIn("ark.cn-beijing.volces.com", ref_db.effective_base_url("doubao"))
        self.assertEqual(ref_db.effective_model("ark"), ref_db.model)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg, env = load_config(
                env={
                    "HOME": str(home),
                    "DOUBAO_ASR_API_KEY": "db-asr-secret",
                    "ARK_API_KEY": "ark-ref-secret",
                },
                home_dir=home,
                cli_overrides={"asr.provider": "volcengine", "refiner.provider": "doubao"},
                load_default_env_files=False,
            )
            creds = resolve_credentials(cfg, env)
            self.assertEqual(select_asr_provider(cfg, creds), "doubao")
            self.assertEqual(select_refiner_provider(cfg, creds, env), "volcengine")
            self.assertEqual(creds.for_provider("doubao").value, "db-asr-secret")
            self.assertEqual(creds.for_provider("volcengine").value, "ark-ref-secret")

    def test_doubao_1_0_probe_ping_slot_fallback_auth_fail_and_redaction(self) -> None:
        secret_tok = "db_secret_ping_99999"
        env = {
            "HOME": "/tmp/iso-nonexistent",
            "DOUBAO_ASR_APP_ID": "db_app_88888",
            "DOUBAO_ASR_API_KEY": secret_tok,
        }
        cfg = Config(asr=AsrConfig(provider="doubao"))
        creds = resolve_credentials(cfg, env)

        # 1. 1.0 Turbo flash unavailable (45000030) -> SeedASR 2.0 unavailable (45000000) -> 1.0 standard submit OK (20000000)
        seen_slots: list[tuple[str, str]] = []

        def _fallback_tx(req: HttpRequest) -> HttpResponse:
            rid = req.headers.get("X-Api-Resource-Id", "")
            seen_slots.append((req.url.rsplit("/", 1)[-1], rid))
            if rid == "volc.bigasr.auc_turbo":
                return HttpResponse(200, {"X-Api-Status-Code": "45000030", "X-Api-Message": "resource not granted"}, b"{}")
            if rid == "volc.seedasr.auc":
                return HttpResponse(200, {"X-Api-Status-Code": "45000000", "X-Api-Message": "resource not allowed"}, b"{}")
            return HttpResponse(200, {"X-Api-Status-Code": "20000000", "X-Api-Message": "OK"}, b"{}")

        st_ok, _, msg_ok = DoubaoAsrProvider(cfg, creds, env=env, transport=_fallback_tx).probe_ping(timeout_sec=5.0)
        self.assertEqual(st_ok, "OK")
        self.assertIn("volc.bigasr.auc/submit", msg_ok)
        self.assertEqual(
            seen_slots,
            [
                ("flash", "volc.bigasr.auc_turbo"),
                ("submit", "volc.seedasr.auc"),
                ("submit", "volc.bigasr.auc"),
            ],
        )

        # 1b. doubao_mode="submit" with resource_id="auto" skips /recognize/flash even when both submit slots fail
        seen_sub_only: list[tuple[str, str]] = []
        cfg_auto_sub = Config(asr=AsrConfig(provider="doubao", doubao_resource_id="auto", doubao_mode="submit"))
        st_sub_auto, _, msg_sub_auto = DoubaoAsrProvider(
            cfg_auto_sub,
            creds,
            env=env,
            transport=lambda r: (
                seen_sub_only.append((r.url.rsplit("/", 1)[-1], r.headers.get("X-Api-Resource-Id", ""))),
                HttpResponse(200, {"X-Api-Status-Code": "45000030", "X-Api-Message": "not granted"}, b"{}"),
            )[1],
        ).probe_ping(timeout_sec=5.0)
        self.assertEqual(st_sub_auto, "FAIL")
        self.assertIn("no granted Doubao ASR slot", msg_sub_auto)
        self.assertEqual(
            seen_sub_only,
            [
                ("submit", "volc.seedasr.auc"),
                ("submit", "volc.bigasr.auc"),
            ],
        )

        # 2. HTTP 401 unauthorized fails immediately without cascading
        def _unauth_tx(_req: HttpRequest) -> HttpResponse:
            return HttpResponse(401, {}, f'{{"message":"bad key {secret_tok}"}}'.encode("utf-8"))

        st_401, _, msg_401 = DoubaoAsrProvider(cfg, creds, env=env, transport=_unauth_tx).probe_ping(timeout_sec=5.0)
        self.assertEqual(st_401, "FAIL")
        self.assertIn("HTTP 401", msg_401)
        self.assertNotIn(secret_tok, msg_401)

        # 3. All slots ungranted -> FAIL listing tried slots
        def _all_denied_tx(_req: HttpRequest) -> HttpResponse:
            return HttpResponse(200, {"X-Api-Status-Code": "45000030", "X-Api-Message": "not granted"}, b"{}")

        st_none, _, msg_none = DoubaoAsrProvider(cfg, creds, env=env, transport=_all_denied_tx).probe_ping(timeout_sec=5.0)
        self.assertEqual(st_none, "FAIL")
        self.assertIn("no granted Doubao ASR slot", msg_none)

        # 4. HTTP 503 MUST fail even if header/body carries 20000000; submit mode requires 20000000/20000003
        def _http_503_tx(_req: HttpRequest) -> HttpResponse:
            return HttpResponse(503, {"X-Api-Status-Code": "20000000"}, b'{"result":{"text":""}}')

        st_503, _, msg_503 = DoubaoAsrProvider(cfg, creds, env=env, transport=_http_503_tx).probe_ping(timeout_sec=5.0)
        self.assertEqual(st_503, "FAIL")
        self.assertIn("HTTP 503", msg_503)

        cfg_sub = Config(asr=AsrConfig(provider="doubao", doubao_resource_id="volc.bigasr.auc", doubao_mode="submit"))
        st_sub_bad, _, _ = DoubaoAsrProvider(
            cfg_sub,
            creds,
            env=env,
            transport=lambda _r: HttpResponse(200, {}, b'{"result":{}}'),
        ).probe_ping(timeout_sec=5.0)
        self.assertEqual(st_sub_bad, "FAIL")

        # 5. Network exception with secret is redacted
        def _err_tx(_req: HttpRequest) -> HttpResponse:
            raise RuntimeError(f"dial failed with {secret_tok}")

        st_err, _, msg_err = DoubaoAsrProvider(cfg, creds, env=env, transport=_err_tx).probe_ping(timeout_sec=5.0)
        self.assertEqual(st_err, "FAIL")
        self.assertNotIn(secret_tok, msg_err)
        self.assertIn("[REDACTED]", msg_err)


class OfficialDiagnoseSubcommandTests(unittest.TestCase):
    def test_cli_diagnose_markdown_json_stats_redaction_and_sqlite(self) -> None:
        secret_key = "sk-diag-super-secret-98765"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            rt.mkdir(parents=True, mode=0o700)
            home.mkdir(parents=True, mode=0o700)
            harden_private_path(rt, mode=0o700, is_dir=True)
            harden_private_path(home, mode=0o700, is_dir=True)
            cfg_path = root / "cfg.toml"
            cfg_path.write_text('[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "deepseek"\n', encoding="utf-8")

            # Seed telemetry records covering normal, warm cache hit, cache miss, slow stages, fallback, and skipped/failed
            append_diag_record(
                rt,
                {
                    "ts": 1700001000.0,
                    "seq_id": 1,
                    "ok": True,
                    "session_key": "agy:private-session-1111",
                    "asr_provider": "dashscope",
                    "refiner_provider": "deepseek",
                    "sync_ms": 10,
                    "asr_ms": 400,
                    "refine_init_ms": 300,
                    "refine_ms": 600,
                    "deliver_ms": 20,
                    "total_ms": 1330,
                    "ctx_chunks": 2,
                    "ctx_chars": 12000,
                    "input_tokens": 5000,
                    "cached_input_tokens": 0,
                    "reasoning_tokens": 0,
                    "asr_chunk_secs": [1.5, 2.5],
                    "asr_duration_ms": 2340,
                    "asr_request_id": "req-ds-001",
                    "text": "PRIVATE_DICTATION_SHOULD_BE_DROPPED",
                    "transcript": "SECRET_SYNTHETIC_FIELD",
                },
            )
            append_diag_record(
                rt,
                {
                    "ts": 1700001020.0,
                    "seq_id": 2,
                    "ok": True,
                    "session_key": "agy:private-session-1111",
                    "asr_provider": "dashscope",
                    "refiner_provider": "deepseek",
                    "asr_duration_ms": 1850,
                    "asr_request_id": f"req-{secret_key}",
                    "refiner_fallback": "asr_draft",
                    "refiner_warning": f"upstream failed token={secret_key}",
                    "sync_ms": 5,
                    "asr_ms": 5000,
                    "refine_init_ms": 0,
                    "refine_ms": 8500,
                    "deliver_ms": 650,
                    "total_ms": 14155,
                    "ctx_chunks": 2,
                    "ctx_chars": 12000,
                    "input_tokens": 5000,
                    "cached_input_tokens": 500,
                    "reasoning_tokens": 300,
                },
            )
            append_diag_record(
                rt,
                {
                    "ts": 1700001040.0,
                    "seq_id": 3,
                    "ok": False,
                    "skipped_reason": "asr_error",
                    "asr_request_id": "free text prose leaked from legacy telemetry",
                    "error": f"bad auth {secret_key}",
                    "saved_audio": str(rt / "failed" / "secret-user-path.wav"),
                },
            )
            # Stage a failed audio WAV + daemon.log with secret & oversized line + optional status.json + optional legacy sqlite
            save_failed_audio(pack_pcm16_mono_wav([100] * 1600, sample_rate=16000), rt, label="diag-unit")
            (rt / "daemon.log").write_text(
                f"startup ok\nwarn leaked={secret_key} {'A' * 320}\n", encoding="utf-8"
            )
            (rt / "status.json").write_text(json.dumps({"pid": 9999, "version": "0.9.1"}), encoding="utf-8")

            legacy_dir = rt / "codex-home"
            legacy_dir.mkdir(mode=0o700)
            db_path = legacy_dir / "logs_2.sqlite"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("CREATE TABLE logs (ts INTEGER, process_uuid TEXT, level TEXT)")
                now_ts = int(time.time())
                conn.executemany(
                    "INSERT INTO logs VALUES (?, ?, ?)",
                    [
                        (now_ts - 10, "p1", "WARN"),
                        (now_ts - 5, "p2", "ERROR"),
                    ],
                )
                conn.commit()
            finally:
                conn.close()

            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": secret_key,
                "DEEPSEEK_API_KEY": "sk-ds-diag-key-1111",
            }

            # 1. JSON mode via official `agent-voice-input diagnose --last 5 --json`
            out_json = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stdout", out_json),
            ):
                rc_j = cli_mod.main(["--config", str(cfg_path), "diagnose", "--last", "5", "--json"])
            self.assertEqual(rc_j, 0)
            raw_j = out_json.getvalue()
            self.assertNotIn(secret_key, raw_j)
            self.assertNotIn("private-session-1111", raw_j)
            self.assertNotIn("secret-user-path.wav", raw_j)
            self.assertNotIn("PRIVATE_DICTATION_SHOULD_BE_DROPPED", raw_j)
            self.assertNotIn("SECRET_SYNTHETIC_FIELD", raw_j)
            data = json.loads(raw_j)
            self.assertEqual(data["recent_results"][0]["asr_chunk_secs"], [1.5, 2.5])
            self.assertEqual(data["recent_results"][0]["asr_duration_ms"], 2340)
            self.assertEqual(data["recent_results"][0]["asr_request_id"], "req-ds-001")
            self.assertEqual(data["recent_results"][1]["asr_duration_ms"], 1850)
            self.assertIn("[REDACTED]", data["recent_results"][1]["asr_request_id"])
            self.assertNotIn(secret_key, data["recent_results"][1]["asr_request_id"])
            self.assertNotIn("asr_request_id", data["recent_results"][2])
            self.assertNotIn("free text prose leaked", raw_j)
            from agent_voice_input.diagnose import _sanitize_diag_record
            san_valid = _sanitize_diag_record(
                {"asr_request_id": "req_123:abc/def.456-789"}, lambda s: s
            )
            self.assertEqual(san_valid["asr_request_id"], "req_123:abc/def.456-789")
            # Comma-joined multi-chunk asr_request_id: per-segment allowlist + redaction + 256-char cap
            san_chunks = _sanitize_diag_record(
                {"asr_request_id": f"req-1, bad prose here , req-{secret_key} , req-3"},
                lambda s: s.replace(secret_key, "[REDACTED]"),
            )
            self.assertEqual(san_chunks["asr_request_id"], "req-1,req-[REDACTED],req-3")
            ids_64 = [f"chunk{i}-{'x' * 57}" for i in range(4)]
            self.assertTrue(all(len(x) == 64 for x in ids_64))
            san_capped = _sanitize_diag_record(
                {"asr_request_id": ",".join([*ids_64, "short-5"])},
                lambda s: s,
            )
            self.assertEqual(san_capped["asr_request_id"], ",".join(ids_64[:3]))
            self.assertEqual(len(san_capped["asr_request_id"]), 194)
            self.assertLessEqual(len(san_capped["asr_request_id"]), 256)
            self.assertEqual(san_capped["asr_request_id"].split(","), ids_64[:3])
            for bad_req_id in (
                "contains space",
                "line1\nline2",
                "用户口述隐私文本",
                "a" * 129,
                "req?token=1",
                " , , ",
                "bad prose one, bad prose two",
            ):
                with self.subTest(bad_asr_request_id=bad_req_id[:24]):
                    san_bad = _sanitize_diag_record({"asr_request_id": bad_req_id}, lambda s: s)
                    self.assertNotIn("asr_request_id", san_bad)
            self.assertTrue(all(len(ln) <= 241 for ln in data["daemon_log_tail"].splitlines()))
            self.assertEqual(data["summary"]["total"], 3)
            self.assertEqual(data["summary"]["ok_count"], 2)
            self.assertEqual(data["summary"]["failed_or_skipped"], 1)
            self.assertEqual(data["summary"]["fallback_count"], 1)
            self.assertEqual(data["summary"]["recitation_rescued_count"], 0)
            self.assertGreater(data["summary"]["asr_ms_p50"], 0)
            self.assertEqual(data["storage"]["failed_audio_count"], 1)
            self.assertEqual(data["storage"]["legacy_codex_sqlite"]["recent_1h_processes"], 2)
            self.assertEqual(data["storage"]["legacy_codex_sqlite"]["recent_1h_warns"], 1)
            self.assertEqual(data["storage"]["legacy_codex_sqlite"]["recent_1h_errors"], 1)
            rec2_flags = data["recent_results"][1]["diag_flags"]
            for expected_flag in ("FALLBACK(asr_draft)", "ASR_SLOW", "REFINE_SLOW", "DELIVER_STALL", "CACHE_MISS", "REASONING_BLOAT"):
                self.assertIn(expected_flag, rec2_flags)
            self.assertTrue(data["recent_results"][2]["has_saved_audio"])
            self.assertIn("pipeline", data)

            # 2. Markdown mode via official `agent-voice-input diagnose --last 5`
            out_md = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stdout", out_md),
            ):
                rc_m = cli_mod.main(["--config", str(cfg_path), "diagnose", "--last", "5"])
            self.assertEqual(rc_m, 0)
            md_txt = out_md.getvalue()
            self.assertIn("Live Diagnostics", md_txt)
            self.assertIn("Recent Stats", md_txt)
            self.assertNotIn("recitation_rescued=", md_txt)
            self.assertIn("Pipeline:", md_txt)
            self.assertIn("[REDACTED]", md_txt)
            self.assertNotIn(secret_key, md_txt)
            self.assertNotIn("private-session-1111", md_txt)

            # 3. Helper edge cases: mask_session_key, empty log tail, unresponsive/drifted markdown formatting
            self.assertEqual(mask_session_key(""), "none")
            self.assertTrue(mask_session_key("plain-id").startswith("sess#"))
            self.assertEqual(read_redacted_log_tail(rt / "missing.log", 0, env), "")
            self.assertEqual(summarize_diag_records([])["total"], 0)

            md_unresp = format_live_diagnostics_markdown(
                {
                    **data,
                    "daemon": {
                        **data["daemon"],
                        "online": False,
                        "state": "unresponsive",
                        "error": "control socket timed out",
                    },
                    "recent_results": [],
                }
            )
            self.assertIn("UNRESPONSIVE", md_unresp)
            self.assertIn("No utterance diagnostics recorded yet", md_unresp)

            md_drift = format_live_diagnostics_markdown(
                {
                    **data,
                    "daemon": {
                        **data["daemon"],
                        "online": True,
                        "state": "idle",
                        "code_drift": True,
                        "drift_reason": "code changed (running=aaa, current=bbb)",
                    },
                }
            )
            self.assertIn("ONLINE", md_drift)
            self.assertIn("Version/Code Drift", md_drift)

            # Unreadable / empty legacy sqlite handling
            db_path.write_text("corrupt", encoding="utf-8")
            self.assertFalse(probe_optional_legacy_codex_sqlite(rt)["readable"])
            db_path.unlink()
            conn2 = sqlite3.connect(str(db_path))
            try:
                conn2.execute("CREATE TABLE other (id INTEGER)")
                conn2.commit()
            finally:
                conn2.close()
            self.assertFalse(probe_optional_legacy_codex_sqlite(rt)["has_logs_table"])

    def test_deliver_stall_threshold_boundary(self) -> None:
        self.assertEqual(_DELIVER_STALL_MS, 600)
        base_rec = {
            "ok": True,
            "session_key": "agy:boundary-session",
            "asr_provider": "dashscope",
            "refiner_provider": "deepseek",
            "asr_ms": 400,
            "refine_init_ms": 10,
            "refine_ms": 600,
        }
        flags_below = diagnose_record_flags({**base_rec, "deliver_ms": 599}, is_first_for_session=True)
        self.assertNotIn("DELIVER_STALL", flags_below)
        flags_exact = diagnose_record_flags({**base_rec, "deliver_ms": 600}, is_first_for_session=True)
        self.assertIn("DELIVER_STALL", flags_exact)

    def test_probe_stage_ping_invalid_ipv6_url_returns_fail(self) -> None:
        from agent_voice_input.config import Config, resolve_credentials

        # 1. P2-ipv6-url: _probe_stage_ping catches ValueError from malformed IPv6 base_url cleanly
        secret = "ds_test_bbbb2222"
        cfg = Config()
        cfg.asr.provider = "deepseek"
        cfg.asr.base_url = f"https://[invalid-ipv6/v1?k={secret}"
        env = {"DEEPSEEK_API_KEY": secret}
        creds = resolve_credentials(cfg, env)
        st, _ms, msg = cli_ping_mod._probe_stage_ping(
            stage="asr",
            provider="deepseek",
            cfg=cfg,
            creds=creds,
            env=env,
            base_url=cfg.asr.base_url,
            transport=lambda _r: self.fail("transport must not be called on invalid URL"),
            cache={},
        )
        self.assertEqual(st, "FAIL")
        self.assertTrue(msg.startswith("FAIL ("))
        self.assertNotIn(secret, msg)

    @unittest.skipIf(os.name == "nt", "POSIX-only: remote-title-hook.sh #!/bin/sh, /bin/bash, and pty tests")
    def test_remote_hook_path_fallback_and_missing_python3(self) -> None:
        import pty
        import select
        import subprocess

        # 2. P2-remote-hook: direct execution (shebang #!/bin/sh, not via /bin/bash) works under stripped PATH=""
        hook_sh = Path(__file__).resolve().parents[1] / "integrations" / "remote" / "remote-title-hook.sh"
        self.assertTrue(hook_sh.read_text(encoding="utf-8").startswith("#!/bin/sh\n"))
        p_direct_bare = subprocess.run(
            [str(hook_sh), "agy"],
            input=b"{}",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": ""},
            timeout=5.0,
            check=False,
        )
        self.assertEqual(p_direct_bare.returncode, 0, msg=p_direct_bare.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(json.loads(p_direct_bare.stdout.decode("utf-8")), {})

        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "demo-repo"
            proj.mkdir()
            master_fd, slave_fd = pty.openpty()
            try:
                slave_tty = os.ttyname(slave_fd)
                os.set_blocking(master_fd, False)
                p_agy = subprocess.run(
                    [str(hook_sh), "agy"],
                    input=json.dumps(
                        {"conversationId": "abcdef12-1111-4222-8333-444455556666", "workspacePaths": [str(proj)]}
                    ).encode("utf-8"),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={
                        "HOME": td,
                        "PATH": "",
                        "AVI_TEST_TTY_PATH": slave_tty,
                        "AGENT_VOICE_INPUT_HOST_TAG": "srv1",
                        "TMUX_PANE": "",
                    },
                    timeout=5.0,
                    check=False,
                )
                self.assertEqual(p_agy.returncode, 0, msg=p_agy.stderr.decode("utf-8", errors="replace"))
                self.assertEqual(json.loads(p_agy.stdout.decode("utf-8")), {})
                rlist, _, _ = select.select([master_fd], [], [], 0.3)
                self.assertTrue(rlist, "remote-title-hook.sh must still find python3 and write OSC 2 under PATH=''")
                osc = os.read(master_fd, 4096).decode("utf-8")
                self.assertEqual(osc, "\033]2;agy [#abcdef12] · demo-repo [@srv1]\007")
            finally:
                os.close(master_fd)
                os.close(slave_fd)

        # Missing python3 fallback under POSIX /bin/sh & bash: agy/gemini emit {} and exit 0; claude/auto stay silent and exit 0
        bash_bin = "/bin/bash" if os.path.isfile("/bin/bash") else "/usr/bin/bash"
        wrapper = (
            'command() { if [ "${1:-}" = "-v" ] && [ "${2:-}" = "python3" ]; then return 1; fi; '
            'builtin command "$@"; }; '
            'source "$1" "$2"'
        )
        for mode, want_stdout in (("agy", "{}\n"), ("gemini", "{}\n"), ("claude", ""), ("auto", "")):
            with self.subTest(missing_python3_mode=mode):
                p_miss = subprocess.run(
                    [bash_bin, "-c", wrapper, "_", str(hook_sh), mode],
                    input=b"{}",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={"HOME": "/nonexistent", "PATH": ""},
                    timeout=5.0,
                    check=False,
                )
                self.assertEqual(p_miss.returncode, 0, msg=p_miss.stderr.decode("utf-8", errors="replace"))
                self.assertEqual(p_miss.stdout.decode("utf-8"), want_stdout)


class CliTextUxDriftAndIntegrateTipTests(unittest.TestCase):
    def test_drift_reasons_flags_and_doctor_keys_cleanup(self) -> None:
        parser = cli_mod._build_parser()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            home.mkdir(mode=0o700)
            rt.mkdir(mode=0o700)
            harden_private_path(home, mode=0o700, is_dir=True)
            harden_private_path(rt, mode=0o700, is_dir=True)

            env_base = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-dash-ux-test-1",
            }
            cfg = Config(refiner=RefinerConfig(provider="off"))

            # Version downgrade / non-upgrade direction says "version changed"
            d_down = describe_daemon_drift(
                {"version": "99.0.0", "build_id": "abc123456789"},
                current_version=__version__,
                current_build_id="def987654321",
            )
            self.assertTrue(d_down["drifted"])
            self.assertIn("version changed (99.0.0 ->", d_down["reason"])

            # Code updated on disk (same version) + 2 CLI flags and 3+ CLI flags
            fake_code_drift = {
                "ok": True,
                "pid": 24438,
                "state": "idle",
                "version": __version__,
                "build_id": "000000000000",
                "asr_provider": "dashscope",
                "refiner_provider": "off",
                "pipeline": {
                    "asr": {"provider": "dashscope", "model": "qwen3-asr-flash", "ready": True},
                    "refiner": {
                        "configured_provider": "off",
                        "provider": "off",
                        "model": "",
                        "effort": "",
                        "bypassed": False,
                    },
                    "summary": "ASR dashscope/qwen3-asr-flash -> Refiner off",
                },
            }

            out_two = io.StringIO()
            with (
                mock.patch("agent_voice_input.control_ipc.send_control_command", return_value=dict(fake_code_drift)),
                mock.patch("sys.stdout", out_two),
            ):
                rc_2 = cli_run_mod._cmd_start(
                    parser.parse_args(["start", "--asr", "dashscope", "--refiner", "off"]),
                    env_base,
                    cfg=cfg,
                )
            self.assertEqual(rc_2, 0)
            txt_2 = out_two.getvalue()
            self.assertIn(f"Daemon    already running (v{__version__}, pid=24438, idle)", txt_2)
            self.assertIn("Notice    code updated on disk (000000000000 ->", txt_2)
            self.assertIn("new CLI flags passed (--asr-provider, --refiner-provider)", txt_2)
            self.assertIn("ASR       dashscope / qwen3-asr-flash", txt_2)
            self.assertIn("Refiner   off", txt_2)
            self.assertIn("Next      run 'agent-voice-input restart' to apply changes", txt_2)

            out_three = io.StringIO()
            with (
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={**fake_code_drift, "build_id": ""},
                ),
                mock.patch("sys.stdout", out_three),
            ):
                rc_3 = cli_run_mod._cmd_start(
                    parser.parse_args(
                        ["start", "--asr", "dashscope", "--asr-model", "qwen3-asr-flash", "--refiner", "off"]
                    ),
                    env_base,
                    cfg=cfg,
                )
            self.assertEqual(rc_3, 0)
            self.assertIn("Notice    new CLI flags passed (3 overrides)", out_three.getvalue())

            # Doctor separates [asr] and [keys] (only lists configured keys, no 8x 'not set' spam)
            out_doc = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("agent_voice_input.cli_doctor._os_compat.host_platform_tag", return_value="linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.send_control_command", return_value=dict(fake_code_drift)),
                mock.patch("sys.stdout", out_doc),
            ):
                rc_doc = cli_doctor_mod._cmd_doctor(cfg, env_base)
            self.assertEqual(rc_doc, 0)
            doc_txt = out_doc.getvalue()
            self.assertIn("[daemon]    WARN code updated on disk (000000000000 ->", doc_txt)
            self.assertIn("[keys]      dashscope=OK (via DASHSCOPE_API_KEY)", doc_txt)
            self.assertNotIn("openrouter=not set", doc_txt)
            self.assertIn("Next: run 'agent-voice-input restart' to apply changes (code updated on disk", doc_txt)

    def test_start_restart_integrate_tip_matrix_and_stop_format(self) -> None:
        from agent_voice_input.integrate import CLAUDE_HOOK_COMMAND

        parser = cli_mod._build_parser()

        class _LiveProc:
            pid = 24438
            returncode = None

            def poll(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            home.mkdir()
            rt.mkdir()
            (rt / "diag.jsonl").write_text('{"ok": true}\n', encoding="utf-8")

            def _run_start_case(
                *,
                plat: str,
                extra_env: dict[str, str],
                restarted_from: int | None = None,
                is_wsl_val: bool = False,
            ) -> str:
                calls = [0]

                def _ctrl(_rt: Path, _req: dict[str, object], timeout_sec: float = 1.0) -> dict[str, object]:
                    calls[0] += 1
                    if calls[0] == 1:
                        raise ConnectionRefusedError("stopped")
                    return {"ok": True, "pid": 24438, "state": "idle", "shim_ok": True}

                env_case = {
                    "HOME": str(home),
                    "PATH": "",
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                    "DOUBAO_SPEECH_API_KEY": "db-tip-matrix-key",
                    **extra_env,
                }
                buf = io.StringIO()
                eff_tag = "wsl" if is_wsl_val else plat
                with (
                    mock.patch("sys.platform", plat),
                    mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                    mock.patch("agent_voice_input.integrate._os_compat.host_platform_tag", return_value=eff_tag),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=is_wsl_val),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch("agent_voice_input.platform_macos.compile_mac_shim", return_value=(None, "")),
                    mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=_ctrl),
                    mock.patch.object(cli_run_mod.subprocess, "Popen", return_value=_LiveProc()),
                    mock.patch.object(cli_ping_mod, "_run_startup_preflight_ping", return_value=[]),
                    mock.patch("sys.stdout", buf),
                    mock.patch("sys.stderr", io.StringIO()),
                ):
                    rc = cli_run_mod._cmd_start(
                        parser.parse_args(["start"]),
                        env_case,
                        cfg=Config(refiner=RefinerConfig(provider="off")),
                        restarted_from_pid=restarted_from,
                    )
                self.assertEqual(rc, 0)
                return buf.getvalue()

            expected_tip_block = (
                "Tip       run 'agent-voice-input integrate' (for claude, codex)\n"
                "          Only needed if running multiple non-tmux windows in the same directory; without it, multi-window sessions may lose context or mix up project terms."
            )

            # 1. No supported CLIs installed -> silent
            out_none = _run_start_case(plat="linux", extra_env={"WSL_DISTRO_NAME": "Ubuntu"}, is_wsl_val=True)
            self.assertNotIn("integrate", out_none)
            self.assertNotIn("Without it", out_none)
            self.assertIn(f"Daemon    started (v{__version__}, pid=24438)", out_none)
            self.assertIn("ASR       doubao / bigmodel (DOUBAO_SPEECH_API_KEY)", out_none)
            self.assertIn("Refiner   off", out_none)

            # Install unconfigured claude + codex
            (home / ".claude").mkdir()
            (home / ".codex").mkdir()

            # 2. WSL2 without tmux -> emits aligned 2-line Tip with impact explanation
            out_wsl = _run_start_case(plat="linux", extra_env={"WSL_DISTRO_NAME": "Ubuntu"}, is_wsl_val=True)
            self.assertIn(expected_tip_block, out_wsl)

            # 3. Inside tmux (any OS) -> silent
            out_wsl_tmux = _run_start_case(
                plat="linux",
                extra_env={"WSL_DISTRO_NAME": "Ubuntu", "TMUX": "/tmp/tmux-1000/default,123,0"},
                is_wsl_val=True,
            )
            self.assertNotIn("integrate", out_wsl_tmux)
            self.assertNotIn("Without it", out_wsl_tmux)

            # 4. macOS confirmed zero-hook terminals -> silent (case-insensitive)
            for term in ("ghostty", "Ghostty", "Apple_Terminal", "iTerm.app"):
                with self.subTest(macos_zero_hook_term=term):
                    out_mac_ok = _run_start_case(plat="darwin", extra_env={"TERM_PROGRAM": term})
                    self.assertNotIn("integrate", out_mac_ok)
                    self.assertNotIn("Without it", out_mac_ok)

            # 5. macOS tmux (even with unknown/other TERM_PROGRAM) -> silent
            out_mac_tmux = _run_start_case(
                plat="darwin",
                extra_env={"TMUX": "/tmp/tmux-501/default,99,0", "TERM_PROGRAM": "WezTerm"},
            )
            self.assertNotIn("integrate", out_mac_tmux)

            # 6. macOS unknown/empty TERM_PROGRAM or non-zero-hook terminal -> fallback 2-line Tip
            for term in ("", "WezTerm", "Alacritty"):
                with self.subTest(macos_fallback_term=term or "<unset>"):
                    ex = {"TERM_PROGRAM": term} if term else {}
                    out_mac_fb = _run_start_case(plat="darwin", extra_env=ex, restarted_from=24335)
                    self.assertIn(f"Daemon    restarted (v{__version__}, pid=24335 -> 24438)", out_mac_fb)
                    self.assertIn(expected_tip_block, out_mac_fb)

            # 7. Configure both claude and codex -> silent even on WSL2 without tmux
            (home / ".claude" / "settings.json").write_text(
                json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": CLAUDE_HOOK_COMMAND}]}]}}),
                encoding="utf-8",
            )
            (home / ".codex" / "config.toml").write_text(
                '[tui]\nterminal_title = ["spinner", "thread-id"]\n',
                encoding="utf-8",
            )
            out_all_done = _run_start_case(plat="linux", extra_env={"WSL_DISTRO_NAME": "Ubuntu"}, is_wsl_val=True)
            self.assertNotIn("integrate", out_all_done)
            self.assertNotIn("Without it", out_all_done)

            # 8. `_cmd_stop` aligned output: running vs already stopped
            (rt / "daemon.pid").write_text("999998\n", encoding="utf-8")
            stop_live_out = io.StringIO()
            pid_probe_patch = (
                mock.patch.object(cli_run_mod, "_probe_pid_liveness", return_value="gone")
                if os.name == "nt"
                else mock.patch.object(cli_run_mod.os, "kill", side_effect=ProcessLookupError(3, "gone"))
            )
            with (
                mock.patch("agent_voice_input.control_ipc.send_control_command", return_value={"ok": True}),
                pid_probe_patch,
                mock.patch("sys.stdout", stop_live_out),
            ):
                self.assertEqual(cli_run_mod._cmd_stop({"HOME": str(home), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}), 0)
            self.assertEqual(stop_live_out.getvalue().strip(), "Daemon    stopped (pid=999998)")

            stop_idle_out = io.StringIO()
            with (
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=ConnectionRefusedError("down")),
                mock.patch("sys.stdout", stop_idle_out),
            ):
                self.assertEqual(cli_run_mod._cmd_stop({"HOME": str(home), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}), 0)
            self.assertEqual(stop_idle_out.getvalue().strip(), "Daemon    stopped (not running)")

    def test_relative_agent_voice_input_home_clean_exit_2_no_double_traceback(self) -> None:
        for argv in (["hotwords", "path", "--json"], ["init"]):
            with self.subTest(argv=argv):
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, {"AGENT_VOICE_INPUT_HOME": "relative/dir"}, clear=False),
                    mock.patch("sys.stdout", out_buf),
                    mock.patch("sys.stderr", err_buf),
                ):
                    rc = cli_mod.main(argv)
                self.assertEqual(rc, 2)
                err_txt = err_buf.getvalue()
                self.assertTrue(err_txt.startswith("config error: "), err_txt)
                self.assertNotIn("Traceback", err_txt)
                self.assertEqual(len(err_txt.strip().splitlines()), 1, err_txt)

    @unittest.skipIf(os.name == "nt", "POSIX-only: LC_ALL=C surrogate-escaped UTF-8 filesystem path recovery")
    def test_hotwords_path_json_recovers_surrogate_escaped_cjk_and_ascii_stdout(self) -> None:
        # Simulate Linux strict LC_ALL=C surrogate-escaped UTF-8 path bytes in str
        cjk_bytes = "/tmp/中文家目录/hotwords/personal.txt".encode("utf-8")
        surrogate_path_str = cjk_bytes.decode("ascii", errors="surrogateescape")
        self.assertTrue(any(0xDC80 <= ord(ch) <= 0xDCFF for ch in surrogate_path_str))

        fake_hw_path = Path(surrogate_path_str)
        with (
            mock.patch.object(cli_common_mod.os, "lstat", side_effect=FileNotFoundError),
            mock.patch.object(cli_common_mod.os.path, "realpath", side_effect=lambda p: p),
        ):
            info = cli_common_mod._inspect_hotwords_path_info(fake_hw_path)
        self.assertEqual(info["path"], "/tmp/中文家目录/hotwords/personal.txt")
        self.assertEqual(info["realpath"], "/tmp/中文家目录/hotwords/personal.txt")
        self.assertEqual(info["dir"], "/tmp/中文家目录/hotwords")
        self.assertNotIn("?", info["path"])

        # Under non-UTF-8 stdout (e.g., PYTHONIOENCODING=ascii), _json_dumps_stdout escapes to \uXXXX losslessly
        class _AsciiOut:
            encoding = "ascii"

        with mock.patch("sys.stdout", _AsciiOut()):
            dumped = cli_common_mod._json_dumps_stdout(info, indent=2)
        self.assertTrue(dumped.isascii(), dumped)
        parsed = json.loads(dumped)
        self.assertEqual(parsed["path"], "/tmp/中文家目录/hotwords/personal.txt")
        self.assertNotIn("?", parsed["path"])

        # doctor --json reuses recovered path_info["path"] and emits lossless ASCII JSON via _json_dumps_stdout
        from agent_voice_input.hotwords import HotwordsTable

        surrogate_home = "/tmp/中文家目录".encode("utf-8").decode("ascii", errors="surrogateescape")

        class _AsciiStringIO(io.StringIO):
            encoding = "ascii"

        with tempfile.TemporaryDirectory() as td:
            cfg = Config()
            doc_env = {"AGENT_VOICE_INPUT_HOME": surrogate_home}
            creds = resolve_credentials(cfg, doc_env)
            st = cli_doctor_mod._DoctorState(
                cfg=cfg,
                env=doc_env,
                creds=creds,
                rt_dir=Path(td),
                as_json=True,
                all_secrets=(),
                pipeline=explain_pipeline_selection(cfg, creds, doc_env),
            )
            with (
                mock.patch.object(cli_common_mod.os, "lstat", side_effect=FileNotFoundError),
                mock.patch.object(cli_common_mod.os.path, "realpath", side_effect=lambda p: p),
                mock.patch("agent_voice_input.hotwords.load_hotwords_table", return_value=HotwordsTable(exists=False)),
            ):
                cli_doctor_mod._doctor_check_hotwords(st)
            self.assertEqual(st.hotwords_report["path"], "/tmp/中文家目录/hotwords/personal.txt")

            ascii_buf = _AsciiStringIO()
            with mock.patch("sys.stdout", ascii_buf):
                cli_doctor_mod._doctor_emit_json_report(st, include_ping=False)
            raw_doc_json = ascii_buf.getvalue()
            self.assertTrue(raw_doc_json.isascii(), raw_doc_json)
            doc_parsed = json.loads(raw_doc_json)
            self.assertEqual(doc_parsed["hotwords"]["path"], "/tmp/中文家目录/hotwords/personal.txt")
            self.assertNotIn("?", doc_parsed["hotwords"]["path"])


if __name__ == "__main__":
    unittest.main()
