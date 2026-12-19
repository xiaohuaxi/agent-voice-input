"""Cross-platform offline unit tests for Windows HKCU\\...\\Run autostart (cli_service)."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

from agent_voice_input import _os_compat, cli, cli_run, cli_service
from agent_voice_input.config import ConfigError


def _isolated_env(base: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    app_home = base / "avi_home"
    local_app = base / "localappdata"
    user_home = base / "userprofile"
    app_home.mkdir(parents=True, exist_ok=True)
    local_app.mkdir(parents=True, exist_ok=True)
    user_home.mkdir(parents=True, exist_ok=True)
    env = {
        "AGENT_VOICE_INPUT_HOME": str(app_home),
        "LOCALAPPDATA": str(local_app),
        "HOME": str(user_home),
        "USERPROFILE": str(user_home),
    }
    if extra:
        env.update(extra)
    return env


class _FakeWinreg:
    """Minimal in-memory stdlib ``winreg`` double for cross-platform tests."""

    HKEY_CURRENT_USER = 0x80000001
    KEY_QUERY_VALUE = 0x0001
    KEY_SET_VALUE = 0x0002
    REG_SZ = 1

    def __init__(self, *, create_run_key: bool = True) -> None:
        self.keys: dict[tuple[int, str], dict[str, tuple[int, object]]] = {}
        if create_run_key:
            self.keys[(self.HKEY_CURRENT_USER, cli_service.WINDOWS_RUN_KEY_PATH)] = {}
        self.open_handles: set[int] = set()
        self._next_handle = 100
        self.set_calls: list[tuple[str, int, str]] = []
        self.delete_calls: list[str] = []
        self.fail_open: Exception | None = None
        self.fail_set: Exception | None = None
        self.fail_delete: Exception | None = None

    def _alloc(self, hkey: int, sub_key: str) -> tuple[int, tuple[int, str]]:
        handle = self._next_handle
        self._next_handle += 1
        self.open_handles.add(handle)
        return handle, (hkey, sub_key)

    def CreateKeyEx(self, hkey: int, sub_key: str, _reserved: int, _access: int) -> tuple[int, tuple[int, str]]:
        if self.fail_open is not None:
            raise self.fail_open
        self.keys.setdefault((hkey, sub_key), {})
        return self._alloc(hkey, sub_key)

    def OpenKey(self, hkey: int, sub_key: str, _reserved: int, _access: int) -> tuple[int, tuple[int, str]]:
        if self.fail_open is not None:
            raise self.fail_open
        if (hkey, sub_key) not in self.keys:
            raise FileNotFoundError(sub_key)
        return self._alloc(hkey, sub_key)

    def QueryValueEx(self, key: tuple[int, tuple[int, str]], value_name: str) -> tuple[object, int]:
        handle, kpath = key
        if handle not in self.open_handles:
            raise OSError("closed registry handle")
        store = self.keys.get(kpath, {})
        if value_name not in store:
            raise FileNotFoundError(value_name)
        reg_type, val = store[value_name]
        return val, reg_type

    def SetValueEx(self, key: tuple[int, tuple[int, str]], value_name: str, _reserved: int, reg_type: int, value: str) -> None:
        if self.fail_set is not None:
            raise self.fail_set
        handle, kpath = key
        if handle not in self.open_handles:
            raise OSError("closed registry handle")
        self.keys.setdefault(kpath, {})[value_name] = (reg_type, value)
        self.set_calls.append((value_name, reg_type, value))

    def DeleteValue(self, key: tuple[int, tuple[int, str]], value_name: str) -> None:
        if self.fail_delete is not None:
            raise self.fail_delete
        handle, kpath = key
        if handle not in self.open_handles:
            raise OSError("closed registry handle")
        store = self.keys.get(kpath, {})
        if value_name not in store:
            raise FileNotFoundError(value_name)
        del store[value_name]
        self.delete_calls.append(value_name)

    def CloseKey(self, key: tuple[int, tuple[int, str]]) -> None:
        handle, _ = key
        self.open_handles.discard(handle)


class TestWindowsAutostartCommandBuilder(unittest.TestCase):
    def test_installed_wheel_prefers_pythonw_and_quotes_spaces(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-win-py ") as td:
            py_dir = Path(td) / "Python 312"
            py_dir.mkdir(parents=True)
            py_exe = py_dir / "python.exe"
            pyw_exe = py_dir / "pythonw.exe"
            py_exe.write_bytes(b"")
            pyw_exe.write_bytes(b"")

            fake_pkg_file = Path(td) / "Lib" / "site-packages" / "agent_voice_input" / "cli_service.py"
            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                cmd, argv = cli_service.build_windows_autostart_command(
                    python_executable=str(py_exe),
                    env={"LOCALAPPDATA": r"C:\Users\Alice Smith\AppData\Local"},
                    package_file=fake_pkg_file,
                )

            self.assertEqual(argv, [str(pyw_exe), "-m", "agent_voice_input.cli", "daemon"])
            self.assertTrue(cmd.startswith(f'"{pyw_exe}"'))
            self.assertIn("-m agent_voice_input.cli daemon", cmd)
            self.assertEqual(cli_service._extract_command_executable(cmd), str(pyw_exe))

    def test_explicit_home_source_dir_and_config_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-win-src ") as td:
            root = Path(td)
            (root / "pyproject.toml").write_text("[project]\nname='agent-voice-input'\n", encoding="utf-8")
            src_dir = root / "src"
            pkg_file = src_dir / "agent_voice_input" / "cli_service.py"
            pkg_file.parent.mkdir(parents=True)
            pkg_file.write_text("# stub\n", encoding="utf-8")

            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                cmd, argv = cli_service.build_windows_autostart_command(
                    python_executable=r"C:\Program Files\Python312\pythonw.exe",
                    config_path=r"C:\Users\Alice Smith\avi cfg\config.toml",
                    env={
                        "AGENT_VOICE_INPUT_HOME": r"C:\Users\Alice Smith\My Data",
                        "PYTHONPATH": str(src_dir),
                    },
                    package_file=pkg_file,
                )

            self.assertEqual(argv[0], r"C:\Program Files\Python312\pythonw.exe")
            self.assertEqual(argv[1], "-c")
            self.assertIn("sys.path.insert(0,", argv[2])
            self.assertIn("AGENT_VOICE_INPUT_HOME", argv[2])
            self.assertIn("My Data", argv[2])
            self.assertIn("agent_voice_input.cli", argv[2])
            self.assertEqual(argv[3], "daemon")
            self.assertEqual(argv[4], "--config")
            self.assertEqual(argv[5], r"C:\Users\Alice Smith\avi cfg\config.toml")
            self.assertIn('"C:\\Program Files\\Python312\\pythonw.exe"', cmd)
            self.assertIn('"C:\\Users\\Alice Smith\\avi cfg\\config.toml"', cmd)

    def test_pythonpath_match_without_src_pyproject_and_tilde_and_empty_exe_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-pp-") as td:
            custom_root = Path(td) / "custom_libs"
            pkg_file = custom_root / "agent_voice_input" / "cli_service.py"
            pkg_file.parent.mkdir(parents=True)
            pkg_file.write_text("# stub\n", encoding="utf-8")

            cmd, argv = cli_service.build_windows_autostart_command(
                python_executable=r"C:\Python312\pythonw.exe",
                env={
                    "PYTHONPATH": f"{custom_root};C:\\other",
                    "AGENT_VOICE_INPUT_CONFIG": "~/my.toml",
                    "USERPROFILE": td,
                    "HOME": td,
                },
                package_file=pkg_file,
            )
            self.assertEqual(argv[1], "-c")
            self.assertEqual(argv[3], "daemon")
            self.assertEqual(argv[4], "--config")
            self.assertTrue(argv[5].endswith("my.toml"))
            self.assertEqual(cli_service._extract_command_executable(cmd), r"C:\Python312\pythonw.exe")

            with self.assertRaises(ValueError):
                cli_service.build_windows_autostart_command(python_executable="   ")

            self.assertEqual(cli_service._extract_command_executable(""), "")
            self.assertEqual(cli_service._extract_command_executable('"C:\\No Close'), "C:\\No Close")

    def test_rejects_relative_agent_voice_input_home_aligned_with_config(self) -> None:
        for bad_home in ("relative", "./relative", "sub/dir", "C:relative"):
            with self.assertRaises(ConfigError, msg=f"expected ConfigError for {bad_home!r}"):
                cli_service.build_windows_autostart_command(
                    python_executable=r"C:\Python312\pythonw.exe",
                    env={"AGENT_VOICE_INPUT_HOME": bad_home},
                )

        # Relative --config remains allowed (resolved to an absolute path).
        _cmd, argv = cli_service.build_windows_autostart_command(
            python_executable=r"C:\Python312\pythonw.exe",
            config_path="relative_cfg.toml",
            env={},
            source_dir="",
        )
        self.assertIn("--config", argv)
        cfg_val = argv[argv.index("--config") + 1]
        self.assertTrue(Path(cfg_val).is_absolute())

    def test_redacts_secrets_in_registry_commands_and_error_output(self) -> None:
        secret_tok = "sk-proj-TestSecretToken1234567890abcdef"
        reg = _FakeWinreg()
        reg.keys[(reg.HKEY_CURRENT_USER, cli_service.WINDOWS_RUN_KEY_PATH)][
            cli_service.WINDOWS_AUTOSTART_VALUE_NAME
        ] = (
            reg.REG_SZ,
            f'"C:\\Python312\\pythonw.exe" --api-key {secret_tok}',
        )
        with (
            mock.patch.object(cli_service, "is_native_windows", return_value=True),
            mock.patch.object(cli_service, "_load_winreg", return_value=reg),
            mock.patch.object(_os_compat, "is_windows", return_value=True),
        ):
            st = cli_service.get_windows_autostart_status(
                python_executable=r"C:\Python312\pythonw.exe",
                env={"OPENAI_API_KEY": secret_tok},
                source_dir="",
                winreg_mod=reg,
            )
            self.assertNotIn(secret_tok, st["command"])
            self.assertIn("[REDACTED]", st["command"])

            inst = cli_service.install_windows_autostart(
                python_executable=r"C:\Python312\pythonw.exe",
                env={"OPENAI_API_KEY": secret_tok},
                source_dir="",
                winreg_mod=reg,
            )
            self.assertNotIn(secret_tok, inst["previous_command"])

            # Put secret back and verify uninstall redacts previous_command.
            reg.keys[(reg.HKEY_CURRENT_USER, cli_service.WINDOWS_RUN_KEY_PATH)][
                cli_service.WINDOWS_AUTOSTART_VALUE_NAME
            ] = (reg.REG_SZ, f"old --token={secret_tok}")
            uninst = cli_service.uninstall_windows_autostart(
                env={"OPENAI_API_KEY": secret_tok},
                winreg_mod=reg,
            )
            self.assertNotIn(secret_tok, uninst["previous_command"])
            self.assertIn("[REDACTED]", uninst["previous_command"])

        # Exceptions carrying secrets are redacted in both JSON and text stderr.
        with tempfile.TemporaryDirectory(prefix="avi-redact-err-") as td:
            iso_env = _isolated_env(Path(td), {"OPENAI_API_KEY": secret_tok})
            bad_reg = _FakeWinreg()
            bad_reg.fail_open = PermissionError(f"denied while reading {secret_tok}")
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch.object(cli_service, "is_native_windows", return_value=True),
                mock.patch.object(cli_service, "_load_winreg", return_value=bad_reg),
            ):
                for subcmd in ("install-service", "uninstall-service", "service-status"):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc = cli.main([subcmd, "--json"])
                    self.assertEqual(rc, 1)
                    self.assertNotIn(secret_tok, out.getvalue())

                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        rc = cli.main([subcmd])
                    self.assertEqual(rc, 1)
                    self.assertNotIn(secret_tok, err.getvalue())
            # No leftover launcher files remain after registry failure.
            self.assertEqual(list((Path(iso_env["AGENT_VOICE_INPUT_HOME"])).glob("*.pyw")), [])


class TestWindowsAutostartRegistryLifecycle(unittest.TestCase):
    def test_install_status_uninstall_idempotent_lifecycle(self) -> None:
        reg = _FakeWinreg(create_run_key=False)
        with tempfile.TemporaryDirectory(prefix="avi-svc-") as td:
            py_exe = Path(td) / "python.exe"
            pyw_exe = Path(td) / "pythonw.exe"
            py_exe.write_bytes(b"")
            pyw_exe.write_bytes(b"")
            fake_pkg = Path(td) / "site-packages" / "agent_voice_input" / "cli_service.py"

            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                # Status before Run key even exists.
                st0 = cli_service.get_windows_autostart_status(
                    python_executable=str(py_exe),
                    env={},
                    package_file=fake_pkg,
                    winreg_mod=reg,
                )
                self.assertTrue(st0["ok"])
                self.assertFalse(st0["installed"])
                self.assertFalse(st0["matches_current"])
                self.assertEqual(reg.open_handles, set())

                iso_home = Path(td) / "avi_home"
                iso_env = {"AGENT_VOICE_INPUT_HOME": str(iso_home)}
                # Uninstall when Run key missing is idempotent.
                u0 = cli_service.uninstall_windows_autostart(env=iso_env, winreg_mod=reg)
                self.assertTrue(u0["ok"])
                self.assertFalse(u0["removed"])
                self.assertEqual(reg.open_handles, set())

                # First install writes REG_SZ.
                inst1 = cli_service.install_windows_autostart(
                    python_executable=str(py_exe),
                    env={},
                    package_file=fake_pkg,
                    winreg_mod=reg,
                )
                self.assertTrue(inst1["ok"])
                self.assertTrue(inst1["installed"])
                self.assertTrue(inst1["changed"])
                self.assertTrue(inst1["uses_pythonw"])
                self.assertEqual(len(reg.set_calls), 1)
                self.assertEqual(reg.open_handles, set())

                # Second identical install is idempotent (changed=False, no redundant write).
                inst2 = cli_service.install_windows_autostart(
                    python_executable=str(py_exe),
                    env={},
                    package_file=fake_pkg,
                    winreg_mod=reg,
                )
                self.assertTrue(inst2["ok"])
                self.assertFalse(inst2["changed"])
                self.assertEqual(len(reg.set_calls), 1)

                # Status reports installed + matches_current + executable_exists.
                st1 = cli_service.get_windows_autostart_status(
                    python_executable=str(py_exe),
                    env={},
                    package_file=fake_pkg,
                    winreg_mod=reg,
                )
                self.assertTrue(st1["installed"])
                self.assertTrue(st1["matches_current"])
                self.assertTrue(st1["executable_exists"])
                self.assertEqual(st1["command"], inst1["command"])

                # First uninstall removes value; second uninstall is idempotent.
                u1 = cli_service.uninstall_windows_autostart(env=iso_env, winreg_mod=reg)
                self.assertTrue(u1["ok"])
                self.assertTrue(u1["removed"])
                self.assertEqual(u1["previous_command"], inst1["command"])
                self.assertEqual(reg.open_handles, set())

                u2 = cli_service.uninstall_windows_autostart(env=iso_env, winreg_mod=reg)
                self.assertTrue(u2["ok"])
                self.assertFalse(u2["removed"])
                self.assertEqual(reg.open_handles, set())

    def test_cli_subcommands_windows_and_non_windows(self) -> None:
        reg = _FakeWinreg()
        # 1. Non-Windows rejection (human + JSON)
        with (
            mock.patch.object(cli_service, "is_native_windows", return_value=False),
            mock.patch.object(cli_service.sys, "platform", "darwin"),
        ):
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(["install-service"])
            self.assertEqual(rc, 1)
            self.assertIn("launchd", err.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["service-status", "--json"])
            self.assertEqual(rc, 1)
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["ok"])
            self.assertFalse(payload["supported"])

            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(["uninstall-service"])
            self.assertEqual(rc, 1)

        # 2. Native Windows CLI end-to-end via cli.main (JSON + human)
        with tempfile.TemporaryDirectory(prefix="avi-svc-cli-") as td:
            iso_env = _isolated_env(Path(td))
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch.object(cli_service, "is_native_windows", return_value=True),
                mock.patch.object(cli_service, "_load_winreg", return_value=reg),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["install-service", "--json"])
                self.assertEqual(rc, 0)
                inst_json = json.loads(out.getvalue())
                self.assertTrue(inst_json["ok"])
                self.assertTrue(inst_json["installed"])
                self.assertTrue(inst_json["changed"])
                self.assertLessEqual(len(inst_json["command"]), cli_service.WINDOWS_RUN_VALUE_MAX_CHARS)

                # Human output on idempotent re-install and status.
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["install-service"])
                self.assertEqual(rc, 0)
                self.assertIn("already up to date", out.getvalue())

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["service-status"])
                self.assertEqual(rc, 0)
                self.assertIn("matches current install", out.getvalue())

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["service-status", "--json"])
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(out.getvalue())["installed"])

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["uninstall-service", "--json"])
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(out.getvalue())["removed"])

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["uninstall-service"])
                self.assertEqual(rc, 0)
                self.assertIn("not installed", out.getvalue())

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["service-status"])
                self.assertEqual(rc, 0)
                self.assertIn("not installed", out.getvalue())

        # 3. Registry error handling across all three commands (fully isolated env)
        with tempfile.TemporaryDirectory(prefix="avi-svc-err-") as td:
            iso_env = _isolated_env(Path(td))
            bad_reg = _FakeWinreg()
            bad_reg.fail_open = PermissionError("access denied")
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch.object(cli_service, "is_native_windows", return_value=True),
                mock.patch.object(cli_service, "_load_winreg", return_value=bad_reg),
            ):
                for subcmd in ("install-service", "uninstall-service", "service-status"):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc = cli.main([subcmd, "--json"])
                    self.assertEqual(rc, 1)
                    self.assertFalse(json.loads(out.getvalue())["ok"])

                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        rc = cli.main([subcmd])
                    self.assertEqual(rc, 1)
                    self.assertIn("access denied", err.getvalue())
            self.assertEqual(list((Path(iso_env["AGENT_VOICE_INPUT_HOME"])).glob("*.pyw")), [])

    def test_run_260_char_limit_direct_launcher_fallback_and_extreme_reject(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-run260-") as td:
            base = Path(td)
            py_dir = base / "py"
            py_dir.mkdir()
            pyw_exe = py_dir / "pythonw.exe"
            pyw_exe.write_bytes(b"")

            # Scenario 1: Direct command <= 260 chars writes directly with zero extra launcher file.
            app_home_short = base / "h1"
            reg1 = _FakeWinreg()
            inst_short = cli_service.install_windows_autostart(
                python_executable=str(pyw_exe),
                env={"HOME": str(app_home_short)},
                source_dir="",
                winreg_mod=reg1,
            )
            self.assertTrue(inst_short["ok"])
            self.assertTrue(inst_short["installed"])
            self.assertFalse(inst_short["uses_launcher"])
            self.assertEqual(inst_short["launcher_path"], "")
            self.assertLessEqual(len(inst_short["command"]), cli_service.WINDOWS_RUN_VALUE_MAX_CHARS)
            self.assertFalse((app_home_short / ".agent-voice-input" / cli_service.WINDOWS_AUTOSTART_LAUNCHER_FILENAME).exists())

            # Scenario 2: Direct command > 260 chars falls back to managed hashed launcher .pyw.
            app_home_med = base / "h2"
            long_src = base / ("src_" + "x" * 90)
            long_cfg = base / ("cfg_" + "y" * 90) / "config.toml"
            direct_cmd, _ = cli_service.build_windows_autostart_command(
                python_executable=str(pyw_exe),
                config_path=str(long_cfg),
                env={"AGENT_VOICE_INPUT_HOME": str(app_home_med)},
                source_dir=str(long_src),
            )
            self.assertGreater(len(direct_cmd), cli_service.WINDOWS_RUN_VALUE_MAX_CHARS)

            reg2 = _FakeWinreg()
            inst_pyw = cli_service.install_windows_autostart(
                python_executable=str(pyw_exe),
                config_path=str(long_cfg),
                env={"AGENT_VOICE_INPUT_HOME": str(app_home_med)},
                source_dir=str(long_src),
                winreg_mod=reg2,
            )
            self.assertTrue(inst_pyw["ok"])
            self.assertTrue(inst_pyw["installed"])
            self.assertTrue(inst_pyw["uses_launcher"])
            self.assertLessEqual(len(inst_pyw["command"]), cli_service.WINDOWS_RUN_VALUE_MAX_CHARS)
            launcher_file = Path(inst_pyw["launcher_path"])
            self.assertTrue(launcher_file.is_file())
            self.assertEqual(launcher_file.parent, app_home_med)
            self.assertTrue(launcher_file.name.startswith(cli_service.WINDOWS_AUTOSTART_LAUNCHER_PREFIX))
            self.assertTrue(launcher_file.name.endswith(".pyw"))
            self.assertTrue(inst_pyw["command"].endswith(" daemon"))
            launcher_src = launcher_file.read_text(encoding="utf-8")
            self.assertIn(cli_service._LAUNCHER_MARKER, launcher_src)
            self.assertIn(repr(str(long_src)), launcher_src)
            self.assertIn(repr(str(app_home_med)), launcher_src)
            # On native Windows, _resolve_path_str preserves absolute drive/UNC paths verbatim
            # (including 8.3 short %TEMP% paths like C:\Users\RUNNER~1\... without calling
            # Path.resolve()); on POSIX cross-platform runs, POSIX temp paths fall through
            # to Path.resolve().
            expected_cfg = str(long_cfg) if os.name == "nt" else str(long_cfg.resolve())
            self.assertIn(repr(expected_cfg), launcher_src)
            self.assertIn("agent_voice_input.cli", launcher_src)

            # Explicit cross-platform regression: Windows 8.3 short paths (such as GitHub Actions
            # runner %TEMP% under C:\Users\RUNNER~1\...) are preserved verbatim in the launcher.
            short_src = r"C:\Users\RUNNER~1\AppData\Local\Temp\avi-83\src_" + "x" * 90
            short_cfg = r"C:\Users\RUNNER~1\AppData\Local\Temp\avi-83\cfg_" + "y" * 90 + r"\config.toml"
            short_home = r"C:\Users\RUNNER~1\AppData\Local\Temp\avi-83\h2"
            short_plan = cli_service._plan_windows_autostart(
                python_executable=r"C:\Python312\pythonw.exe",
                config_path=short_cfg,
                env={"AGENT_VOICE_INPUT_HOME": short_home},
                source_dir=short_src,
            )
            self.assertTrue(short_plan["uses_launcher"])
            self.assertLessEqual(len(short_plan["command"]), cli_service.WINDOWS_RUN_VALUE_MAX_CHARS)
            self.assertIn(repr(short_src), short_plan["launcher_script"])
            self.assertIn(repr(short_home), short_plan["launcher_script"])
            self.assertIn(repr(short_cfg), short_plan["launcher_script"])

            # Idempotent re-install reports changed=False; status recognizes managed launcher.
            inst_pyw_again = cli_service.install_windows_autostart(
                python_executable=str(pyw_exe),
                config_path=str(long_cfg),
                env={"AGENT_VOICE_INPUT_HOME": str(app_home_med)},
                source_dir=str(long_src),
                winreg_mod=reg2,
            )
            self.assertFalse(inst_pyw_again["changed"])

            st_pyw = cli_service.get_windows_autostart_status(
                python_executable=str(pyw_exe),
                config_path=str(long_cfg),
                env={"AGENT_VOICE_INPUT_HOME": str(app_home_med)},
                source_dir=str(long_src),
                winreg_mod=reg2,
            )
            self.assertTrue(st_pyw["installed"])
            self.assertTrue(st_pyw["uses_launcher"])
            self.assertTrue(st_pyw["matches_current"])
            self.assertEqual(st_pyw["launcher_path"], str(launcher_file))

            # Drift in managed launcher content flips matches_current=False.
            launcher_file.write_text(f"{cli_service._LAUNCHER_MARKER}\n# drifted\n", encoding="utf-8")
            st_drift = cli_service.get_windows_autostart_status(
                python_executable=str(pyw_exe),
                config_path=str(long_cfg),
                env={"AGENT_VOICE_INPUT_HOME": str(app_home_med)},
                source_dir=str(long_src),
                winreg_mod=reg2,
            )
            self.assertFalse(st_drift["matches_current"])

            # Restore managed launcher and verify uninstall removes both registry entry and .pyw file.
            cli_service.install_windows_autostart(
                python_executable=str(pyw_exe),
                config_path=str(long_cfg),
                env={"AGENT_VOICE_INPUT_HOME": str(app_home_med)},
                source_dir=str(long_src),
                winreg_mod=reg2,
            )
            uninst = cli_service.uninstall_windows_autostart(
                env={"AGENT_VOICE_INPUT_HOME": str(app_home_med)},
                winreg_mod=reg2,
            )
            self.assertTrue(uninst["ok"])
            self.assertTrue(uninst["removed"])
            self.assertTrue(uninst["launcher_removed"])
            self.assertFalse(launcher_file.exists())

            # Scenario 3: Extreme path where even "<pythonw.exe>" "<app_home>\agent_voice_input_launch_<8hex>.pyw" daemon > 260 chars
            # -> raises ValueError, preserves existing registry value, and does NOT create launcher file.
            reg3 = _FakeWinreg()
            existing_val = r'"C:\Existing\pythonw.exe" -m agent_voice_input.cli daemon'
            reg3.keys[(reg3.HKEY_CURRENT_USER, cli_service.WINDOWS_RUN_KEY_PATH)][
                cli_service.WINDOWS_AUTOSTART_VALUE_NAME
            ] = (reg3.REG_SZ, existing_val)

            extreme_py = r"C:\\" + ("very_long_python_dir\\" * 7) + "pythonw.exe"
            extreme_home = r"C:\\" + ("very_long_app_home_dir\\" * 7) + "avi"
            with self.assertRaisesRegex(ValueError, "260-character limit"):
                cli_service.install_windows_autostart(
                    python_executable=extreme_py,
                    env={"AGENT_VOICE_INPUT_HOME": extreme_home},
                    source_dir="",
                    winreg_mod=reg3,
                )
            self.assertEqual(reg3.set_calls, [])
            self.assertEqual(
                reg3.keys[(reg3.HKEY_CURRENT_USER, cli_service.WINDOWS_RUN_KEY_PATH)][
                    cli_service.WINDOWS_AUTOSTART_VALUE_NAME
                ][1],
                existing_val,
            )
            # Status remains read-only and non-throwing even when expected command exceeds 260 chars.
            st_ext = cli_service.get_windows_autostart_status(
                python_executable=extreme_py,
                env={"AGENT_VOICE_INPUT_HOME": extreme_home},
                source_dir="",
                winreg_mod=reg3,
            )
            self.assertTrue(st_ext["ok"])
            self.assertTrue(st_ext["installed"])
            self.assertFalse(st_ext["matches_current"])

    def test_direct_and_launcher_commands_pass_real_is_avi_daemon_pid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-pid-id-") as td:
            base = Path(td)
            pyw_exe = base / "pythonw.exe"
            pyw_exe.write_bytes(b"")
            app_home = base / "home"
            fake_pid = os.getpid() + 12345

            # 1. Direct wheel (-m) command
            plan_direct = cli_service._plan_windows_autostart(
                python_executable=str(pyw_exe),
                env={"HOME": str(app_home)},
                source_dir="",
            )
            self.assertFalse(plan_direct["uses_launcher"])
            with mock.patch.object(cli_run, "_read_process_cmdline", return_value=plan_direct["argv"]):
                self.assertTrue(cli_run._is_avi_daemon_pid(fake_pid))

            # 2. Direct source (-c) command (short paths staying under 260-char Run limit)
            plan_src = cli_service._plan_windows_autostart(
                python_executable=r"C:\Py\pythonw.exe",
                env={"AGENT_VOICE_INPUT_HOME": r"C:\avi"},
                source_dir=r"C:\src",
            )
            self.assertFalse(plan_src["uses_launcher"])
            with mock.patch.object(cli_run, "_read_process_cmdline", return_value=plan_src["argv"]):
                self.assertTrue(cli_run._is_avi_daemon_pid(fake_pid))

            # 3. Managed .pyw launcher fallback (> 260 chars direct command)
            long_src = base / ("src_" + "x" * 95)
            long_cfg = base / ("cfg_" + "y" * 95) / "config.toml"
            plan_pyw = cli_service._plan_windows_autostart(
                python_executable=str(pyw_exe),
                config_path=str(long_cfg),
                env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
                source_dir=str(long_src),
            )
            self.assertTrue(plan_pyw["uses_launcher"])
            self.assertLessEqual(len(plan_pyw["command"]), cli_service.WINDOWS_RUN_VALUE_MAX_CHARS)
            with mock.patch.object(cli_run, "_read_process_cmdline", return_value=plan_pyw["argv"]):
                self.assertTrue(cli_run._is_avi_daemon_pid(fake_pid))

    def test_launcher_atomic_update_preserves_old_on_registry_failure_and_blocks_unmanaged(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-atomic-upd-") as td:
            base = Path(td)
            pyw_exe = base / "pythonw.exe"
            pyw_exe.write_bytes(b"")
            app_home = base / "home"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}

            src_v1 = base / ("src_v1_" + "a" * 90)
            cfg_v1 = base / ("cfg_v1_" + "b" * 90) / "config.toml"
            src_v2 = base / ("src_v2_" + "c" * 90)
            cfg_v2 = base / ("cfg_v2_" + "d" * 90) / "config.toml"

            reg = _FakeWinreg()
            inst_v1 = cli_service.install_windows_autostart(
                python_executable=str(pyw_exe),
                config_path=str(cfg_v1),
                env=env,
                source_dir=str(src_v1),
                winreg_mod=reg,
            )
            self.assertTrue(inst_v1["uses_launcher"])
            old_launcher = Path(inst_v1["launcher_path"])
            old_cmd = inst_v1["command"]
            old_content = old_launcher.read_text(encoding="utf-8")

            # 1. Registry SetValueEx failure during update preserves old registry value & old launcher
            #    and rolls back the newly written hashed launcher file.
            reg.fail_set = PermissionError("registry set denied")
            with self.assertRaises(PermissionError):
                cli_service.install_windows_autostart(
                    python_executable=str(pyw_exe),
                    config_path=str(cfg_v2),
                    env=env,
                    source_dir=str(src_v2),
                    winreg_mod=reg,
                )
            reg.fail_set = None
            self.assertEqual(
                reg.keys[(reg.HKEY_CURRENT_USER, cli_service.WINDOWS_RUN_KEY_PATH)][
                    cli_service.WINDOWS_AUTOSTART_VALUE_NAME
                ][1],
                old_cmd,
            )
            self.assertTrue(old_launcher.is_file())
            self.assertEqual(old_launcher.read_text(encoding="utf-8"), old_content)
            self.assertEqual(list(app_home.glob("*.pyw")), [old_launcher])

            # 2. Registry CreateKeyEx failure during update also preserves old state cleanly.
            reg.fail_open = PermissionError("registry open denied")
            with self.assertRaises(PermissionError):
                cli_service.install_windows_autostart(
                    python_executable=str(pyw_exe),
                    config_path=str(cfg_v2),
                    env=env,
                    source_dir=str(src_v2),
                    winreg_mod=reg,
                )
            reg.fail_open = None
            self.assertEqual(list(app_home.glob("*.pyw")), [old_launcher])
            self.assertEqual(old_launcher.read_text(encoding="utf-8"), old_content)

            # 3. Non-managed file occupying target launcher path is refused without touching registry.
            plan_v2 = cli_service._plan_windows_autostart(
                python_executable=str(pyw_exe),
                config_path=str(cfg_v2),
                env=env,
                source_dir=str(src_v2),
            )
            v2_path = Path(plan_v2["launcher_path"])
            v2_path.write_text("# user custom script, NOT managed\nprint('keep')\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "non-managed file"):
                cli_service.install_windows_autostart(
                    python_executable=str(pyw_exe),
                    config_path=str(cfg_v2),
                    env=env,
                    source_dir=str(src_v2),
                    winreg_mod=reg,
                )
            self.assertEqual(v2_path.read_text(encoding="utf-8"), "# user custom script, NOT managed\nprint('keep')\n")
            self.assertEqual(
                reg.keys[(reg.HKEY_CURRENT_USER, cli_service.WINDOWS_RUN_KEY_PATH)][
                    cli_service.WINDOWS_AUTOSTART_VALUE_NAME
                ][1],
                old_cmd,
            )
            v2_path.unlink()

            # 4. Successful update commits new Run value and removes superseded old launcher & legacy file.
            legacy_file = app_home / cli_service.WINDOWS_AUTOSTART_LAUNCHER_FILENAME
            legacy_file.write_text(f"{cli_service._LAUNCHER_MARKER}\n# legacy\n", encoding="utf-8")
            inst_v2 = cli_service.install_windows_autostart(
                python_executable=str(pyw_exe),
                config_path=str(cfg_v2),
                env=env,
                source_dir=str(src_v2),
                winreg_mod=reg,
            )
            self.assertTrue(inst_v2["ok"])
            self.assertTrue(inst_v2["changed"])
            self.assertNotEqual(inst_v2["launcher_path"], str(old_launcher))
            self.assertTrue(Path(inst_v2["launcher_path"]).is_file())
            self.assertFalse(old_launcher.exists())
            self.assertFalse(legacy_file.exists())

            # 5. Uninstall leaves unmanaged files untouched while removing managed launcher.
            unmanaged_other = app_home / "agent_voice_input_launch_deadbeef.pyw"
            unmanaged_other.write_text("# user file\n", encoding="utf-8")
            uninst = cli_service.uninstall_windows_autostart(env=env, winreg_mod=reg)
            self.assertTrue(uninst["removed"])
            self.assertTrue(uninst["launcher_removed"])
            self.assertFalse(Path(inst_v2["launcher_path"]).exists())
            self.assertTrue(unmanaged_other.is_file())

    def test_launcher_chmod_private_failure_cleans_up_only_newly_created_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-acl-fail-") as td:
            base = Path(td)
            pyw_exe = base / "pythonw.exe"
            pyw_exe.write_bytes(b"")
            app_home = base / "home"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}

            src_v1 = base / ("src_v1_" + "a" * 90)
            cfg_v1 = base / ("cfg_v1_" + "b" * 90) / "config.toml"
            src_v2 = base / ("src_v2_" + "c" * 90)
            cfg_v2 = base / ("cfg_v2_" + "d" * 90) / "config.toml"

            reg = _FakeWinreg()
            inst_v1 = cli_service.install_windows_autostart(
                python_executable=str(pyw_exe),
                config_path=str(cfg_v1),
                env=env,
                source_dir=str(src_v1),
                winreg_mod=reg,
            )
            self.assertTrue(inst_v1["uses_launcher"])
            old_launcher = Path(inst_v1["launcher_path"])
            old_cmd = inst_v1["command"]
            old_content = old_launcher.read_text(encoding="utf-8")

            # 1. ACL hardening failure on a newly created hashed .pyw removes the orphan file
            #    and leaves old launcher + registry untouched.
            with mock.patch.object(
                _os_compat,
                "chmod_private",
                side_effect=PermissionError("acl harden denied"),
            ):
                with self.assertRaises(PermissionError):
                    cli_service.install_windows_autostart(
                        python_executable=str(pyw_exe),
                        config_path=str(cfg_v2),
                        env=env,
                        source_dir=str(src_v2),
                        winreg_mod=reg,
                    )
            self.assertEqual(list(app_home.glob("*.pyw")), [old_launcher])
            self.assertEqual(old_launcher.read_text(encoding="utf-8"), old_content)
            self.assertEqual(
                reg.keys[(reg.HKEY_CURRENT_USER, cli_service.WINDOWS_RUN_KEY_PATH)][
                    cli_service.WINDOWS_AUTOSTART_VALUE_NAME
                ][1],
                old_cmd,
            )

            # 2. ACL hardening failure when target launcher already existed preserves it.
            with mock.patch.object(
                _os_compat,
                "chmod_private",
                side_effect=PermissionError("acl harden denied on existing"),
            ):
                with self.assertRaises(PermissionError):
                    cli_service._write_managed_launcher(old_launcher, old_content)
            self.assertTrue(old_launcher.is_file())
            self.assertEqual(old_launcher.read_text(encoding="utf-8"), old_content)

    def test_oauth_open_permissions_hints_platform_aware_in_init_and_doctor(self) -> None:
        from agent_voice_input import cli_doctor, cli_setup, config as cfg_mod, openai_oauth

        cfg = cfg_mod.Config(refiner=cfg_mod.RefinerConfig(provider="chatgpt"))
        creds = cfg_mod.resolve_credentials(cfg, {})
        pipe = {
            "asr": {"configured_provider": "auto", "provider": "openai", "model": "gpt-transcribe", "ready": True},
            "refiner": {
                "configured_provider": "chatgpt",
                "provider": "chatgpt",
                "model": "gpt-6-luna",
                "api": "responses",
                "effort": "none",
                "ready": False,
                "bypassed": False,
                "status_category": "permissions_error",
                "auth_status": "connected",
                "auth_profile": "default",
                "corrupted": False,
                "permissions_ok": False,
                "has_required_scope": True,
            },
        }
        oauth_st = {
            "status": "connected",
            "connected": True,
            "active_profile": "default",
            "permissions_ok": False,
            "has_required_scope": True,
            "corrupted": False,
            "storage_error": "",
            "auth_dir": r"C:\avi\auth",
        }

        # Construct Path outside mock.patch.object(os, "name", "nt"): on Python 3.10/3.11
        # POSIX hosts, instantiating Path() while os.name == "nt" raises NotImplementedError.
        rt_dir = Path(tempfile.gettempdir())

        def _run_doctor_refiner() -> tuple[list[str], list[str]]:
            st = cli_doctor._DoctorState(
                cfg=cfg,
                env={},
                creds=creds,
                rt_dir=rt_dir,
                as_json=True,
                all_secrets=(),
                oauth_status=oauth_st,
                pipeline={
                    "asr": dict(pipe["asr"]),
                    "refiner": dict(pipe["refiner"]),
                },
            )
            cli_doctor._doctor_check_refiner(st)
            return st.lines_out, st.fixes

        # Native Windows: init & doctor must emit NTFS ACL hint, never chmod or '&&'.
        with mock.patch.object(openai_oauth.os, "name", "nt"):
            init_row_win = cli_setup._format_init_unready_refiner_row(pipe, cfg=cfg, creds=creds)
            _, doc_fixes_win = _run_doctor_refiner()
        assert init_row_win is not None
        self.assertIn("auth permissions too open", init_row_win)
        self.assertIn("NTFS permissions too open", init_row_win)
        self.assertNotIn("chmod", init_row_win)
        self.assertNotIn("&&", init_row_win)
        doc_fix_win = "\n".join(doc_fixes_win)
        self.assertIn("NTFS permissions too open", doc_fix_win)
        self.assertIn(r"C:\avi\auth", doc_fix_win)
        self.assertNotIn("chmod", doc_fix_win)
        self.assertNotIn("&&", doc_fix_win)

        # POSIX: preserve chmod 700 / chmod 600 guidance in both init & doctor.
        with mock.patch.object(openai_oauth.os, "name", "posix"):
            init_row_posix = cli_setup._format_init_unready_refiner_row(pipe, cfg=cfg, creds=creds)
            _, doc_fixes_posix = _run_doctor_refiner()
        assert init_row_posix is not None
        self.assertIn("auth permissions too open", init_row_posix)
        self.assertIn("chmod 700 / chmod 600", init_row_posix)
        doc_fix_posix = "\n".join(doc_fixes_posix)
        self.assertIn("chmod 700", doc_fix_posix)
        self.assertIn("chmod 600", doc_fix_posix)


if __name__ == "__main__":
    unittest.main()
