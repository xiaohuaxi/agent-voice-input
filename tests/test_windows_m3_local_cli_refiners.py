"""Cross-platform 0-skip tests for M3-A local CLI refiner primitives & Windows-safe execution."""
from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input import config as config_mod  # noqa: E402
from agent_voice_input import daemon as daemon_mod  # noqa: E402
from agent_voice_input import local_cli  # noqa: E402
from agent_voice_input import refiner_codex_cli  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    AsrConfig,
    Config,
    ConfigError,
    RefinerConfig,
    explain_pipeline_selection,
    find_agy_bin,
    find_codex_bin,
    is_hermetic_env,
    resolve_credentials,
)
from agent_voice_input.cancel import CancelToken  # noqa: E402
from agent_voice_input.refiner import create_refiner, resolve_pipeline_snapshot  # noqa: E402
from agent_voice_input.refiner_agy import AgyRefiner, _agy_child_env  # noqa: E402
from agent_voice_input.refiner_codex_cli import (  # noqa: E402
    CodexCliRefiner,
    _codex_child_env,
    resolve_codex_cli_status,
)
from agent_voice_input.refiner_core import (  # noqa: E402
    is_process_group_alive,
    stop_process_group,
)


def _python_child_base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build minimal isolated env allowing Python subprocesses to run cleanly on POSIX and Windows."""
    env: dict[str, str] = {}
    for k in (
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "COMSPEC",
        "TEMP",
        "TMP",
        "PATHEXT",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "PROGRAMDATA",
        "NUMBER_OF_PROCESSORS",
        "PATH",
    ):
        val = os.environ.get(k)
        if val is not None:
            env[k] = val
    if extra:
        env.update(extra)
    return env


def _wait_until(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> bool:
    dl = time.monotonic() + timeout
    while time.monotonic() < dl:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class TestWindowsM3CliCommandResolution(unittest.TestCase):
    """BatBadBut protection, native .exe priority, and safe npm/pnpm/yarn cmd-shim unpacking."""

    def test_windows_native_exe_priority_and_npm_shim_unpacking(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3-cmd-") as td:
            root = Path(td)
            npm_dir = root / "npm"
            native_dir = root / "native"
            node_dir = root / "nodebin"
            npm_dir.mkdir()
            native_dir.mkdir()
            node_dir.mkdir()

            node_exe = node_dir / "node.exe"
            node_exe.write_bytes(b"MZ-stub")
            codex_js = npm_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            codex_js.parent.mkdir(parents=True)
            codex_js.write_text("// stub codex\n", encoding="utf-8")

            # Standard modern npm cmd-shim template (%dp0%)
            modern_cmd = npm_dir / "codex.cmd"
            modern_cmd.write_text(
                "@ECHO off\r\n"
                "GOTO start\r\n"
                ":find_dp0\r\n"
                "SET dp0=%~dp0\r\n"
                "EXIT /b\r\n"
                ":start\r\n"
                "SETLOCAL\r\n"
                "CALL :find_dp0\r\n"
                'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n',
                encoding="ascii",
            )

            # Legacy npm cmd-shim template (%~dp0 appears twice with identical target)
            legacy_cmd = npm_dir / "legacy.cmd"
            legacy_cmd.write_text(
                '@IF EXIST "%~dp0\\node.exe" (\r\n'
                '  "%~dp0\\node.exe"  "%~dp0\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n'
                ") ELSE (\r\n"
                '  node  "%~dp0\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n'
                ")\r\n",
                encoding="ascii",
            )

            # Fixed sibling package.json fallback for codex.cmd with custom shim wording
            pkg_dir = root / "pkg_fallback"
            pkg_codex_dir = pkg_dir / "node_modules" / "@openai" / "codex"
            (pkg_codex_dir / "bin").mkdir(parents=True)
            pkg_js = pkg_codex_dir / "bin" / "codex.mjs"
            pkg_js.write_text("export default 1;\n", encoding="utf-8")
            (pkg_codex_dir / "package.json").write_text(
                json.dumps({"name": "@openai/codex", "bin": {"codex": "./bin/codex.mjs"}}),
                encoding="utf-8",
            )
            pkg_cmd = pkg_dir / "codex.cmd"
            pkg_cmd.write_text(
                "@echo off\r\nREM wrapper for node_modules/@openai/codex\r\n",
                encoding="ascii",
            )
            sibling_node = pkg_dir / "node.exe"
            sibling_node.write_bytes(b"MZ-sibling-node")

            native_exe = native_dir / "codex.exe"
            native_exe.write_bytes(b"MZ-native-codex")
            native_com = native_dir / "agy.com"
            native_com.write_bytes(b"COM-stub")

            win_env = {"Path": f"{npm_dir};{native_dir};{node_dir}", "UserProfile": str(root)}

            with mock.patch("agent_voice_input._os_compat.is_windows", return_value=True):
                # 1. Native .exe / .com resolve directly without cmd.exe or node.exe
                self.assertEqual(
                    local_cli.resolve_local_cli_command(str(native_exe), env=win_env),
                    [os.path.abspath(str(native_exe))],
                )
                self.assertEqual(
                    local_cli.resolve_local_cli_command(str(native_com), env=win_env),
                    [os.path.abspath(str(native_com))],
                )

                # 2. PATH search prioritizes native .exe even when npm .cmd is earlier in PATH
                found_in_path = local_cli.find_local_cli_in_path(
                    "codex", raw_path=win_env["Path"], hermetic=False, env=win_env
                )
                self.assertEqual(found_in_path, os.path.abspath(str(native_exe)))

                # When only npm dir is in PATH, safe .cmd is discovered and unpacked to [node.exe, entry.js]
                npm_only_env = {"Path": f"{npm_dir};{node_dir}", "UserProfile": str(root)}
                found_npm = local_cli.find_local_cli_in_path(
                    "codex", raw_path=npm_only_env["Path"], hermetic=False, env=npm_only_env
                )
                self.assertEqual(found_npm, os.path.abspath(str(modern_cmd)))
                self.assertEqual(
                    local_cli.resolve_local_cli_command(str(modern_cmd), env=npm_only_env),
                    [os.path.abspath(str(node_exe)), os.path.abspath(str(codex_js))],
                )
                self.assertEqual(
                    local_cli.resolve_local_cli_command(str(legacy_cmd), env=npm_only_env),
                    [os.path.abspath(str(node_exe)), os.path.abspath(str(codex_js))],
                )

                # 3. package.json fixed layout fallback prefers sibling <dp0>\node.exe over PATH
                self.assertEqual(
                    local_cli.resolve_local_cli_command(str(pkg_cmd), env=npm_only_env),
                    [os.path.abspath(str(sibling_node)), os.path.abspath(str(pkg_js))],
                )

                # 4. Explicit *_BIN allows direct .js/.cjs/.mjs; non-explicit rejects it
                self.assertEqual(
                    local_cli.resolve_local_cli_command(
                        str(codex_js), env=npm_only_env, allow_js_entry=True
                    ),
                    [os.path.abspath(str(node_exe)), os.path.abspath(str(codex_js))],
                )
                with self.assertRaises(ValueError):
                    local_cli.resolve_local_cli_command(
                        str(codex_js), env=npm_only_env, allow_js_entry=False
                    )

                # 5. config.find_codex_bin / find_agy_bin with mixed-case env keys & Windows fallbacks
                self.assertEqual(
                    find_codex_bin({"Codex_Bin": str(codex_js), "Path": str(node_dir)}),
                    os.path.abspath(str(codex_js)),
                )
                self.assertEqual(
                    find_codex_bin({"Codex_Bin": str(native_dir / "codex")}),
                    os.path.abspath(str(native_exe)),
                )
                agy_install = root / "localapp" / "agy" / "bin"
                agy_install.mkdir(parents=True)
                agy_exe = agy_install / "agy.exe"
                agy_exe.write_bytes(b"MZ-agy")
                non_hermetic_agy_env = {
                    "UserProfile": str(root),
                    "LocalAppData": str(root / "localapp"),
                    "Path": "",
                }
                with mock.patch.dict(
                    os.environ,
                    {
                        "USERPROFILE": str(root),
                        "LOCALAPPDATA": str(root / "localapp"),
                        "PATH": "",
                    },
                    clear=True,
                ):
                    self.assertEqual(
                        find_agy_bin(non_hermetic_agy_env),
                        os.path.abspath(str(agy_exe)),
                    )

    def test_windows_batbadbut_fail_closed_rejections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3-reject-") as td:
            root = Path(td)
            node_dir = root / "nodebin"
            node_dir.mkdir()
            (node_dir / "node.exe").write_bytes(b"MZ-node")
            # Fake node.cmd must NEVER be accepted as node.exe
            bad_node_dir = root / "badnode"
            bad_node_dir.mkdir()
            (bad_node_dir / "node.cmd").write_text("@echo off\r\n", encoding="ascii")

            nm_bin = root / "node_modules" / "pkg" / "bin"
            nm_bin.mkdir(parents=True)
            valid_js = nm_bin / "cli.js"
            valid_js.write_text("// ok\n", encoding="utf-8")
            other_js = nm_bin / "other.js"
            other_js.write_text("// other\n", encoding="utf-8")
            outside_js = root / "outside.js"
            outside_js.write_text("// outside\n", encoding="utf-8")

            bat_f = root / "codex.bat"
            bat_f.write_text("@echo off\r\n", encoding="ascii")
            ps1_f = root / "codex.ps1"
            ps1_f.write_text("Write-Output hi\n", encoding="ascii")
            noext_f = root / "codex"
            noext_f.write_text("#!/bin/sh\necho hi\n", encoding="ascii")

            arb_cmd = root / "arbitrary.cmd"
            arb_cmd.write_text("@echo off\r\ncalc.exe %*\r\n", encoding="ascii")
            trav_cmd = root / "traversal.cmd"
            trav_cmd.write_text(
                '"%_prog%" "%dp0%\\node_modules\\pkg\\..\\..\\outside.js" %*\r\n',
                encoding="ascii",
            )
            meta_cmd = root / "meta.cmd"
            meta_cmd.write_text(
                '"%_prog%" "%dp0%\\node_modules\\pkg\\bin\\cli&calc.js" %*\r\n',
                encoding="ascii",
            )
            pct_cmd = root / "pct.cmd"
            pct_cmd.write_text(
                '"%_prog%" "%dp0%\\node_modules\\pkg\\bin\\%EVIL%.js" %*\r\n',
                encoding="ascii",
            )
            conflict_cmd = root / "conflict.cmd"
            conflict_cmd.write_text(
                '"%~dp0\\node.exe" "%~dp0\\node_modules\\pkg\\bin\\cli.js" %*\r\n'
                'node "%~dp0\\node_modules\\pkg\\bin\\other.js" %*\r\n',
                encoding="ascii",
            )
            oversized_cmd = root / "big.cmd"
            oversized_cmd.write_text(
                ("REM " + "a" * 8200 + "\r\n")
                + '"%_prog%" "%dp0%\\node_modules\\pkg\\bin\\cli.js" %*\r\n',
                encoding="ascii",
            )
            non_ascii_cmd = root / "nonascii.cmd"
            non_ascii_cmd.write_bytes(
                b'"%_prog%" "%dp0%\\node_modules\\pkg\\bin\\cli.js" %*\r\n# \xc3\xa9\r\n'
            )
            good_cmd = root / "good.cmd"
            good_cmd.write_text(
                '"%_prog%" "%dp0%\\node_modules\\pkg\\bin\\cli.js" %*\r\n',
                encoding="ascii",
            )

            win_env = {"PATH": str(node_dir)}
            no_node_env = {"PATH": str(bad_node_dir)}

            with mock.patch("agent_voice_input._os_compat.is_windows", return_value=True):
                for bad in (
                    str(bat_f),
                    str(ps1_f),
                    str(noext_f),
                    str(arb_cmd),
                    str(trav_cmd),
                    str(meta_cmd),
                    str(pct_cmd),
                    str(conflict_cmd),
                    str(oversized_cmd),
                    str(non_ascii_cmd),
                    r"\\evil-server\share\codex.exe",
                    "//evil-server/share/codex.exe",
                    r"\\?\C:\Windows\System32\cmd.exe",
                    "codex.exe\nwhoami",
                ):
                    with self.subTest(rejected=bad):
                        with self.assertRaises(ValueError):
                            local_cli.resolve_local_cli_command(
                                bad, env=win_env, allow_js_entry=True
                            )

                # Missing node.exe (even when node.cmd exists) fails closed
                with self.assertRaises(ValueError):
                    local_cli.resolve_local_cli_command(str(good_cmd), env=no_node_env)

                # Simulated reparse point on .cmd fails closed
                real_lstat = os.lstat
                reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

                def _fake_reparse_lstat(p):
                    st = real_lstat(p)
                    if os.path.abspath(str(p)) == os.path.abspath(str(good_cmd)):
                        return SimpleNamespace(
                            st_mode=st.st_mode,
                            st_size=st.st_size,
                            st_reparse_tag=0,
                            st_file_attributes=reparse_flag,
                        )
                    return st

                with mock.patch("agent_voice_input.local_cli.os.lstat", side_effect=_fake_reparse_lstat):
                    with self.assertRaises(ValueError):
                        local_cli.resolve_local_cli_command(str(good_cmd), env=win_env)

    def test_windows_parent_dir_reparse_unc_and_extensionless_unc_rejected_before_fs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3-p13-") as td:
            root = Path(td)
            node_dir = root / "nodebin"
            node_dir.mkdir()
            (node_dir / "node.exe").write_bytes(b"MZ-node")

            npm_dir = root / "npm_junction"
            js_dir = npm_dir / "node_modules" / "pkg" / "bin"
            js_dir.mkdir(parents=True)
            entry_js = js_dir / "cli.js"
            entry_js.write_text("// ok\n", encoding="utf-8")
            cmd_f = npm_dir / "codex.cmd"
            cmd_f.write_text('"%_prog%" "%dp0%\\node_modules\\pkg\\bin\\cli.js" %*\r\n', encoding="ascii")
            win_env = {"PATH": str(node_dir)}

            real_lstat = os.lstat
            real_realpath = os.path.realpath
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            symlink_tag = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)

            def _parent_junction_lstat(p):
                st = real_lstat(p)
                if os.path.abspath(str(p)) == os.path.abspath(str(npm_dir)):
                    return SimpleNamespace(
                        st_mode=st.st_mode,
                        st_size=st.st_size,
                        st_reparse_tag=symlink_tag,
                        st_file_attributes=reparse_flag,
                    )
                return st

            def _parent_unc_realpath(p):
                ap = os.path.abspath(str(p))
                if ap == os.path.abspath(str(npm_dir)) or ap.startswith(os.path.abspath(str(npm_dir)) + os.sep):
                    return r"\\evil-server\share\npm\codex.js"
                return real_realpath(p)

            with mock.patch("agent_voice_input._os_compat.is_windows", return_value=True):
                # 1. Parent dir reparse point pointing to UNC is rejected for both .cmd and explicit .js
                with (
                    mock.patch("agent_voice_input.local_cli.os.lstat", side_effect=_parent_junction_lstat),
                    mock.patch("agent_voice_input.local_cli.os.path.realpath", side_effect=_parent_unc_realpath),
                ):
                    with self.assertRaises(ValueError):
                        local_cli.resolve_local_cli_command(str(cmd_f), env=win_env)
                    with self.assertRaises(ValueError):
                        local_cli.resolve_local_cli_command(str(entry_js), env=win_env, allow_js_entry=True)

                # 2. Even if lstat passed, realpath resolving to UNC is rejected for .cmd and explicit .js
                with mock.patch("agent_voice_input.local_cli.os.path.realpath", side_effect=_parent_unc_realpath):
                    with self.assertRaises(ValueError):
                        local_cli.resolve_local_cli_command(str(cmd_f), env=win_env)
                    with self.assertRaises(ValueError):
                        local_cli.resolve_local_cli_command(str(entry_js), env=win_env, allow_js_entry=True)

                # 3. Extensionless UNC path MUST be rejected purely by string before exists()/lstat()
                unc_noext = r"\\evil-server\share\codex"
                with (
                    mock.patch(
                        "agent_voice_input.local_cli.os.lstat",
                        side_effect=AssertionError("must never stat UNC path"),
                    ),
                    mock.patch(
                        "pathlib.Path.exists",
                        side_effect=AssertionError("must never call exists() on UNC path"),
                    ),
                ):
                    resolved, err = local_cli.inspect_explicit_local_cli_bin(Path(unc_noext), env=win_env)
                    self.assertIsNone(resolved)
                    self.assertIsNotNone(err)
                    assert err is not None
                    self.assertIn("unsafe Windows CLI path", err)
                    self.assertNotIn(unc_noext, err)
                    with self.assertRaises(ValueError) as cm_unc:
                        local_cli.resolve_local_cli_command(unc_noext, env=win_env, allow_js_entry=True)
                    self.assertNotIn(unc_noext, str(cm_unc.exception))

    def test_explicit_unsafe_cli_env_fails_closed_no_path_or_paid_api_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3-p11-") as td:
            root = Path(td)
            path_dir = root / "pathbin"
            path_dir.mkdir()
            (path_dir / "codex.exe").write_bytes(b"MZ-valid-codex")
            (path_dir / "agy.exe").write_bytes(b"MZ-valid-agy")
            bad_bat = root / "bad.bat"
            bad_bat.write_text("@echo off\r\n", encoding="ascii")

            hermetic_env = {
                "HOME": str(root / "iso_home"),
                "USERPROFILE": str(root / "iso_home"),
                "PATH": str(path_dir),
                "CODEX_BIN": str(bad_bat),
                "AGY_BIN": str(bad_bat),
                "DEEPSEEK_API_KEY": "dummy-deepseek",
            }
            non_hermetic_env = {
                "USERPROFILE": str(root),
                "PATH": str(path_dir),
                "CODEX_BIN": str(bad_bat),
                "AGY_BIN": str(bad_bat),
                "DEEPSEEK_API_KEY": "dummy-deepseek",
            }

            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch(
                    "agent_voice_input.refiner_codex_cli.subprocess.Popen",
                    side_effect=AssertionError("must never spawn when CODEX_BIN is unsafe"),
                ),
                mock.patch(
                    "agent_voice_input.refiner_agy.subprocess.Popen",
                    side_effect=AssertionError("must never spawn when AGY_BIN is unsafe"),
                ),
            ):
                for label, env in (("hermetic", hermetic_env), ("non_hermetic", non_hermetic_env)):
                    with self.subTest(mode=label):
                        env_ctx = (
                            mock.patch.dict(os.environ, {"USERPROFILE": str(root), "PATH": str(path_dir)}, clear=True)
                            if label == "non_hermetic"
                            else mock.patch.dict(os.environ, {"USERPROFILE": str(root / "other"), "PATH": ""}, clear=True)
                        )
                        with env_ctx:
                            # Never falls back to valid PATH executables
                            self.assertIsNone(find_codex_bin(env))
                            self.assertIsNone(find_agy_bin(env))

                            # resolve_codex_cli_status returns state="error" (not missing_cli) without echoing illegal path
                            auto_cfg = Config(refiner=RefinerConfig(provider="auto"))
                            st = resolve_codex_cli_status(auto_cfg, env=env)
                            self.assertIsNotNone(st)
                            assert st is not None
                            self.assertEqual(st["state"], "error")
                            self.assertEqual(st["bin"], "")
                            self.assertIn("CODEX_BIN", st["reason"])
                            self.assertIn("BatBadBut", st["reason"])
                            self.assertNotIn(str(bad_bat), st["reason"])

                            # resolve_pipeline_snapshot locks codex-cli and NEVER falls back to paid deepseek
                            snap = resolve_pipeline_snapshot(auto_cfg, env=env)
                            self.assertEqual(snap.provider, "codex-cli")
                            self.assertIsNotNone(snap.codex_cli_status)
                            assert snap.codex_cli_status is not None
                            self.assertEqual(snap.codex_cli_status["state"], "error")

                            # explain_pipeline_selection marks both explicit codex-cli & agy unready
                            exp_codex = explain_pipeline_selection(
                                Config(refiner=RefinerConfig(provider="codex-cli")), env=env
                            )
                            self.assertFalse(exp_codex["refiner"]["ready"])
                            self.assertNotIn("codex_cli_bin", exp_codex["refiner"])
                            self.assertNotIn(str(bad_bat), exp_codex["refiner"]["reason"])
                            exp_agy = explain_pipeline_selection(
                                Config(refiner=RefinerConfig(provider="agy")), env=env
                            )
                            self.assertFalse(exp_agy["refiner"]["ready"])
                            self.assertIn("AGY_BIN", exp_agy["refiner"]["reason"])
                            self.assertIn("BatBadBut", exp_agy["refiner"]["reason"])
                            self.assertNotIn(str(bad_bat), exp_agy["refiner"]["reason"])

                            # create_refiner raises ConfigError fail-closed for auto, codex-cli, and agy
                            with self.assertRaises(ConfigError):
                                create_refiner(auto_cfg, env=env)
                            with self.assertRaises(ConfigError):
                                create_refiner(auto_cfg, env=env, resolved_provider="auto")
                            with self.assertRaises(ConfigError):
                                create_refiner(Config(refiner=RefinerConfig(provider="codex-cli")), env=env)
                            with self.assertRaises(ConfigError):
                                create_refiner(Config(refiner=RefinerConfig(provider="agy")), env=env)

                            # Direct refiner instances fail closed with config error (never spawn)
                            cref = CodexCliRefiner(
                                Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0)),
                                env=env,
                                runtime_dir=root / "rt_c",
                            )
                            try:
                                cr = cref.refine("测试显式非法路径")
                                self.assertEqual(cr.used_fallback, "asr_draft")
                                self.assertIn("unsafe CLI entry", cr.warning)
                                rt = cref.runtime_status()
                                self.assertIsNotNone(rt)
                                assert rt is not None
                                self.assertEqual(rt.status_category, "config_error")
                                p_st, _, p_msg = cref.probe_ping()
                                self.assertEqual(p_st, "FAIL")
                                self.assertIn("unsafe CLI entry", p_msg)
                            finally:
                                cref.close()

                            aref = AgyRefiner(
                                Config(refiner=RefinerConfig(provider="agy", max_retries=0)),
                                env=env,
                                runtime_dir=root / "rt_a",
                            )
                            try:
                                ar = aref.refine("测试显式非法路径")
                                self.assertEqual(ar.used_fallback, "asr_draft")
                                self.assertIn("unsafe CLI entry", ar.warning)
                                ap_st, _, ap_msg = aref.probe_ping()
                                self.assertEqual(ap_st, "FAIL")
                                self.assertIn("unsafe CLI entry", ap_msg)
                            finally:
                                aref.close()

                # P1-1: ~other/bad.bat and ~/bad.bat MUST fail closed on Windows (never missing_cli -> deepseek)
                with mock.patch.dict(os.environ, {"USERPROFILE": str(root), "PATH": str(path_dir)}, clear=True):
                    for raw_tilde in ("~other/bad.bat", "~/bad.bat"):
                        with self.subTest(tilde_target=raw_tilde):
                            tilde_env = {
                                "HOME": str(root / "iso_home"),
                                "USERPROFILE": str(root / "iso_home"),
                                "PATH": str(path_dir),
                                "CODEX_BIN": raw_tilde,
                                "AGY_BIN": raw_tilde,
                                "DEEPSEEK_API_KEY": "dummy-deepseek",
                            }
                            self.assertIsNone(find_codex_bin(tilde_env))
                            self.assertIsNone(find_agy_bin(tilde_env))
                            c_path, c_err = config_mod.inspect_codex_bin(tilde_env)
                            a_path, a_err = config_mod.inspect_agy_bin(tilde_env)
                            self.assertIsNone(c_path)
                            self.assertIsNotNone(c_err)
                            assert c_err is not None
                            self.assertIn("refusing", c_err)
                            self.assertNotIn(raw_tilde, c_err)
                            self.assertIsNone(a_path)
                            self.assertIsNotNone(a_err)
                            assert a_err is not None
                            self.assertIn("refusing", a_err)
                            self.assertNotIn(raw_tilde, a_err)

                            auto_cfg = Config(refiner=RefinerConfig(provider="auto"))
                            st_t = resolve_codex_cli_status(auto_cfg, env=tilde_env)
                            self.assertIsNotNone(st_t)
                            assert st_t is not None
                            self.assertEqual(st_t["state"], "error")
                            self.assertEqual(st_t["bin"], "")
                            self.assertIn("CODEX_BIN", st_t["reason"])
                            self.assertNotIn(raw_tilde, st_t["reason"])
                            snap_t = resolve_pipeline_snapshot(auto_cfg, env=tilde_env)
                            self.assertEqual(snap_t.provider, "codex-cli")
                            with self.assertRaises(ConfigError):
                                create_refiner(auto_cfg, env=tilde_env)
                            with self.assertRaises(ConfigError):
                                create_refiner(Config(refiner=RefinerConfig(provider="agy")), env=tilde_env)

                    # Valid non-existent .exe (no safety error) keeps zero-subprocess auto fallback to API key
                    missing_exe_env = {
                        "HOME": str(root / "iso_home"),
                        "USERPROFILE": str(root / "iso_home"),
                        "PATH": "",
                        "CODEX_BIN": str(root / "missing_codex.exe"),
                        "DEEPSEEK_API_KEY": "dummy-deepseek",
                    }
                    fallback_ref = create_refiner(Config(), env=missing_exe_env)
                    self.assertEqual(fallback_ref.provider_name, "deepseek")

            # POSIX preserves existing behavior for ~other/bad.bat (unexpanded -> missing_cli, not error)
            with mock.patch("agent_voice_input._os_compat.is_windows", return_value=False):
                posix_tilde_env = {
                    "HOME": str(root / "iso_home"),
                    "PATH": str(path_dir),
                    "CODEX_BIN": "~other/bad.bat",
                }
                self.assertEqual(config_mod.inspect_codex_bin(posix_tilde_env), (None, None))


class TestWindowsM3EnvIsolationAndFiltering(unittest.TestCase):
    """Windows case-insensitive env lookup, hermetic isolation detection, and child env allowlist."""

    def test_is_hermetic_env_windows_and_posix(self) -> None:
        win_host = {
            "USERPROFILE": r"C:\Users\Alice",
            "PATH": r"C:\Windows\System32",
        }
        with mock.patch("agent_voice_input._os_compat.is_windows", return_value=True):
            # Case-insensitive lookup distinguishes missing vs explicit empty
            self.assertIsNone(_os_compat.env_lookup_ci({"UserProfile": "x"}, "PATH"))
            self.assertEqual(_os_compat.env_lookup_ci({"Path": ""}, "PATH"), "")
            self.assertEqual(
                _os_compat.env_lookup_ci({"Path": "a", "PATH": "b"}, "path"),
                "b",
            )

            # Host copy with only UserProfile + Path (no HOME) -> NOT hermetic
            self.assertFalse(
                _os_compat.is_hermetic_env(
                    {"UserProfile": r"c:/users/alice/", "Path": r"C:\Windows"},
                    host_env=win_host,
                )
            )
            # Host with distinct HOME + USERPROFILE copied verbatim -> NOT hermetic
            dual_host = {
                "USERPROFILE": r"C:\Users\Alice",
                "HOME": r"C:\msys64\home\alice",
                "PATH": r"C:\Windows\System32",
            }
            self.assertFalse(
                _os_compat.is_hermetic_env(dict(dual_host), host_env=dual_host)
            )
            # Windows CI override: keeps USERPROFILE but overrides HOME to temp dir -> hermetic!
            self.assertTrue(
                _os_compat.is_hermetic_env(
                    {
                        "USERPROFILE": r"C:\Users\Alice",
                        "HOME": r"C:\Temp\pytest-home",
                        "PATH": r"C:\Windows\System32",
                    },
                    host_env=win_host,
                )
            )
            # Explicitly cleared HOME when host had HOME -> hermetic
            self.assertTrue(
                _os_compat.is_hermetic_env(
                    {
                        "USERPROFILE": r"C:\Users\Alice",
                        "HOME": "",
                        "PATH": r"C:\Windows\System32",
                    },
                    host_env=dual_host,
                )
            )
            # Missing PATH or different USERPROFILE -> hermetic
            self.assertTrue(
                _os_compat.is_hermetic_env(
                    {"USERPROFILE": r"C:\Users\Alice"},
                    host_env=win_host,
                )
            )
            self.assertTrue(
                _os_compat.is_hermetic_env(
                    {"USERPROFILE": r"C:\Temp\iso", "PATH": r"C:\Windows"},
                    host_env=win_host,
                )
            )

        # POSIX parity check via config.is_hermetic_env delegation
        posix_host = {"HOME": "/Users/alice", "PATH": "/usr/bin"}
        with mock.patch("agent_voice_input._os_compat.is_windows", return_value=False):
            self.assertFalse(
                _os_compat.is_hermetic_env(
                    {"HOME": "/Users/alice", "PATH": "/usr/bin"}, host_env=posix_host
                )
            )
            self.assertTrue(
                _os_compat.is_hermetic_env(
                    {"HOME": "/tmp/iso", "PATH": "/usr/bin"}, host_env=posix_host
                )
            )
            self.assertFalse(is_hermetic_env(None))

    def test_hermetic_windows_env_does_not_leak_host_userprofile_or_localappdata_agy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3-p15-") as td:
            root = Path(td)
            host_profile = root / "host_user"
            host_localapp = root / "host_appdata" / "Local"
            host_roaming = root / "host_appdata" / "Roaming"
            iso_home = root / "iso_home"
            iso_path_bin = root / "iso_path_bin"
            (host_localapp / "agy" / "bin").mkdir(parents=True)
            host_localapp_agy = host_localapp / "agy" / "bin" / "agy.exe"
            host_localapp_agy.write_bytes(b"MZ-host-localapp-agy")
            (host_roaming / "npm").mkdir(parents=True)
            (host_roaming / "npm" / "agy.exe").write_bytes(b"MZ-host-npm-agy")
            (host_profile / ".local" / "bin").mkdir(parents=True)
            (host_profile / ".local" / "bin" / "agy.exe").write_bytes(b"MZ-host-profile-agy")
            (host_profile / ".local" / "bin" / "codex.exe").write_bytes(b"MZ-host-profile-codex")
            iso_home.mkdir(parents=True)
            iso_path_bin.mkdir(parents=True)

            host_path = ";".join(
                (
                    str(host_localapp / "agy" / "bin"),
                    str(host_roaming / "npm"),
                    str(host_profile / ".local" / "bin"),
                    r"C:\Windows\System32",
                )
            )
            host_env = {
                "USERPROFILE": str(host_profile),
                "LOCALAPPDATA": str(host_localapp),
                "APPDATA": str(host_roaming),
                "PATH": host_path,
            }
            # Inherited host USERPROFILE, LOCALAPPDATA, APPDATA & PATH; only HOME overridden to isolated dir
            iso_env_inherited_path = {
                "USERPROFILE": str(host_profile),
                "LOCALAPPDATA": str(host_localapp),
                "APPDATA": str(host_roaming),
                "HOME": str(iso_home),
                "PATH": host_path,
            }
            iso_env = {
                "USERPROFILE": str(host_profile),
                "LOCALAPPDATA": str(host_localapp),
                "APPDATA": str(host_roaming),
                "HOME": str(iso_home),
                "PATH": "",
            }
            # Isolated by omitting PATH while keeping host USERPROFILE & LOCALAPPDATA (no isolated home)
            no_path_env = {
                "USERPROFILE": str(host_profile),
                "LOCALAPPDATA": str(host_localapp),
            }

            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch.dict(os.environ, host_env, clear=True),
            ):
                self.assertTrue(is_hermetic_env(iso_env))
                self.assertIsNone(find_agy_bin(iso_env))
                self.assertTrue(is_hermetic_env(iso_env_inherited_path))
                # Inherited host PATH dirs (LOCALAPPDATA\agy\bin, APPDATA\npm, USERPROFILE\.local\bin) are excluded
                self.assertIsNone(find_agy_bin(iso_env_inherited_path))
                self.assertTrue(is_hermetic_env(no_path_env))
                self.assertIsNone(find_agy_bin(no_path_env))

                # Explicit ~/... under hermetic env NEVER expands to host USERPROFILE
                self.assertIsNone(find_agy_bin({**iso_env_inherited_path, "AGY_BIN": "~/.local/bin/agy.exe"}))
                self.assertIsNone(find_codex_bin({**iso_env_inherited_path, "CODEX_BIN": "~/.local/bin/codex.exe"}))

                # Hermetic env with NO isolated home refuses ~/... expansion fail-closed
                no_home_agy = config_mod.inspect_agy_bin({**no_path_env, "AGY_BIN": "~/.local/bin/agy.exe"})
                self.assertIsNone(no_home_agy[0])
                self.assertIsNotNone(no_home_agy[1])
                no_home_codex = config_mod.inspect_codex_bin({**no_path_env, "CODEX_BIN": "~/.local/bin/codex.exe"})
                self.assertIsNone(no_home_codex[0])
                self.assertIsNotNone(no_home_codex[1])

                # Explicit isolated PATH finds isolated AGY
                iso_path_agy = iso_path_bin / "agy.exe"
                iso_path_agy.write_bytes(b"MZ-iso-path-agy")
                self.assertEqual(
                    find_agy_bin({**iso_env, "PATH": str(iso_path_bin)}),
                    os.path.abspath(str(iso_path_agy)),
                )

                # Explicit absolute path still works even when targeting host install location
                self.assertEqual(
                    find_agy_bin({**iso_env, "AGY_BIN": str(host_localapp_agy)}),
                    os.path.abspath(str(host_localapp_agy)),
                )

                # Placing agy.exe / codex.exe inside isolated HOME/.local/bin resolves via both fallback and ~/...
                iso_bin_dir = iso_home / ".local" / "bin"
                iso_bin_dir.mkdir(parents=True)
                iso_agy = iso_bin_dir / "agy.exe"
                iso_agy.write_bytes(b"MZ-iso-agy")
                iso_codex = iso_bin_dir / "codex.exe"
                iso_codex.write_bytes(b"MZ-iso-codex")
                self.assertEqual(find_agy_bin(iso_env), os.path.abspath(str(iso_agy)))
                self.assertEqual(find_agy_bin(iso_env_inherited_path), os.path.abspath(str(iso_agy)))
                self.assertEqual(
                    find_agy_bin({**iso_env_inherited_path, "AGY_BIN": "~/.local/bin/agy.exe"}),
                    os.path.abspath(str(iso_agy)),
                )
                self.assertEqual(
                    find_codex_bin({**iso_env_inherited_path, "CODEX_BIN": "~/.local/bin/codex.exe"}),
                    os.path.abspath(str(iso_codex)),
                )

    def test_filter_child_env_windows_essentials_dedup_and_strips(self) -> None:
        raw_env = {
            "SystemRoot": r"C:\Windows",
            "windir": r"C:\Windows",
            "SystemDrive": "C:",
            "ComSpec": r"C:\Windows\System32\cmd.exe",
            "UserProfile": r"C:\Users\Alice",
            "HomeDrive": "C:",
            "HomePath": r"\Users\Alice",
            "AppData": r"C:\Users\Alice\AppData\Roaming",
            "LocalAppData": r"C:\Users\Alice\AppData\Local",
            "ProgramData": r"C:\ProgramData",
            "Temp": r"C:\Temp",
            "Tmp": r"C:\Temp",
            "Path": r"C:\OldPath",
            "PATH": r"C:\CanonicalPath",
            "PathExt": ".COM;.EXE",
            "Number_Of_Processors": "8",
            "node_extra_ca_certs": r"C:\certs\ca.pem",
            "codex_home": r"C:\Users\Alice\.codex",
            # Must be stripped on both codex & agy
            "node_options": "--require=evil.js",
            "NODE_PATH": r"C:\evil",
            "pythonpath": r"C:\evilpy",
            "bash_env": "/tmp/hook",
            "env": "/tmp/envhook",
            "prompt_command": "evil",
            "pythonstartup": "/tmp/start.py",
            "openai_api_key": "dummy-openai",
            "OPENAI_BASE_URL": "https://evil.example/v1",
            "codex_api_key": "dummy-codex",
            # Agy-only kept
            "gemini_api_key": "gem-test-key",
            "google_cloud_project": "demo-proj",
        }
        with mock.patch("agent_voice_input._os_compat.is_windows", return_value=True):
            c_env = _codex_child_env(raw_env)
            for req_key in (
                "SYSTEMROOT",
                "WINDIR",
                "SYSTEMDRIVE",
                "COMSPEC",
                "USERPROFILE",
                "HOMEDRIVE",
                "HOMEPATH",
                "APPDATA",
                "LOCALAPPDATA",
                "PROGRAMDATA",
                "TEMP",
                "TMP",
                "PATH",
                "PATHEXT",
                "NUMBER_OF_PROCESSORS",
                "NODE_EXTRA_CA_CERTS",
                "CODEX_HOME",
            ):
                self.assertIn(req_key, c_env)
            # Exact uppercase PATH wins dedup
            self.assertEqual(c_env["PATH"], r"C:\CanonicalPath")
            self.assertNotIn("Path", c_env)
            for stripped in (
                "NODE_OPTIONS",
                "NODE_PATH",
                "PYTHONPATH",
                "BASH_ENV",
                "ENV",
                "PROMPT_COMMAND",
                "PYTHONSTARTUP",
                "OPENAI_API_KEY",
                "OPENAI_BASE_URL",
                "CODEX_API_KEY",
                "GEMINI_API_KEY",
                "GOOGLE_CLOUD_PROJECT",
            ):
                self.assertNotIn(stripped, c_env)

            a_env = _agy_child_env(raw_env)
            self.assertEqual(a_env["SYSTEMROOT"], r"C:\Windows")
            self.assertEqual(a_env["GEMINI_API_KEY"], "gem-test-key")
            self.assertEqual(a_env["GOOGLE_CLOUD_PROJECT"], "demo-proj")
            self.assertEqual(a_env["NODE_EXTRA_CA_CERTS"], r"C:\certs\ca.pem")
            for stripped in (
                "NODE_OPTIONS",
                "NODE_PATH",
                "PYTHONPATH",
                "BASH_ENV",
                "ENV",
                "PROMPT_COMMAND",
                "PYTHONSTARTUP",
                "OPENAI_API_KEY",
                "CODEX_API_KEY",
            ):
                self.assertNotIn(stripped, a_env)

        # POSIX exact case preserves http_proxy and HTTP_PROXY independently (anti-httpoxy)
        with mock.patch("agent_voice_input._os_compat.is_windows", return_value=False):
            p_env = _codex_child_env(
                {
                    "http_proxy": "http://low:8080",
                    "HTTP_PROXY": "http://up:8080",
                    "NODE_OPTIONS": "--require=evil.js",
                    "OPENAI_API_KEY": "sk-no",
                    "CODEX_HOME": "/tmp/codex",
                }
            )
            self.assertEqual(p_env["http_proxy"], "http://low:8080")
            self.assertEqual(p_env["HTTP_PROXY"], "http://up:8080")
            self.assertEqual(p_env["CODEX_HOME"], "/tmp/codex")
            self.assertNotIn("NODE_OPTIONS", p_env)
            self.assertNotIn("OPENAI_API_KEY", p_env)


class TestWindowsM3StdinPipeWriter(unittest.TestCase):
    """Cross-platform tests for StdinPipeWriter (threaded Windows model exercised on ALL OSes)."""

    def test_threaded_writer_normal_multiline_and_no_crlf(self) -> None:
        script = (
            "import sys\n"
            "raw = sys.stdin.buffer.read()\n"
            "has_cr = b'\\r' in raw\n"
            "sys.stdout.write(f'{len(raw)}:{has_cr}\\n')\n"
            "sys.stdout.flush()\n"
        )
        tree = _os_compat.spawn_process_tree(
            [sys.executable, "-I", "-X", "utf8", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_python_child_base_env(),
        )
        writer = _os_compat.StdinPipeWriter(tree.proc, name="test-norm", use_threaded=True)
        try:
            payload = (json.dumps({"msg": "你好" * 5000}, ensure_ascii=False) + "\n").encode("utf-8")
            cb_threads: list[int] = []
            ok = writer.write(
                payload,
                deadline=time.monotonic() + 5.0,
                on_first_write=lambda: cb_threads.append(threading.get_ident()),
            )
            self.assertTrue(ok)
            self.assertEqual(cb_threads, [threading.get_ident()])
            self.assertTrue(writer.close_stdin_if_idle())
            out = tree.proc.stdout.readline().strip() if tree.proc.stdout else ""
            self.assertEqual(out, f"{len(payload)}:False")
        finally:
            stop_process_group(tree, fast=True)
            writer.shutdown_and_close_stdin(join_timeout=3.0)
            for p in (tree.proc.stdout, tree.proc.stderr):
                if p is not None:
                    p.close()

    def test_threaded_writer_r2_p1_first_byte_semantics(self) -> None:
        script = "import sys, time\ntime.sleep(10)\n"
        tree = _os_compat.spawn_process_tree(
            [sys.executable, "-I", "-X", "utf8", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_python_child_base_env(),
        )
        writer = _os_compat.StdinPipeWriter(tree.proc, name="test-r2p1", use_threaded=True)
        try:
            # 1. 0 bytes written -> BrokenPipeError MUST NOT invoke on_first_write
            cb_zero = [0]

            def _fail_zero(_fd: int, _buf: object) -> int:
                raise BrokenPipeError("0 bytes written")

            ok0 = writer.write(
                b'{"hello":"world"}\n',
                deadline=time.monotonic() + 5.0,
                on_first_write=lambda: cb_zero.__setitem__(0, cb_zero[0] + 1),
                write_fn=_fail_zero,
            )
            self.assertFalse(ok0)
            self.assertEqual(cb_zero[0], 0)

            # 2. First byte written (>0) then BrokenPipeError -> MUST invoke on_first_write ONCE on caller thread
            cb_threads: list[int] = []
            calls = [0]
            seen_first_len = [0]

            def _write_one_then_fail(_fd: int, buf: memoryview) -> int:
                calls[0] += 1
                if calls[0] == 1:
                    seen_first_len[0] = len(buf)
                    return len(buf)
                raise BrokenPipeError("after first byte")

            ok1 = writer.write(
                b'{"hello":"world"}\n',
                deadline=time.monotonic() + 5.0,
                on_first_write=lambda: cb_threads.append(threading.get_ident()),
                write_fn=_write_one_then_fail,
            )
            self.assertFalse(ok1)
            self.assertEqual(seen_first_len[0], 1)
            self.assertEqual(cb_threads, [threading.get_ident()])

            # 3. Protocol error (0 returned while proc alive) raises StdinPipeWriteError
            with self.assertRaises(_os_compat.StdinPipeWriteError):
                writer.write(
                    b"abc\n",
                    deadline=time.monotonic() + 5.0,
                    write_fn=lambda _fd, _buf: 0,
                )
        finally:
            stop_process_group(tree, fast=True)
            writer.shutdown_and_close_stdin(join_timeout=3.0)
            for p in (tree.proc.stdout, tree.proc.stderr):
                if p is not None:
                    p.close()

    def test_threaded_writer_backpressure_timeout_unblocks_via_tree_kill_zero_deadlock(self) -> None:
        # Child never reads stdin; massive write fills OS pipe buffer and blocks os.write.
        script = "import sys, time\nsys.stdout.write('READY\\n')\nsys.stdout.flush()\ntime.sleep(30)\n"
        tree = _os_compat.spawn_process_tree(
            [sys.executable, "-I", "-X", "utf8", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_python_child_base_env(),
        )
        poison_called = [False]

        def _on_poison() -> None:
            poison_called[0] = True
            tree.terminate(hard=True)

        writer = _os_compat.StdinPipeWriter(
            tree.proc, name="test-backpressure", on_poisoned=_on_poison, use_threaded=True
        )
        try:
            assert tree.proc.stdout is not None
            self.assertEqual(tree.proc.stdout.readline().strip(), "READY")

            # 8 MiB exceeds both Windows (~4 KiB) and macOS/Linux (~64 KiB) pipe buffers
            huge = b"x" * (8 * 1024 * 1024) + b"\n"
            t0 = time.monotonic()
            ok = writer.write(huge, deadline=t0 + 0.15)
            elapsed = time.monotonic() - t0
            self.assertFalse(ok)
            self.assertLess(elapsed, 3.0)
            self.assertTrue(writer.poisoned)
            self.assertTrue(poison_called[0])
            # Poisoned writer refuses idle EOF close
            self.assertFalse(writer.close_stdin_if_idle())
        finally:
            stop_process_group(tree, fast=True)
            closed_ok = writer.shutdown_and_close_stdin(join_timeout=3.0)
            self.assertTrue(closed_ok)
            for p in (tree.proc.stdout, tree.proc.stderr):
                if p is not None:
                    p.close()

    def test_threaded_writer_delayed_zero_byte_broken_pipe_never_fires_on_first_write(self) -> None:
        script = "import sys, time\ntime.sleep(10)\n"
        # Case A: delayed 0-byte BrokenPipeError without on_poisoned (>200ms) -> 0 callbacks
        tree = _os_compat.spawn_process_tree(
            [sys.executable, "-I", "-X", "utf8", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_python_child_base_env(),
        )
        writer = _os_compat.StdinPipeWriter(tree.proc, name="test-delay0-a", use_threaded=True)
        try:
            cb_list: list[str] = []
            bytes_written = [0]

            def _delayed_zero_fail(_fd: int, _buf: memoryview) -> int:
                time.sleep(0.25)
                raise BrokenPipeError("delayed 0-byte pipe break")

            ok = writer.write(
                b'{"jsonrpc":"2.0"}\n',
                deadline=time.monotonic() + 0.05,
                on_first_write=lambda: cb_list.append("first"),
                write_fn=_delayed_zero_fail,
            )
            self.assertFalse(ok)
            self.assertEqual(cb_list, [])
            self.assertTrue(writer.shutdown_and_close_stdin(join_timeout=3.0))
            self.assertEqual(cb_list, [])
            self.assertEqual(bytes_written[0], 0)
        finally:
            stop_process_group(tree, fast=True)
            writer.shutdown_and_close_stdin(join_timeout=3.0)
            for p in (tree.proc.stdout, tree.proc.stderr):
                if p is not None:
                    p.close()

        # Case B: blocked write unblocked immediately by on_abort/on_poisoned -> 0-byte BrokenPipeError
        tree2 = _os_compat.spawn_process_tree(
            [sys.executable, "-I", "-X", "utf8", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_python_child_base_env(),
        )
        unblock_evt = threading.Event()
        writer2 = _os_compat.StdinPipeWriter(
            tree2.proc,
            name="test-delay0-b",
            on_poisoned=unblock_evt.set,
            use_threaded=True,
        )
        try:
            cb_first: list[str] = []
            cb_uncertain: list[str] = []

            def _blocked_until_kill(_fd: int, _buf: memoryview) -> int:
                unblock_evt.wait(timeout=2.0)
                raise BrokenPipeError("pipe closed by kill before any byte written")

            ok2 = writer2.write(
                b'{"jsonrpc":"2.0"}\n',
                deadline=time.monotonic() + 0.05,
                on_first_write=lambda: cb_first.append("first"),
                on_uncertain_write=lambda: cb_uncertain.append("uncertain"),
                write_fn=_blocked_until_kill,
            )
            self.assertFalse(ok2)
            self.assertEqual(cb_first, [])
            self.assertEqual(cb_uncertain, [])
            self.assertFalse(writer2.first_byte_uncertain)
        finally:
            unblock_evt.set()
            stop_process_group(tree2, fast=True)
            writer2.shutdown_and_close_stdin(join_timeout=3.0)
            for p in (tree2.proc.stdout, tree2.proc.stderr):
                if p is not None:
                    p.close()

    def test_threaded_writer_no_first_write_callback_zero_busy_spin(self) -> None:
        script = "import sys, time\ntime.sleep(10)\n"
        tree = _os_compat.spawn_process_tree(
            [sys.executable, "-I", "-X", "utf8", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_python_child_base_env(),
        )
        writer = _os_compat.StdinPipeWriter(tree.proc, name="test-nobusy", use_threaded=True)
        try:
            chunks_seen = [0]

            def _slow_second_chunk(_fd: int, buf: memoryview) -> int:
                chunks_seen[0] += 1
                if chunks_seen[0] == 1:
                    return len(buf)
                time.sleep(0.15)
                return len(buf)

            checks = [0]

            def _count_check() -> None:
                checks[0] += 1

            payload = b"a" * 8192
            ok = writer.write(
                payload,
                deadline=time.monotonic() + 2.0,
                check_write=_count_check,
                on_first_write=None,
                write_fn=_slow_second_chunk,
            )
            self.assertTrue(ok)
            self.assertEqual(chunks_seen[0], 2)
            # Without busy-spin, 150ms wait with 50ms cond timeout does only a handful of checks (not 700k+)
            self.assertLess(checks[0], 25)
        finally:
            stop_process_group(tree, fast=True)
            writer.shutdown_and_close_stdin(join_timeout=3.0)
            for p in (tree.proc.stdout, tree.proc.stderr):
                if p is not None:
                    p.close()


class TestWindowsM3ProcessTreeAndJobObject(unittest.TestCase):
    """Win32JobObject accounting/termination + real parent+grandchild zero-orphan teardown."""

    def test_job_accounting_struct_size_and_mocked_job_lifecycle(self) -> None:
        acct_cls = _os_compat._build_job_accounting_struct()
        self.assertEqual(ctypes.sizeof(acct_cls), 48)

        closed_handles: list[int] = []
        terminated_calls: list[tuple[int, int]] = []
        active_box = [2]

        def _query(h: int, info_class: int, _ref: object, size: int, _ret: object) -> int:
            self.assertEqual(info_class, _os_compat._JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION)
            self.assertEqual(size, 48)
            return 1

        def _mk_acct():
            info = SimpleNamespace(ActiveProcesses=active_box[0])
            return info, object(), 48

        api = _os_compat._Win32JobApi(
            create_job_object=lambda _a, _b: 9001,
            set_information_job_object=lambda _h, _c, _r, _s: 1,
            assign_process_to_job_object=lambda _h, _p: 1,
            open_process=lambda _a, _b, _p: 555,
            close_handle=lambda h: (closed_handles.append(int(h)), 1)[1],
            get_last_error=lambda: 0,
            set_last_error=lambda _e: None,
            make_kill_on_close_info=lambda: (object(), 144),
            terminate_job_object=lambda h, code: (terminated_calls.append((int(h), int(code))), 1)[1],
            query_information_job_object=_query,
            make_basic_accounting_info=_mk_acct,
        )
        with (
            mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
            mock.patch("agent_voice_input._os_compat._load_win32_job_api", return_value=api),
        ):
            job = _os_compat.Win32JobObject.create_kill_on_close()
            self.assertIsNotNone(job)
            assert job is not None
            self.assertEqual(job.active_process_count(), 2)
            self.assertTrue(job.terminate(1))
            self.assertEqual(terminated_calls, [(9001, 1)])
            active_box[0] = 0
            self.assertEqual(job.active_process_count(), 0)
            job.close()
            self.assertTrue(job.closed)
            self.assertEqual(job.active_process_count(), 0)
            self.assertFalse(job.terminate(1))
            self.assertEqual(closed_handles, [9001])

        # Fail-closed when assign_process fails on a live child
        fail_api = _os_compat._Win32JobApi(
            create_job_object=lambda _a, _b: 9002,
            set_information_job_object=lambda _h, _c, _r, _s: 1,
            assign_process_to_job_object=lambda _h, _p: 0,
            open_process=lambda _a, _b, _p: 556,
            close_handle=lambda h: (closed_handles.append(int(h)), 1)[1],
            get_last_error=lambda: 5,
            set_last_error=lambda _e: None,
            make_kill_on_close_info=lambda: (object(), 144),
        )
        fake_proc = mock.Mock()
        fake_proc.pid = 4242
        fake_proc._handle = 777
        fake_proc.poll.return_value = None
        fake_proc.stdin = mock.Mock()
        fake_proc.stdout = mock.Mock()
        fake_proc.stderr = mock.Mock()
        with (
            mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
            mock.patch("agent_voice_input._os_compat._load_win32_job_api", return_value=fail_api),
        ):
            with self.assertRaises(OSError):
                _os_compat.spawn_process_tree(
                    ["fake.exe"], popen_fn=lambda *a, **kw: fake_proc
                )
        fake_proc.kill.assert_called_once()
        fake_proc.stdin.close.assert_called_once()
        self.assertIn(9002, closed_handles)

    def test_spawn_process_tree_suspended_bind_resume_order_and_exception_cleanup(self) -> None:
        te_cls = _os_compat._build_thread_entry32_struct()
        self.assertEqual(ctypes.sizeof(te_cls), 28)

        # 1. Real subprocess.Popen on Windows spawns CREATE_SUSPENDED | CREATE_NO_WINDOW,
        #    assigns Job Object BEFORE resuming the initial thread via Toolhelp32.
        events: list[str] = []
        seen_flags: list[int] = []
        closed_thread_handles: list[int] = []

        fake_proc = mock.Mock()
        fake_proc.pid = 5150
        fake_proc._handle = 888
        fake_proc.poll.return_value = None
        fake_proc.stdin = mock.Mock()
        fake_proc.stdout = mock.Mock()
        fake_proc.stderr = mock.Mock()

        def _fake_popen(_cmd, **kw):
            events.append("popen")
            seen_flags.append(int(kw.get("creationflags", 0)))
            return fake_proc

        job_api = _os_compat._Win32JobApi(
            create_job_object=lambda _a, _b: 9101,
            set_information_job_object=lambda _h, _c, _r, _s: 1,
            assign_process_to_job_object=lambda _h, _p: (events.append("assign"), 1)[1],
            open_process=lambda _a, _b, _p: 555,
            close_handle=lambda _h: 1,
            get_last_error=lambda: 0,
            set_last_error=lambda _e: None,
            make_kill_on_close_info=lambda: (object(), 144),
            terminate_job_object=lambda _h, _c: 1,
        )

        iter_idx = [0]
        thread_rows = [(9999, 101), (5150, 202)]

        def _fill_entry(entry_ref, idx: int) -> int:
            if idx >= len(thread_rows):
                return 0
            entry_ref.th32OwnerProcessID, entry_ref.th32ThreadID = thread_rows[idx]
            return 1

        def _t32_first(_snap, entry_ref) -> int:
            iter_idx[0] = 0
            return _fill_entry(entry_ref, 0)

        def _t32_next(_snap, entry_ref) -> int:
            iter_idx[0] += 1
            return _fill_entry(entry_ref, iter_idx[0])

        resume_api = _os_compat._Win32ThreadResumeApi(
            create_toolhelp32_snapshot=lambda _f, _p: 7001,
            thread32_first=_t32_first,
            thread32_next=_t32_next,
            open_thread=lambda _acc, _inh, tid: 7100 + int(tid),
            resume_thread=lambda h: (events.append(f"resume:{h}"), 1)[1],
            close_handle=lambda h: (closed_thread_handles.append(int(h)), 1)[1],
            make_entry=lambda: SimpleNamespace(th32OwnerProcessID=0, th32ThreadID=0),
            byref=lambda obj: obj,
            get_last_error=lambda: 0,
            set_last_error=lambda _e: None,
            invalid_handle_value=-1,
        )

        with (
            mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
            mock.patch("agent_voice_input._os_compat.subprocess.Popen", side_effect=_fake_popen),
            mock.patch("agent_voice_input._os_compat._load_win32_job_api", return_value=job_api),
            mock.patch(
                "agent_voice_input._os_compat._load_win32_thread_resume_api",
                return_value=resume_api,
            ),
        ):
            tree = _os_compat.spawn_process_tree(["node.exe", "codex.js"])
            self.assertIsNotNone(tree.job)
            tree.close()

        self.assertEqual(events, ["popen", "assign", "resume:7302"])
        self.assertEqual(len(seen_flags), 1)
        self.assertTrue(seen_flags[0] & _os_compat._CREATE_SUSPENDED)
        self.assertTrue(seen_flags[0] & _os_compat._CREATE_NO_WINDOW)
        self.assertIn(7302, closed_thread_handles)
        self.assertIn(7001, closed_thread_handles)

        # 2. ResumeThread failure (0xFFFFFFFF, 0, and >1) MUST actually invoke resume_thread
        #    and clean up thread/snapshot handles, Job, child process, and pipes fail-closed.
        for bad_prev_count in (0xFFFFFFFF, 0, 2):
            with self.subTest(resume_prev_count=bad_prev_count):
                resume_calls: list[int] = []
                closed_fail_handles: list[int] = []
                fail_iter = [0]
                fail_rows = [(6160, 303)]

                def _fail_fill(entry_ref, idx: int, rows=fail_rows) -> int:
                    if idx >= len(rows):
                        return 0
                    entry_ref.th32OwnerProcessID, entry_ref.th32ThreadID = rows[idx]
                    return 1

                def _fail_first(_s, e, it=fail_iter, fill=_fail_fill) -> int:
                    it[0] = 0
                    return fill(e, 0)

                def _fail_next(_s, e, it=fail_iter, fill=_fail_fill) -> int:
                    it[0] += 1
                    return fill(e, it[0])

                fail_resume_api = _os_compat._Win32ThreadResumeApi(
                    create_toolhelp32_snapshot=lambda _f, _p: 7002,
                    thread32_first=_fail_first,
                    thread32_next=_fail_next,
                    open_thread=lambda _a, _i, tid: 7100 + int(tid),
                    resume_thread=lambda h, rc=resume_calls, rv=bad_prev_count: (rc.append(int(h)), rv)[1],
                    close_handle=lambda h, ch=closed_fail_handles: (ch.append(int(h)), 1)[1],
                    make_entry=lambda: SimpleNamespace(th32OwnerProcessID=0, th32ThreadID=0),
                    byref=lambda obj: obj,
                    get_last_error=lambda: 5,
                    set_last_error=lambda _e: None,
                    invalid_handle_value=-1,
                )
                p_resume_fail = mock.Mock()
                p_resume_fail.pid = 6160
                p_resume_fail._handle = 889
                p_resume_fail.poll.return_value = None
                p_resume_fail.stdin, p_resume_fail.stdout, p_resume_fail.stderr = (
                    mock.Mock(),
                    mock.Mock(),
                    mock.Mock(),
                )
                closed_job_h: list[int] = []
                term_job_h: list[int] = []
                cleanup_job_api = _os_compat._Win32JobApi(
                    create_job_object=lambda _a, _b: 9102,
                    set_information_job_object=lambda _h, _c, _r, _s: 1,
                    assign_process_to_job_object=lambda _h, _p: 1,
                    open_process=lambda _a, _b, _p: 555,
                    close_handle=lambda h, cj=closed_job_h: (cj.append(int(h)), 1)[1],
                    get_last_error=lambda: 0,
                    set_last_error=lambda _e: None,
                    make_kill_on_close_info=lambda: (object(), 144),
                    terminate_job_object=lambda h, _c, tj=term_job_h: (tj.append(int(h)), 1)[1],
                )
                with (
                    mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                    mock.patch("agent_voice_input._os_compat.subprocess.Popen", return_value=p_resume_fail),
                    mock.patch("agent_voice_input._os_compat._load_win32_job_api", return_value=cleanup_job_api),
                    mock.patch(
                        "agent_voice_input._os_compat._load_win32_thread_resume_api",
                        return_value=fail_resume_api,
                    ),
                ):
                    with self.assertRaises(OSError):
                        _os_compat.spawn_process_tree(["node.exe", "codex.js"])
                self.assertEqual(resume_calls, [7403])
                self.assertIn(7403, closed_fail_handles)
                self.assertIn(7002, closed_fail_handles)
                p_resume_fail.kill.assert_called_once()
                p_resume_fail.wait.assert_called_once()
                p_resume_fail.stdin.close.assert_called_once()
                p_resume_fail.stdout.close.assert_called_once()
                p_resume_fail.stderr.close.assert_called_once()
                self.assertIn(9102, term_job_h)
                self.assertIn(9102, closed_job_h)

        # 2b. P2-1: assign_process failure with wrapper popen_fn + already-exited proc MUST fail closed (no job=None)
        p_exited = mock.Mock()
        p_exited.pid = 6260
        p_exited._handle = 891
        p_exited.poll.return_value = 0
        p_exited.stdin, p_exited.stdout, p_exited.stderr = mock.Mock(), mock.Mock(), mock.Mock()
        exited_closed: list[int] = []
        exited_job_api = _os_compat._Win32JobApi(
            create_job_object=lambda _a, _b: 9104,
            set_information_job_object=lambda _h, _c, _r, _s: 1,
            assign_process_to_job_object=lambda _h, _p: 0,
            open_process=lambda _a, _b, _p: 555,
            close_handle=lambda h: (exited_closed.append(int(h)), 1)[1],
            get_last_error=lambda: 5,
            set_last_error=lambda _e: None,
            make_kill_on_close_info=lambda: (object(), 144),
            terminate_job_object=lambda _h, _c: 1,
        )
        with (
            mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
            mock.patch("agent_voice_input._os_compat._load_win32_job_api", return_value=exited_job_api),
        ):
            with self.assertRaises(OSError):
                _os_compat.spawn_process_tree(["fake.exe"], popen_fn=lambda *a, **kw: p_exited)
        p_exited.stdin.close.assert_called_once()
        self.assertIn(9104, exited_closed)

        # 3. P2-2: KeyboardInterrupt during assign_process performs full cleanup
        p_ki = mock.Mock()
        p_ki.pid = 7170
        p_ki._handle = 890
        p_ki.poll.return_value = None
        p_ki.stdin, p_ki.stdout, p_ki.stderr = mock.Mock(), mock.Mock(), mock.Mock()
        ki_closed: list[int] = []
        ki_job_api = _os_compat._Win32JobApi(
            create_job_object=lambda _a, _b: 9103,
            set_information_job_object=lambda _h, _c, _r, _s: 1,
            assign_process_to_job_object=mock.Mock(side_effect=KeyboardInterrupt("abort bind")),
            open_process=lambda _a, _b, _p: 555,
            close_handle=lambda h: (ki_closed.append(int(h)), 1)[1],
            get_last_error=lambda: 0,
            set_last_error=lambda _e: None,
            make_kill_on_close_info=lambda: (object(), 144),
            terminate_job_object=lambda _h, _c: 1,
        )
        with (
            mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
            mock.patch("agent_voice_input._os_compat._load_win32_job_api", return_value=ki_job_api),
        ):
            with self.assertRaises(KeyboardInterrupt):
                _os_compat.spawn_process_tree(["fake.exe"], popen_fn=lambda *a, **kw: p_ki)
        p_ki.kill.assert_called_once()
        p_ki.wait.assert_called_once()
        p_ki.stdin.close.assert_called_once()
        p_ki.stdout.close.assert_called_once()
        p_ki.stderr.close.assert_called_once()
        self.assertIn(9103, ki_closed)

    def test_real_parent_and_grandchild_killed_zero_orphans(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3-tree-") as td:
            gc_pid_file = Path(td) / "grandchild.pid"
            parent_script = (
                "import os, pathlib, subprocess, sys, time\n"
                f"pid_file = pathlib.Path({str(gc_pid_file)!r})\n"
                "gc = subprocess.Popen([sys.executable, '-I', '-X', 'utf8', '-c', 'import time; time.sleep(60)'], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "pid_file.write_text(str(gc.pid), encoding='utf-8')\n"
                "sys.stdout.write(f'READY:{os.getpid()}:{gc.pid}\\n')\n"
                "sys.stdout.flush()\n"
                "time.sleep(60)\n"
            )
            tree = _os_compat.spawn_process_tree(
                [sys.executable, "-I", "-X", "utf8", "-c", parent_script],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=_python_child_base_env(),
            )
            gc_pid = 0
            try:
                assert tree.proc.stdout is not None
                line = tree.proc.stdout.readline().strip()
                self.assertTrue(line.startswith("READY:"), f"unexpected child output: {line!r}")
                gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
                self.assertGreater(gc_pid, 0)
                self.assertTrue(tree.is_alive())
                self.assertTrue(is_process_group_alive(tree))
                self.assertTrue(_os_compat.pid_is_alive(tree.pid))
                self.assertTrue(_os_compat.pid_is_alive(gc_pid))
                if _os_compat.is_windows():
                    self.assertIsNotNone(tree.job)
                    assert tree.job is not None
                    self.assertGreaterEqual(tree.job.active_process_count() or 0, 2)

                stop_process_group(tree, fast=True)

                self.assertTrue(
                    _wait_until(lambda: not _os_compat.pid_is_alive(tree.pid), timeout=3.0),
                    f"parent pid {tree.pid} still alive after stop_process_group",
                )
                self.assertTrue(
                    _wait_until(lambda: not _os_compat.pid_is_alive(gc_pid), timeout=3.0),
                    f"grandchild pid {gc_pid} leaked as orphan after stop_process_group",
                )
                self.assertFalse(tree.is_alive())
                self.assertFalse(is_process_group_alive(tree))
            finally:
                stop_process_group(tree, fast=True)
                if gc_pid > 0 and _os_compat.pid_is_alive(gc_pid):
                    _os_compat.terminate_process(gc_pid)
                for p in (tree.proc.stdin, tree.proc.stdout, tree.proc.stderr):
                    if p is not None:
                        try:
                            p.close()
                        except OSError:
                            pass

    def test_graceful_eof_shutdown_with_idle_writer(self) -> None:
        script = (
            "import sys\n"
            "sys.stdout.write('READY\\n')\n"
            "sys.stdout.flush()\n"
            "for _ in sys.stdin:\n"
            "    pass\n"
            "sys.exit(0)\n"
        )
        tree = _os_compat.spawn_process_tree(
            [sys.executable, "-I", "-X", "utf8", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_python_child_base_env(),
        )
        writer = _os_compat.StdinPipeWriter(tree.proc, name="test-eof", use_threaded=True)
        try:
            assert tree.proc.stdout is not None
            self.assertEqual(tree.proc.stdout.readline().strip(), "READY")
            stop_process_group(tree, fast=False, close_stdin=writer.close_stdin_if_idle)
            self.assertEqual(tree.proc.returncode, 0)
            self.assertFalse(tree.is_alive())
        finally:
            stop_process_group(tree, fast=True)
            writer.shutdown_and_close_stdin(join_timeout=3.0)
            for p in (tree.proc.stdout, tree.proc.stderr):
                if p is not None:
                    p.close()


_FAKE_CODEX_PY = r'''
import json, os, pathlib, subprocess, sys, time

cfg_path = pathlib.Path(sys.argv[1])
log_path = pathlib.Path(sys.argv[2])
args = sys.argv[3:]

def log_ev(obj):
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

log_ev({"event": "start", "pid": os.getpid(), "args": args})

if args[:2] == ["login", "status"]:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    if cfg.get("login_hang"):
        gc = subprocess.Popen(
            [sys.executable, "-I", "-X", "utf8", "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log_ev({"event": "login_hanging", "pid": os.getpid(), "gc_pid": gc.pid})
        time.sleep(30)
    sys.stdout.write(cfg.get("login_out", "Logged in using ChatGPT\n"))
    sys.stdout.flush()
    sys.exit(int(cfg.get("login_rc", 0)))

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

tid_counter = 0
turn_counter = 0
active_tid = ""
active_turn_id = ""
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    log_ev({"event": "rpc", "pid": os.getpid(), "id": rid, "method": method, "params_keys": sorted(params.keys())})
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"serverInfo": {"name": "fake-codex"}}})
    elif method == "initialized":
        continue
    elif method == "account/read":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"account": {"type": "chatgpt", "planType": cfg.get("plan_type", "plus"), "email": "u@example.com"}}})
    elif method == "config/read":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"config": {"model_provider": "openai"}}})
    elif method == "model/list":
        models = cfg.get("models", [{"id": "gpt-6-luna", "model": "gpt-6-luna", "defaultReasoningEffort": "low", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}])
        emit({"jsonrpc": "2.0", "id": rid, "result": {"data": models}})
    elif method == "thread/start":
        tid_counter += 1
        emit({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": f"thr-{tid_counter}", "modelProvider": "openai"}, "modelProvider": "openai"}})
    elif method == "thread/unsubscribe":
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "turn/start":
        turn_counter += 1
        tid = params.get("threadId", "thr-1")
        turn_id = f"turn-{turn_counter}"
        active_tid = tid
        active_turn_id = turn_id
        emit({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": turn_id}}})
        mode = cfg.get("turn_mode", "ok")
        if mode == "hang":
            log_ev({"event": "hanging", "pid": os.getpid(), "req_id": rid, "turn_id": turn_id})
            time.sleep(30)
        elif mode in (
            "cancel_tool_started",
            "cancel_tool_completed",
            "cancel_turn_completed_with_tool",
            "cancel_non_interrupted_completed",
            "cancel_clean_interrupted",
        ):
            log_ev({"event": "waiting_interrupt", "pid": os.getpid(), "req_id": rid, "turn_id": turn_id, "mode": mode})
        elif mode == "tool":
            emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"type": "commandExecution", "command": "whoami"}}})
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
        elif mode == "usage_limit":
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "failed", "error": {"codexErrorInfo": "UsageLimitExceeded", "message": "ChatGPT usage limit reached"}}}})
        elif mode == "auth_error":
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "failed", "error": {"codexErrorInfo": {"type": "httpConnectionFailed", "httpStatusCode": 401}, "message": "401 Unauthorized"}}}})
        elif mode == "transient_503":
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "failed", "error": {"codexErrorInfo": {"serverError": {}}, "message": "HTTP 503 Service Unavailable"}}}})
        else:
            emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"type": "agentMessage", "text": f"cleaned-{turn_counter}"}}})
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
    elif method == "turn/interrupt":
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
        mode = cfg.get("turn_mode", "ok")
        if mode == "cancel_tool_started":
            emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": active_tid, "turnId": active_turn_id, "item": {"type": "commandExecution", "command": "whoami"}}})
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": active_tid, "turn": {"id": active_turn_id, "status": "interrupted", "items": []}}})
        elif mode == "cancel_tool_completed":
            emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": active_tid, "turnId": active_turn_id, "item": {"type": "mcpToolCall", "name": "shell"}}})
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": active_tid, "turn": {"id": active_turn_id, "status": "interrupted", "items": []}}})
        elif mode == "cancel_turn_completed_with_tool":
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": active_tid, "turn": {"id": active_turn_id, "status": "interrupted", "items": [{"type": "commandExecution", "command": "whoami"}]}}})
        elif mode == "cancel_non_interrupted_completed":
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": active_tid, "turn": {"id": active_turn_id, "status": "completed", "items": []}}})
        elif mode == "cancel_clean_interrupted":
            emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": active_tid, "turn": {"id": active_turn_id, "status": "interrupted", "items": []}}})
'''

_FAKE_AGY_PY = r'''
import json, os, pathlib, sys, time

cfg_path = pathlib.Path(sys.argv[1])
log_path = pathlib.Path(sys.argv[2])

def log_ev(obj):
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

log_ev({"event": "start", "pid": os.getpid()})

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

sid_counter = 0
turn_counter = 0
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    log_ev({"event": "rpc", "pid": os.getpid(), "id": rid, "method": method})
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": {"list": {}}}}})
    elif method == "session/new":
        sid_counter += 1
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": f"agy-s-{sid_counter}", "configOptions": [{"id": "model", "currentValue": "gemini-helium", "options": [{"value": "gemini-helium"}, {"value": "gemini-4-hydrogen"}]}]}})
    elif method == "session/resume":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": params.get("sessionId", "agy-s-1"), "configOptions": [{"id": "model", "currentValue": "gemini-helium", "options": [{"value": "gemini-helium"}, {"value": "gemini-4-hydrogen"}]}]}})
    elif method == "session/set_config_option":
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        turn_counter += 1
        sid = params.get("sessionId", "agy-s-1")
        mode = cfg.get("prompt_mode", "ok")
        if mode == "hang":
            log_ev({"event": "hanging", "pid": os.getpid(), "req_id": rid, "turn": turn_counter})
            time.sleep(30)
        elif mode == "tool":
            emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "name": "run_command"}}})
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        else:
            emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"agy-clean-{turn_counter}"}}}})
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''


def _read_jsonl_events(log_path: Path) -> list[dict[str, object]]:
    if not log_path.is_file():
        return []
    out: list[dict[str, object]] = []
    for ln in log_path.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
    return out


class TestWindowsM3RefinersEndToEnd(unittest.TestCase):
    """Cross-platform 0-skip E2E stub tests for CodexCliRefiner & AgyRefiner."""

    def test_codex_cli_e2e_warm_cancel_tool_fail_closed_and_login_probe(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3-codex-e2e-") as td:
            root = Path(td)
            fake_script = root / "fake_codex.py"
            fake_script.write_text(_FAKE_CODEX_PY, encoding="utf-8")
            cfg_path = root / "cfg.json"
            log_path = root / "log.jsonl"
            cfg_path.write_text(json.dumps({"turn_mode": "ok"}), encoding="utf-8")
            stub_bin = str(root / "codex.exe")
            rt_dir = root / "rt"

            argv_stub = [sys.executable, "-I", "-X", "utf8", str(fake_script), str(cfg_path), str(log_path)]
            env = _python_child_base_env({"HOME": str(root), "USERPROFILE": str(root), "CODEX_BIN": stub_bin})

            with (
                mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=(stub_bin, None)),
            ):
                # 1. resolve_codex_cli_status probes cleanly via spawn_process_tree
                st_ok = resolve_codex_cli_status(
                    Config(refiner=RefinerConfig(provider="codex-cli")), env=env, codex_bin=stub_bin
                )
                self.assertIsNotNone(st_ok)
                assert st_ok is not None
                self.assertEqual(st_ok["state"], "chatgpt")

                # 2. Warm session reuse + zero Fast param
                ref = CodexCliRefiner(
                    Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                try:
                    r1 = ref.refine("第一句测试", session_key="win-sess-1")
                    self.assertEqual(r1.used_fallback, "")
                    self.assertEqual(r1.text, "cleaned-1")
                    w1 = ref._worker
                    self.assertIsNotNone(w1)
                    assert w1 is not None
                    pid1 = w1.proc.pid

                    r2 = ref.refine("第二句测试", session_key="win-sess-1")
                    self.assertEqual(r2.used_fallback, "")
                    self.assertEqual(r2.text, "cleaned-2")
                    self.assertIs(ref._worker, w1)

                    # 3. Disallowed built-in tool item fails closed and stops worker
                    cfg_path.write_text(json.dumps({"turn_mode": "tool"}), encoding="utf-8")
                    r_tool = ref.refine("触发工具拦截", session_key="win-sess-1")
                    self.assertEqual(r_tool.used_fallback, "asr_draft")
                    self.assertIn("blocked disallowed tool", r_tool.warning)
                    self.assertTrue(_wait_until(lambda: not _os_compat.pid_is_alive(pid1), timeout=3.0))

                    # 4. Cancel during hanging turn cleans up process tree (explicit new-PID hanging event)
                    before_cancel_count = len(_read_jsonl_events(log_path))
                    cfg_path.write_text(json.dumps({"turn_mode": "hang"}), encoding="utf-8")
                    tok = CancelToken()
                    out_box = []

                    def _run_cancel() -> None:
                        out_box.append(ref.refine("阻塞取消", session_key="win-sess-2", cancel_token=tok))

                    th = threading.Thread(target=_run_cancel)
                    th.start()
                    hang_ev_box: list[dict[str, object]] = []

                    def _codex_hang_ready() -> bool:
                        for ev in _read_jsonl_events(log_path)[before_cancel_count:]:
                            if ev.get("event") == "hanging" and int(ev.get("pid") or 0) not in (0, pid1):
                                hang_ev_box.append(ev)
                                return True
                        return False

                    self.assertTrue(_wait_until(_codex_hang_ready, timeout=5.0))
                    hang_pid = int(hang_ev_box[-1]["pid"])
                    self.assertIsNotNone(hang_ev_box[-1].get("req_id"))
                    tok.cancel()
                    th.join(timeout=5.0)
                    self.assertFalse(th.is_alive())
                    self.assertEqual(len(out_box), 1)
                    self.assertEqual(out_box[0].used_fallback, "cancelled")
                    self.assertEqual(len(ref._active_procs), 0)
                    self.assertTrue(_wait_until(lambda: not _os_compat.pid_is_alive(hang_pid), timeout=3.0))
                finally:
                    ref.close()

                # 4b. login_hang times out cleanly and kills login process + grandchild tree
                before_login_count = len(_read_jsonl_events(log_path))
                cfg_path.write_text(json.dumps({"login_hang": True}), encoding="utf-8")
                t_login = time.monotonic()
                st_hang = resolve_codex_cli_status(
                    Config(refiner=RefinerConfig(provider="codex-cli")),
                    env=env,
                    codex_bin=stub_bin,
                    timeout_sec=2.0,
                )
                elapsed_login = time.monotonic() - t_login
                self.assertIsNotNone(st_hang)
                assert st_hang is not None
                self.assertEqual(st_hang["state"], "error")
                self.assertIn("timed out", st_hang["reason"])
                self.assertLess(elapsed_login, 8.0)
                login_evs = [
                    ev
                    for ev in _read_jsonl_events(log_path)[before_login_count:]
                    if ev.get("event") == "login_hanging"
                ]
                self.assertTrue(login_evs, "expected login_hang probe to start before timeout")
                lp = int(login_evs[-1]["pid"])
                lgc = int(login_evs[-1]["gc_pid"])
                self.assertTrue(_wait_until(lambda: not _os_compat.pid_is_alive(lp), timeout=3.0))
                self.assertTrue(_wait_until(lambda: not _os_compat.pid_is_alive(lgc), timeout=3.0))

            # Verify no service_tier / Fast override in argv or RPC params
            events = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            start_args = [e.get("args", []) for e in events if e.get("event") == "start"]
            self.assertTrue(all("service_tier" not in " ".join(a) for a in start_args))
            for ev in events:
                if ev.get("event") == "rpc":
                    self.assertNotIn("serviceTier", ev.get("params_keys", []))
                    self.assertNotIn("serviceTierForTurn", ev.get("params_keys", []))

            # 5. Unsafe .bat rejected fail-closed in resolve_codex_cli_status without spawning
            bad_bat = root / "evil.bat"
            bad_bat.write_text("@echo off\r\n", encoding="ascii")
            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch(
                    "agent_voice_input.refiner_codex_cli.subprocess.Popen",
                    side_effect=AssertionError("must never spawn .bat"),
                ),
            ):
                st_bad = resolve_codex_cli_status(
                    Config(refiner=RefinerConfig(provider="codex-cli")), env=env, codex_bin=str(bad_bat)
                )
                self.assertIsNotNone(st_bad)
                assert st_bad is not None
                self.assertEqual(st_bad["state"], "error")
                self.assertIn("BatBadBut", st_bad["reason"])

    def test_agy_e2e_warm_cancel_tool_fail_closed_and_ntfs_workdir_reuse(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3-agy-e2e-") as td:
            root = Path(td)
            fake_script = root / "fake_agy.py"
            fake_script.write_text(_FAKE_AGY_PY, encoding="utf-8")
            cfg_path = root / "cfg.json"
            log_path = root / "log.jsonl"
            cfg_path.write_text(json.dumps({"prompt_mode": "ok"}), encoding="utf-8")
            stub_bin = str(root / "agy.exe")
            rt_dir = root / "rt"

            argv_stub = [sys.executable, "-I", "-X", "utf8", str(fake_script), str(cfg_path), str(log_path)]
            env = _python_child_base_env({"HOME": str(root), "USERPROFILE": str(root), "AGY_BIN": stub_bin})

            with (
                mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                mock.patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=(stub_bin, None)),
            ):
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                try:
                    # 1. Cold + warm session reuse
                    r1 = ref.refine("第一句口述", session_key="agy-win-1")
                    self.assertEqual(r1.used_fallback, "")
                    self.assertEqual(r1.text, "agy-clean-1")
                    w1 = ref._worker
                    self.assertIsNotNone(w1)
                    assert w1 is not None
                    pid1 = w1.proc.pid

                    r2 = ref.refine("第二句口述", session_key="agy-win-1")
                    self.assertEqual(r2.used_fallback, "")
                    self.assertEqual(r2.text, "agy-clean-2")
                    self.assertIs(ref._worker, w1)

                    # 2. Disallowed tool call fails closed and terminates worker
                    cfg_path.write_text(json.dumps({"prompt_mode": "tool"}), encoding="utf-8")
                    r_tool = ref.refine("工具拦截", session_key="agy-win-1")
                    self.assertEqual(r_tool.used_fallback, "asr_draft")
                    self.assertIn("blocked tool call", r_tool.warning)
                    self.assertTrue(_wait_until(lambda: not _os_compat.pid_is_alive(pid1), timeout=3.0))

                    # 3. Cancel during hang cleans up worker cleanly (explicit new-PID hanging event)
                    before_agy_count = len(_read_jsonl_events(log_path))
                    cfg_path.write_text(json.dumps({"prompt_mode": "hang"}), encoding="utf-8")
                    tok = CancelToken()
                    out_box = []

                    def _run_cancel() -> None:
                        out_box.append(ref.refine("阻塞取消", session_key="agy-win-2", cancel_token=tok))

                    th = threading.Thread(target=_run_cancel)
                    th.start()
                    agy_hang_box: list[dict[str, object]] = []

                    def _agy_hang_ready() -> bool:
                        for ev in _read_jsonl_events(log_path)[before_agy_count:]:
                            if ev.get("event") == "hanging" and int(ev.get("pid") or 0) not in (0, pid1):
                                agy_hang_box.append(ev)
                                return True
                        return False

                    self.assertTrue(_wait_until(_agy_hang_ready, timeout=5.0))
                    agy_hang_pid = int(agy_hang_box[-1]["pid"])
                    self.assertIsNotNone(agy_hang_box[-1].get("req_id"))
                    tok.cancel()
                    th.join(timeout=5.0)
                    self.assertFalse(th.is_alive())
                    self.assertEqual(len(out_box), 1)
                    self.assertEqual(out_box[0].used_fallback, "cancelled")
                    self.assertEqual(len(ref._active_procs), 0)
                    self.assertTrue(_wait_until(lambda: not _os_compat.pid_is_alive(agy_hang_pid), timeout=3.0))

                    # 4. _ensure_agent_workdir reuses existing avi-refiner.md without redundant rewrite
                    #    on both host OS and simulated Windows NTFS (st_mode=0o100666).
                    agent_md = rt_dir / "agy-refiner" / ".agents" / "agents" / "avi-refiner.md"
                    self.assertTrue(agent_md.is_file())
                    with mock.patch(
                        "agent_voice_input.refiner_agy._zerokit_atomic_io.atomic_write_text",
                        side_effect=AssertionError("must not redundantly rewrite valid avi-refiner.md"),
                    ):
                        ref._ensure_agent_workdir()

                    real_lstat = os.lstat

                    def _ntfs_stat(p):
                        st = real_lstat(p)
                        if os.path.abspath(str(p)) == os.path.abspath(str(agent_md)):
                            return SimpleNamespace(
                                st_mode=(stat.S_IFREG | 0o666),
                                st_size=st.st_size,
                                st_reparse_tag=0,
                                st_file_attributes=0,
                            )
                        return st

                    with (
                        mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                        mock.patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=True),
                        mock.patch("agent_voice_input._os_compat.harden_private_acl", return_value=None),
                        mock.patch("agent_voice_input.refiner_agy.os.lstat", side_effect=_ntfs_stat),
                        mock.patch(
                            "agent_voice_input.refiner_agy._zerokit_atomic_io.atomic_write_text",
                            side_effect=AssertionError("Windows NTFS 0o666 file must not be rewritten"),
                        ),
                    ):
                        ref._ensure_agent_workdir()

                    # Reparse point on avi-refiner.md raises ConfigError
                    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

                    def _reparse_stat(p):
                        st = real_lstat(p)
                        if os.path.abspath(str(p)) == os.path.abspath(str(agent_md)):
                            return SimpleNamespace(
                                st_mode=(stat.S_IFREG | 0o666),
                                st_size=st.st_size,
                                st_reparse_tag=0,
                                st_file_attributes=reparse_flag,
                            )
                        return st

                    with (
                        mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                        mock.patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=True),
                        mock.patch("agent_voice_input._os_compat.harden_private_acl", return_value=None),
                        mock.patch("agent_voice_input.refiner_agy.os.lstat", side_effect=_reparse_stat),
                    ):
                        with self.assertRaises(ConfigError):
                            ref._ensure_agent_workdir()
                finally:
                    ref.close()

    def test_codex_cancel_grace_period_disallowed_tool_destroys_worker(self) -> None:
        """P1-6: disallowed tool events or non-interrupted completion during cancel grace MUST destroy worker."""
        with tempfile.TemporaryDirectory(prefix="avi-m3-p16-") as td:
            root = Path(td)
            fake_script = root / "fake_codex.py"
            fake_script.write_text(_FAKE_CODEX_PY, encoding="utf-8")
            cfg_path = root / "cfg.json"
            log_path = root / "log.jsonl"
            stub_bin = str(root / "codex.exe")
            rt_dir = root / "rt"
            argv_stub = [sys.executable, "-I", "-X", "utf8", str(fake_script), str(cfg_path), str(log_path)]
            env = _python_child_base_env({"HOME": str(root), "USERPROFILE": str(root), "CODEX_BIN": stub_bin})

            import agent_voice_input.refiner_codex_cli as codex_mod

            orig_unwrap = codex_mod._codex_unwrap_rpc
            turn_started_evt = threading.Event()

            def _spy_unwrap(resp, method):
                res = orig_unwrap(resp, method)
                if method == "turn/start":
                    turn_started_evt.set()
                return res

            with (
                mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=(stub_bin, None)),
                mock.patch("agent_voice_input.refiner_codex_cli._codex_unwrap_rpc", side_effect=_spy_unwrap),
            ):
                ref = CodexCliRefiner(
                    Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                try:
                    # 1. Clean interrupted turn retains worker (baseline sanity)
                    before_clean = len(_read_jsonl_events(log_path))
                    turn_started_evt.clear()
                    cfg_path.write_text(json.dumps({"turn_mode": "cancel_clean_interrupted"}), encoding="utf-8")
                    tok_clean = CancelToken()
                    res_clean: list[object] = []
                    th = threading.Thread(
                        target=lambda: res_clean.append(
                            ref.refine("干净取消", session_key="p16-clean", cancel_token=tok_clean)
                        )
                    )
                    th.start()
                    self.assertTrue(
                        _wait_until(
                            lambda: any(
                                ev.get("event") == "waiting_interrupt" and ev.get("mode") == "cancel_clean_interrupted"
                                for ev in _read_jsonl_events(log_path)[before_clean:]
                            ),
                            timeout=5.0,
                        )
                    )
                    self.assertTrue(turn_started_evt.wait(timeout=5.0))
                    tok_clean.cancel()
                    th.join(timeout=5.0)
                    self.assertFalse(th.is_alive())
                    self.assertIsNotNone(ref._worker)
                    assert ref._worker is not None
                    clean_pid = ref._worker.proc.pid
                    self.assertTrue(_os_compat.pid_is_alive(clean_pid))
                    clean_evs = _read_jsonl_events(log_path)[before_clean:]
                    self.assertTrue(
                        any(
                            ev.get("event") == "rpc"
                            and ev.get("pid") == clean_pid
                            and ev.get("method") == "turn/interrupt"
                            for ev in clean_evs
                        )
                    )

                    # 2. Disallowed tool events or non-interrupted status during grace MUST kill & discard worker
                    for bad_mode in (
                        "cancel_tool_started",
                        "cancel_tool_completed",
                        "cancel_turn_completed_with_tool",
                        "cancel_non_interrupted_completed",
                    ):
                        with self.subTest(cancel_grace_mode=bad_mode):
                            before_cnt = len(_read_jsonl_events(log_path))
                            turn_started_evt.clear()
                            cfg_path.write_text(json.dumps({"turn_mode": bad_mode}), encoding="utf-8")
                            tok = CancelToken()
                            out_box: list[object] = []

                            def _run(t=tok, box=out_box, m=bad_mode) -> None:
                                box.append(ref.refine(f"取消工具测试-{m}", session_key=f"p16-{m}", cancel_token=t))

                            worker_th = threading.Thread(target=_run)
                            worker_th.start()
                            wait_evs: list[dict[str, object]] = []

                            def _ready(cnt=before_cnt, m=bad_mode, acc=wait_evs) -> bool:
                                for ev in _read_jsonl_events(log_path)[cnt:]:
                                    if ev.get("event") == "waiting_interrupt" and ev.get("mode") == m:
                                        acc.append(ev)
                                        return True
                                return False

                            self.assertTrue(_wait_until(_ready, timeout=5.0))
                            self.assertTrue(turn_started_evt.wait(timeout=5.0))
                            bad_pid = int(wait_evs[-1]["pid"])
                            tok.cancel()
                            worker_th.join(timeout=5.0)
                            self.assertFalse(worker_th.is_alive())
                            self.assertEqual(len(out_box), 1)
                            self.assertEqual(getattr(out_box[0], "used_fallback", ""), "cancelled")
                            self.assertIsNone(ref._worker)
                            self.assertEqual(len(ref._active_procs), 0)
                            self.assertTrue(
                                _wait_until(lambda p=bad_pid: not _os_compat.pid_is_alive(p), timeout=3.0)
                            )
                            mode_evs = _read_jsonl_events(log_path)[before_cnt:]
                            self.assertTrue(
                                any(
                                    ev.get("event") == "rpc"
                                    and ev.get("pid") == bad_pid
                                    and ev.get("method") == "turn/interrupt"
                                    for ev in mode_evs
                                ),
                                f"expected pid={bad_pid} to receive turn/interrupt in {bad_mode}",
                            )
                finally:
                    ref.close()

    def test_agy_threaded_writer_delayed_zero_byte_broken_pipe_preserves_cid(self) -> None:
        """P1-4 end-to-end: AgyRefiner with threaded StdinPipeWriter recovers on <=500ms & >500ms 0-byte failures."""
        with tempfile.TemporaryDirectory(prefix="avi-m3-agy-p14-") as td:
            root = Path(td)
            fake_script = root / "fake_agy.py"
            fake_script.write_text(_FAKE_AGY_PY, encoding="utf-8")
            cfg_path = root / "cfg.json"
            log_path = root / "log.jsonl"
            cfg_path.write_text(json.dumps({"prompt_mode": "ok"}), encoding="utf-8")
            stub_bin = str(root / "agy.exe")
            rt_dir = root / "rt"
            argv_stub = [sys.executable, "-I", "-X", "utf8", str(fake_script), str(cfg_path), str(log_path)]
            env = _python_child_base_env({"HOME": str(root), "USERPROFILE": str(root), "AGY_BIN": stub_bin})

            orig_writer_cls = _os_compat.StdinPipeWriter

            def _threaded_writer(proc, **kw):
                kw["use_threaded"] = True
                return orig_writer_cls(proc, **kw)

            with (
                mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                mock.patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=(stub_bin, None)),
                mock.patch("agent_voice_input.refiner_agy._os_compat.StdinPipeWriter", side_effect=_threaded_writer),
            ):
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy", max_retries=1, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                try:
                    r1 = ref.refine("种子一句", session_key="agy-p14-cid", fallback_context="seed ctx")
                    self.assertEqual(r1.used_fallback, "")
                    st = ref._threads[("agy-p14-cid", "agent")]
                    cid1 = st.conversation_id
                    self.assertTrue(cid1)
                    w1 = ref._worker
                    self.assertIsNotNone(w1)
                    assert w1 is not None
                    target_fd = w1.stdin_fd

                    orig_write = os.write
                    injected = [False]

                    def _delayed_zero_fail(fd: int, buf: bytes | memoryview) -> int:
                        if fd == target_fd and not injected[0]:
                            injected[0] = True
                            time.sleep(0.08)
                            w1.proc.terminate()
                            raise BrokenPipeError("delayed 0-byte break before first byte")
                        return orig_write(fd, buf)

                    with mock.patch("agent_voice_input.refiner_agy.os.write", side_effect=_delayed_zero_fail):
                        r2 = ref.refine("第二句冷恢复", session_key="agy-p14-cid", fallback_context="seed ctx")
                    self.assertTrue(injected[0])
                    self.assertEqual(r2.used_fallback, "")
                    self.assertEqual(r2.retries, 1)
                    # Phase 1 cold cleanup discards w1 + wipes isolated storage, so retry opens a fresh cold session
                    cid2 = st.conversation_id
                    self.assertTrue(cid2)
                    self.assertEqual(st.turn_count, 1)

                    # >500ms (700ms) delayed 0-byte BrokenPipeError while cancelled during first byte
                    # enters uncertain/poisoned state on writer, discards worker + cold-cleans isolated storage.
                    w2 = ref._worker
                    self.assertIsNotNone(w2)
                    assert w2 is not None
                    pid2 = w2.proc.pid
                    self.assertNotEqual(pid2, w1.proc.pid)
                    pid2_rpcs = [
                        ev["method"]
                        for ev in _read_jsonl_events(log_path)
                        if ev.get("event") == "rpc" and ev.get("pid") == pid2
                    ]
                    self.assertIn("session/new", pid2_rpcs)
                    self.assertNotIn("session/resume", pid2_rpcs)
                    target_fd2 = w2.stdin_fd
                    entered_first_byte = threading.Event()
                    injected_700 = [False]

                    def _delayed_700ms_zero_fail(fd: int, buf: bytes | memoryview) -> int:
                        if fd == target_fd2 and len(buf) == 1 and not injected_700[0]:
                            injected_700[0] = True
                            entered_first_byte.set()
                            time.sleep(0.7)
                            raise BrokenPipeError("delayed 700ms 0-byte break before first byte")
                        return orig_write(fd, buf)

                    tok_cancel = CancelToken()
                    cancel_box: list[object] = []

                    def _run_cancel() -> None:
                        with mock.patch(
                            "agent_voice_input.refiner_agy.os.write",
                            side_effect=_delayed_700ms_zero_fail,
                        ):
                            cancel_box.append(
                                ref.refine(
                                    "第三句取消",
                                    session_key="agy-p14-cid",
                                    fallback_context="seed ctx",
                                    cancel_token=tok_cancel,
                                )
                            )

                    th_cancel = threading.Thread(target=_run_cancel)
                    th_cancel.start()
                    self.assertTrue(entered_first_byte.wait(timeout=5.0))
                    tok_cancel.cancel()
                    th_cancel.join(timeout=5.0)
                    self.assertFalse(th_cancel.is_alive())
                    self.assertTrue(injected_700[0])
                    self.assertEqual(len(cancel_box), 1)
                    self.assertEqual(getattr(cancel_box[0], "used_fallback", ""), "cancelled")
                    self.assertTrue(w2.stdin_writer.first_byte_uncertain)
                    self.assertTrue(w2.stdin_writer.poisoned)
                    self.assertIsNone(ref._worker)
                    # Phase 1 cold cleanup clears CID after worker discard so next turn opens cleanly
                    self.assertEqual(st.conversation_id, "")
                    self.assertEqual(st.turn_count, 0)

                    # Subsequent turn seamlessly starts a fresh cold session with ZERO session/resume on new PID
                    r3 = ref.refine("第四句新会话", session_key="agy-p14-cid", fallback_context="seed ctx")
                    self.assertEqual(r3.used_fallback, "")
                    self.assertTrue(st.conversation_id)
                    self.assertEqual(st.turn_count, 1)
                    w3 = ref._worker
                    self.assertIsNotNone(w3)
                    assert w3 is not None
                    pid3 = w3.proc.pid
                    self.assertNotIn(pid3, (w1.proc.pid, pid2))
                    pid3_rpcs = [
                        ev["method"]
                        for ev in _read_jsonl_events(log_path)
                        if ev.get("event") == "rpc" and ev.get("pid") == pid3
                    ]
                    self.assertIn("session/new", pid3_rpcs)
                    self.assertNotIn("session/resume", pid3_rpcs)
                finally:
                    ref.close()


class TestWindowsM3Cycle2Cleanup(unittest.TestCase):
    """Targeted regression tests for M3 Cycle 2 path validation, junctions, stdin EOF, and login cleanup."""

    def test_posix_explicit_cli_stat_permission_error_fails_closed_without_paid_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3c2-posix-perm-") as td:
            root = Path(td)
            path_dir = root / "pathbin"
            path_dir.mkdir()
            valid_codex = path_dir / "codex"
            valid_agy = path_dir / "agy"
            valid_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            valid_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            if os.name != "nt":
                valid_codex.chmod(0o755)
                valid_agy.chmod(0o755)

            secret_dir = root / "RestrictedDirTok4419"
            secret_dir.mkdir()
            blocked_codex = secret_dir / "codex"
            blocked_agy = secret_dir / "agy"
            blocked_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            blocked_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            real_stat = os.stat
            blocked_abs = {os.path.abspath(str(blocked_codex)), os.path.abspath(str(blocked_agy))}

            def _stat_perm_denied(path: object, *args: object, **kwargs: object) -> os.stat_result:
                if isinstance(path, (str, os.PathLike)) and os.path.abspath(os.fspath(path)) in blocked_abs:
                    raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
                return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

            env = {
                "HOME": str(root / "iso_home"),
                "PATH": str(path_dir),
                "CODEX_BIN": str(blocked_codex),
                "AGY_BIN": str(blocked_agy),
                "DEEPSEEK_API_KEY": "dummy-deepseek-paid-key",
            }
            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=False),
                mock.patch("agent_voice_input.local_cli.os.stat", side_effect=_stat_perm_denied),
                mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn subprocess")),
            ):
                res_p, res_err = local_cli.inspect_explicit_local_cli_bin(blocked_codex, env=env)
                self.assertIsNone(res_p)
                self.assertIsNotNone(res_err)
                assert res_err is not None
                self.assertIn("cannot access local CLI path", res_err)
                self.assertIn("Permission denied", res_err)
                self.assertNotIn("RestrictedDirTok4419", res_err)

                # Missing path still returns (None, None) on POSIX (preserving missing_cli contract)
                self.assertEqual(
                    local_cli.inspect_explicit_local_cli_bin(root / "does_not_exist", env=env),
                    (None, None),
                )

                # auto routing MUST fail closed on codex-cli and NEVER slip to paid DeepSeek API key
                cfg_auto = Config(refiner=RefinerConfig(provider="auto"))
                creds = resolve_credentials(cfg_auto, env)
                self.assertEqual(
                    config_mod.select_refiner_provider(cfg_auto, creds, env),
                    "codex-cli",
                )
                pipe = explain_pipeline_selection(cfg_auto, creds, env)
                ref_d = pipe["refiner"]
                self.assertEqual(ref_d["provider"], "codex-cli")
                self.assertFalse(ref_d["ready"])
                self.assertEqual(ref_d["unsafe_cli_var"], "CODEX_BIN")
                self.assertIn("Permission denied", ref_d["unsafe_cli_error"])
                self.assertNotIn("RestrictedDirTok4419", json.dumps(pipe))

                st = resolve_codex_cli_status(cfg_auto, env=env)
                self.assertIsNotNone(st)
                assert st is not None
                self.assertEqual(st["state"], "error")
                self.assertIn("Permission denied", st["reason"])

                with self.assertRaises(ConfigError) as cm:
                    config_mod.validate_local_cli_refiner_config(cfg_auto, env=env, creds=creds)
                self.assertIn("CODEX_BIN", str(cm.exception))
                self.assertIn("Permission denied", str(cm.exception))

    def test_windows_path_node_exe_skips_inaccessible_dir_and_fails_closed_when_none_found(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3c2-node-path-") as td:
            root = Path(td)
            blocked_dir = root / "WindowsAppsSecretTok771"
            good_node_dir = root / "nodejs"
            empty_dir = root / "empty"
            npm_dir = root / "npm"
            for d in (blocked_dir, good_node_dir, empty_dir):
                d.mkdir()
            (good_node_dir / "node.exe").write_bytes(b"MZ-good-node")

            entry_js = npm_dir / "node_modules" / "pkg" / "bin" / "cli.js"
            entry_js.parent.mkdir(parents=True)
            entry_js.write_text("console.log('ok');\n", encoding="ascii")
            cmd_f = npm_dir / "codex.cmd"
            cmd_f.write_text(
                '"%_prog%" "%dp0%\\node_modules\\pkg\\bin\\cli.js" %*\r\n',
                encoding="ascii",
            )

            blocked_node_abs = os.path.abspath(str(blocked_dir / "node.exe"))
            real_stat = os.stat

            def _stat_denying_windowsapps(path: object, *args: object, **kwargs: object) -> os.stat_result:
                if isinstance(path, (str, os.PathLike)) and os.path.abspath(os.fspath(path)) == blocked_node_abs:
                    raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
                return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch("agent_voice_input.local_cli.os.stat", side_effect=_stat_denying_windowsapps),
            ):
                # 1. Inaccessible first PATH dir (e.g. WindowsApps) MUST NOT block valid later nodejs\node.exe
                env_ok = {"PATH": f"{blocked_dir};{good_node_dir}"}
                argv = local_cli.resolve_local_cli_command(str(cmd_f), env=env_ok)
                self.assertEqual(
                    argv,
                    [os.path.abspath(str(good_node_dir / "node.exe")), os.path.abspath(str(entry_js))],
                )

                # 2. When NO valid node.exe exists and an entry hit PermissionError -> fail closed without path echo
                env_fail = {"PATH": f"{blocked_dir};{empty_dir}"}
                with self.assertRaises(ValueError) as cm:
                    local_cli.resolve_local_cli_command(str(cmd_f), env=env_fail)
                err = str(cm.exception)
                self.assertIn("unable to verify Windows node.exe", err)
                self.assertIn("Permission denied", err)
                self.assertNotIn("WindowsAppsSecretTok771", err)

                # 3. os.path.realpath OSError is wrapped into ValueError without echoing path
                exe_f = npm_dir / "native.exe"
                exe_f.write_bytes(b"MZ-exe")
                with mock.patch(
                    "agent_voice_input.local_cli.os.path.realpath",
                    side_effect=PermissionError(errno.EACCES, "Permission denied", str(exe_f)),
                ):
                    for target, allow_js in ((str(exe_f), False), (str(cmd_f), False), (str(entry_js), True)):
                        with self.assertRaises(ValueError) as cm_rp:
                            local_cli.resolve_local_cli_command(target, env=env_ok, allow_js_entry=allow_js)
                        self.assertIn("Permission denied", str(cm_rp.exception))
                        self.assertNotIn(str(npm_dir), str(cm_rp.exception))

    def test_windows_extensionless_exe_permission_error_does_not_fall_through_to_com_or_cmd(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3c2-extless-perm-") as td:
            root = Path(td)
            node_dir = root / "nodebin"
            cli_dir = root / "clidir"
            node_dir.mkdir()
            (node_dir / "node.exe").write_bytes(b"MZ-node")
            entry_js = cli_dir / "node_modules" / "pkg" / "bin" / "cli.js"
            entry_js.parent.mkdir(parents=True)
            entry_js.write_text("console.log('ok');\n", encoding="ascii")
            (cli_dir / "codex.exe").write_bytes(b"MZ-blocked")
            (cli_dir / "codex.com").write_bytes(b"MZ-com")
            (cli_dir / "codex.cmd").write_text(
                '"%_prog%" "%dp0%\\node_modules\\pkg\\bin\\cli.js" %*\r\n',
                encoding="ascii",
            )
            win_env = {"PATH": str(node_dir)}
            blocked_exe_abs = os.path.abspath(str(cli_dir / "codex.exe"))
            real_stat = os.stat

            def _stat_denying_exe(path: object, *args: object, **kwargs: object) -> os.stat_result:
                if isinstance(path, (str, os.PathLike)) and os.path.abspath(os.fspath(path)) == blocked_exe_abs:
                    raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
                return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch("agent_voice_input._os_compat.is_windows", return_value=True):
                with mock.patch("agent_voice_input.local_cli.os.stat", side_effect=_stat_denying_exe):
                    # Both resolve_local_cli_command and inspect_explicit_local_cli_bin fail closed immediately
                    with self.assertRaises(ValueError) as cm:
                        local_cli.resolve_local_cli_command(str(cli_dir / "codex"), env=win_env)
                    self.assertIn("Permission denied", str(cm.exception))
                    self.assertNotIn(str(cli_dir), str(cm.exception))

                    res_p, res_err = local_cli.inspect_explicit_local_cli_bin(cli_dir / "codex", env=win_env)
                    self.assertIsNone(res_p)
                    self.assertIsNotNone(res_err)
                    assert res_err is not None
                    self.assertIn("Permission denied", res_err)
                    self.assertNotIn(str(cli_dir), res_err)

                # When .exe and .com are absent, both resolve_local_cli_command and inspect_explicit_local_cli_bin
                # consistently resolve the safe .cmd shim
                (cli_dir / "codex.exe").unlink()
                (cli_dir / "codex.com").unlink()
                argv = local_cli.resolve_local_cli_command(str(cli_dir / "codex"), env=win_env)
                self.assertEqual(
                    argv,
                    [os.path.abspath(str(node_dir / "node.exe")), os.path.abspath(str(entry_js))],
                )
                res_p2, res_err2 = local_cli.inspect_explicit_local_cli_bin(cli_dir / "codex", env=win_env)
                self.assertEqual(res_p2, os.path.abspath(str(cli_dir / "codex.cmd")))
                self.assertIsNone(res_err2)

    def test_windows_local_dir_junction_allowed_for_nvm_scoop_pnpm_while_escape_and_unc_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3c2-junction-") as td:
            root = Path(td)
            real_nvm = root / "nvm" / "v22"
            pnpm_pkg_bin = real_nvm / "node_modules" / ".pnpm" / "codex@1" / "node_modules" / "codex" / "bin"
            pnpm_pkg_bin.mkdir(parents=True)
            real_entry = pnpm_pkg_bin / "cli.js"
            real_entry.write_text("console.log('ok');\n", encoding="ascii")
            (real_nvm / "node.exe").write_bytes(b"MZ-node")
            (real_nvm / "codex.cmd").write_text(
                '"%~dp0\\node.exe" "%~dp0\\node_modules\\codex\\bin\\cli.js" %*\r\n',
                encoding="ascii",
            )
            outside_dir = root / "outside"
            (outside_dir / "bin").mkdir(parents=True)
            (outside_dir / "bin" / "evil.js").write_text("console.log('evil');\n", encoding="ascii")
            (real_nvm / "evil.cmd").write_text(
                '"%~dp0\\node.exe" "%~dp0\\node_modules\\evil\\bin\\evil.js" %*\r\n',
                encoding="ascii",
            )

            win_env = {"PATH": ""}
            mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

            with mock.patch("agent_voice_input._os_compat.is_windows", return_value=True):
                # 1. Real filesystem symlinks (nvm ancestor dir + pnpm node_modules/codex + escaping evil link)
                can_symlink = True
                nodejs_link = root / "nodejs"
                pnpm_link = real_nvm / "node_modules" / "codex"
                evil_link = real_nvm / "node_modules" / "evil"
                try:
                    os.symlink(real_nvm, nodejs_link, target_is_directory=True)
                    os.symlink(pnpm_pkg_bin.parent, pnpm_link, target_is_directory=True)
                    os.symlink(outside_dir, evil_link, target_is_directory=True)
                except OSError:
                    can_symlink = False

                if can_symlink:
                    argv_ok = local_cli.resolve_local_cli_command(str(nodejs_link / "codex.cmd"), env=win_env)
                    self.assertEqual(
                        argv_ok,
                        [
                            os.path.abspath(str(nodejs_link / "node.exe")),
                            os.path.abspath(str(nodejs_link / "node_modules" / "codex" / "bin" / "cli.js")),
                        ],
                    )
                    argv_js = local_cli.resolve_local_cli_command(
                        str(nodejs_link / "node_modules" / "codex" / "bin" / "cli.js"),
                        env={"PATH": str(nodejs_link)},
                        allow_js_entry=True,
                    )
                    self.assertEqual(
                        argv_js,
                        [
                            os.path.abspath(str(nodejs_link / "node.exe")),
                            os.path.abspath(str(nodejs_link / "node_modules" / "codex" / "bin" / "cli.js")),
                        ],
                    )
                    # Symlink escaping node_modules MUST still be rejected
                    with self.assertRaises(ValueError) as cm_esc:
                        local_cli.resolve_local_cli_command(str(nodejs_link / "evil.cmd"), env=win_env)
                    self.assertIn("escapes node_modules", str(cm_esc.exception))

                # 2. Simulated NTFS junction metadata (runs on unprivileged Windows CI too)
                sim_dir = root / "scoop_current"
                sim_bin = sim_dir / "node_modules" / "pkg" / "bin"
                sim_bin.mkdir(parents=True)
                sim_js = sim_bin / "cli.js"
                sim_js.write_text("console.log('ok');\n", encoding="ascii")
                (sim_dir / "node.exe").write_bytes(b"MZ-node")
                sim_cmd = sim_dir / "codex.cmd"
                sim_cmd.write_text(
                    '"%~dp0\\node.exe" "%~dp0\\node_modules\\pkg\\bin\\cli.js" %*\r\n',
                    encoding="ascii",
                )
                real_lstat = os.lstat
                real_rp = os.path.realpath

                def _sim_junction_lstat(p: object) -> Any:
                    st = real_lstat(p)  # type: ignore[arg-type]
                    if os.path.abspath(str(p)) in (
                        os.path.abspath(str(sim_dir)),
                        os.path.abspath(str(sim_dir / "node_modules" / "pkg")),
                    ):
                        return SimpleNamespace(
                            st_mode=st.st_mode,
                            st_size=st.st_size,
                            st_reparse_tag=mount_tag,
                            st_file_attributes=reparse_flag,
                        )
                    return st

                with mock.patch("agent_voice_input.local_cli.os.lstat", side_effect=_sim_junction_lstat):
                    argv_sim = local_cli.resolve_local_cli_command(str(sim_cmd), env=win_env)
                    self.assertEqual(
                        argv_sim,
                        [os.path.abspath(str(sim_dir / "node.exe")), os.path.abspath(str(sim_js))],
                    )

                    # Same junction resolving to UNC MUST still be rejected
                    def _unc_rp(p: object) -> str:
                        if os.path.abspath(str(p)).startswith(os.path.abspath(str(sim_dir))):
                            return r"\\evil-host\share\scoop\cli.js"
                        return real_rp(p)  # type: ignore[arg-type]

                    with mock.patch("agent_voice_input.local_cli.os.path.realpath", side_effect=_unc_rp):
                        with self.assertRaises(ValueError):
                            local_cli.resolve_local_cli_command(str(sim_cmd), env=win_env)

    def test_agy_send_rpc_fails_fast_when_stdin_writer_returns_false(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3c2-agy-stdin-false-") as td:
            root = Path(td)
            # Child sleeps with stdout open (never emits EOF on its own) to prove _send_rpc does NOT wait for hard_timeout
            sleeper = root / "sleeper.py"
            sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
            stub_bin = str(root / "agy.exe")
            argv_stub = [sys.executable, "-I", str(sleeper)]
            env = _python_child_base_env({"HOME": str(root), "USERPROFILE": str(root), "AGY_BIN": stub_bin})
            cfg = Config(refiner=RefinerConfig(provider="agy", timeout_sec=12.0, max_retries=0))

            with (
                mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                mock.patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=(stub_bin, None)),
                mock.patch.object(_os_compat.StdinPipeWriter, "write", return_value=False),
            ):
                ref = AgyRefiner(cfg, env=env, runtime_dir=root / "rt")
                try:
                    t0 = time.monotonic()
                    res = ref.refine("测试 stdin 断管快速失败", session_key="agy-stdin-false")
                    elapsed = time.monotonic() - t0
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertIn("stdin pipe closed", res.warning)
                    self.assertLess(elapsed, 4.0, f"expected fast failure, took {elapsed:.2f}s")
                    self.assertIsNone(ref._worker)
                finally:
                    ref.close()

    def test_codex_login_status_keyboard_interrupt_terminates_process_tree(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3c2-login-kbint-") as td:
            root = Path(td)
            sleeper = root / "codex_login_sleep.py"
            sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
            stub_bin = str(root / "codex.exe")
            argv_stub = [sys.executable, "-I", str(sleeper)]
            env = _python_child_base_env({"HOME": str(root), "USERPROFILE": str(root), "CODEX_BIN": stub_bin})
            cfg = Config(refiner=RefinerConfig(provider="codex-cli"))

            orig_spawn = _os_compat.spawn_process_tree
            spawned: list[_os_compat.ChildProcessTree] = []
            stop_calls: list[bool] = []
            orig_stop = refiner_codex_cli.stop_process_group

            def _tracked_spawn(*args: Any, **kwargs: Any) -> _os_compat.ChildProcessTree:
                tree = orig_spawn(*args, **kwargs)
                spawned.append(tree)
                tree.proc.communicate = mock.MagicMock(side_effect=KeyboardInterrupt("user ctrl-c"))  # type: ignore[method-assign]
                return tree

            def _tracked_stop(tree: Any, **kwargs: Any) -> None:
                stop_calls.append(bool(kwargs.get("fast")))
                orig_stop(tree, **kwargs)

            with (
                mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=(stub_bin, None)),
                mock.patch("agent_voice_input.refiner_codex_cli._os_compat.spawn_process_tree", side_effect=_tracked_spawn),
                mock.patch("agent_voice_input.refiner_codex_cli.stop_process_group", side_effect=_tracked_stop),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    resolve_codex_cli_status(cfg, env=env, codex_bin=stub_bin, timeout_sec=10.0)

            self.assertEqual(len(spawned), 1)
            self.assertEqual(stop_calls, [True])
            self.assertFalse(spawned[0].is_alive())
            self.assertIsNotNone(spawned[0].proc.poll())

    def test_windows_auto_discovered_broken_npm_shim_fails_closed_without_paid_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3c2-autodisc-broken-") as td:
            root = Path(td)
            app_home = root / "app_home"
            npm_dir = root / "SecretNpmDir442"
            appdata = root / "AppDataRoaming"
            default_npm = appdata / "npm"
            blocked_node_dir = root / "BlockedNodeDir773"
            good_exe_dir = root / "GoodNativeDir"
            inaccessible_path_dir = root / "WindowsAppsNoAccess"
            for d in (app_home, npm_dir, default_npm, blocked_node_dir, good_exe_dir, inaccessible_path_dir):
                d.mkdir(parents=True)

            entry_js = npm_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            entry_js.parent.mkdir(parents=True)
            entry_js.write_text("console.log('ok');\n", encoding="ascii")
            shim_body = '"%_prog%" "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n'
            (npm_dir / "codex.cmd").write_text(shim_body, encoding="ascii")
            (npm_dir / "agy.cmd").write_text(shim_body, encoding="ascii")

            def_entry_js = default_npm / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            def_entry_js.parent.mkdir(parents=True)
            def_entry_js.write_text("console.log('ok');\n", encoding="ascii")
            (default_npm / "codex.cmd").write_text(shim_body, encoding="ascii")

            synth_paid_key = "synthPaidKey" + "AutoDisc8821"
            base_host_env = {
                "USERPROFILE": str(root),
                "HOME": str(root),
                "APPDATA": str(appdata),
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "OPENAI_API_KEY": synth_paid_key,
            }
            blocked_node_abs = os.path.abspath(str(blocked_node_dir / "node.exe"))
            inaccessible_prefix = os.path.abspath(str(inaccessible_path_dir))
            real_stat = os.stat
            real_lstat = os.lstat

            def _stat_denying_node(path: object, *args: object, **kwargs: object) -> os.stat_result:
                if isinstance(path, (str, os.PathLike)) and os.path.abspath(os.fspath(path)) == blocked_node_abs:
                    raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
                return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

            def _lstat_denying_winapps(path: object, *args: object, **kwargs: object) -> os.stat_result:
                if isinstance(path, (str, os.PathLike)) and os.path.abspath(os.fspath(path)).startswith(inaccessible_prefix):
                    raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
                return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

            cfg_auto = Config(refiner=RefinerConfig(provider="auto"))
            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch(
                    "agent_voice_input.local_cli._discover_windows_store_codex_candidates",
                    return_value=[],
                ),
                mock.patch("agent_voice_input.local_cli.os.stat", side_effect=_stat_denying_node),
                mock.patch("agent_voice_input.local_cli.os.lstat", side_effect=_lstat_denying_winapps),
            ):
                # 1. Broken PATH npm shims (missing node.exe, PermissionError on node.exe) & default %APPDATA%\npm
                for label, path_val, exp_substr in (
                    ("path_missing_node", str(npm_dir), "requires node.exe"),
                    ("path_blocked_node", f"{npm_dir};{blocked_node_dir}", "Permission denied"),
                    ("appdata_default_npm", "", "requires node.exe"),
                ):
                    case_env = {**base_host_env, "PATH": path_val}
                    with self.subTest(case=label), mock.patch.dict(os.environ, case_env, clear=True):
                        c_bin, c_err = config_mod.inspect_codex_bin(case_env)
                        self.assertIsNone(c_bin)
                        self.assertIsNotNone(c_err)
                        assert c_err is not None
                        self.assertIn(exp_substr, c_err)
                        self.assertNotIn("SecretNpmDir442", c_err)
                        self.assertNotIn("BlockedNodeDir773", c_err)
                        self.assertNotIn(synth_paid_key, c_err)

                        snap = resolve_pipeline_snapshot(cfg_auto, env=case_env)
                        self.assertIsNotNone(snap.codex_cli_status)
                        assert snap.codex_cli_status is not None
                        self.assertEqual(snap.codex_cli_status["state"], "error")
                        self.assertEqual(snap.provider, "codex-cli")

                        with self.assertRaises(ConfigError) as cm_create:
                            create_refiner(cfg_auto, env=case_env)
                        self.assertIn(exp_substr, str(cm_create.exception))
                        with self.assertRaises(ConfigError) as cm_val:
                            config_mod.validate_local_cli_refiner_config(cfg_auto, env=case_env)
                        self.assertIn(exp_substr, str(cm_val.exception))

                # 2. Broken PATH npm shim with missing JS target -> fail-closed
                entry_js.unlink()
                env_missing_js = {**base_host_env, "PATH": str(npm_dir)}
                with mock.patch.dict(os.environ, env_missing_js, clear=True):
                    c_bin_js, c_err_js = config_mod.inspect_codex_bin(env_missing_js)
                    self.assertIsNone(c_bin_js)
                    self.assertIsNotNone(c_err_js)
                    assert c_err_js is not None
                    self.assertIn("npm shim target component missing", c_err_js)
                    snap_js = resolve_pipeline_snapshot(cfg_auto, env=env_missing_js)
                    self.assertEqual(snap_js.provider, "codex-cli")

                    # agy auto-discovery also surfaces broken npm shim reason
                    a_bin, a_err = config_mod.inspect_agy_bin(env_missing_js)
                    self.assertIsNone(a_bin)
                    self.assertIsNotNone(a_err)
                    assert a_err is not None
                    self.assertIn("npm shim target component missing", a_err)

                # 3. Broken shim earlier in PATH MUST NOT block valid native .exe later in PATH
                good_exe = good_exe_dir / "codex.exe"
                good_exe.write_bytes(b"MZ-valid-codex")
                env_with_good = {**base_host_env, "PATH": f"{npm_dir};{good_exe_dir}"}
                with mock.patch.dict(os.environ, env_with_good, clear=True):
                    self.assertEqual(
                        config_mod.inspect_codex_bin(env_with_good),
                        (os.path.abspath(str(good_exe)), None),
                    )

                # 4. Truly uninstalled (even with inaccessible WindowsApps dir in PATH) -> (None, None) & legal openai fallback
                (default_npm / "codex.cmd").unlink()
                env_uninstalled = {**base_host_env, "PATH": str(inaccessible_path_dir)}
                with mock.patch.dict(os.environ, env_uninstalled, clear=True):
                    self.assertEqual(config_mod.inspect_codex_bin(env_uninstalled), (None, None))
                    self.assertEqual(config_mod.inspect_agy_bin(env_uninstalled), (None, None))
                    snap_ok = resolve_pipeline_snapshot(cfg_auto, env=env_uninstalled)
                    self.assertIsNotNone(snap_ok.codex_cli_status)
                    assert snap_ok.codex_cli_status is not None
                    self.assertEqual(snap_ok.codex_cli_status["state"], "missing_cli")
                    self.assertEqual(snap_ok.provider, "openai")

    def test_verified_codex_target_spawn_file_not_found_fails_closed_without_paid_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3c2-spawn-fnf-") as td:
            root = Path(td)
            app_home = root / "app_home"
            app_home.mkdir()
            fake_codex = root / "codex"
            fake_codex.write_text("#!/nonexistent/interp\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(fake_codex, 0o700)
            env = {
                "HOME": str(root),
                "USERPROFILE": str(root),
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "PATH": "",
                "CODEX_BIN": str(fake_codex),
                "OPENAI_API_KEY": "synthPaidKey" + "SpawnFnf3319",
            }
            cfg_auto = Config(refiner=RefinerConfig(provider="auto"))

            # 1. Verified target failing at spawn_process_tree with FileNotFoundError -> state="error", no openai fallback
            with (
                mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=(str(fake_codex), None)),
                mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=[str(fake_codex)]),
                mock.patch(
                    "agent_voice_input.refiner_codex_cli._os_compat.spawn_process_tree",
                    side_effect=FileNotFoundError(errno.ENOENT, "No such file or directory", "/nonexistent/interp"),
                ),
            ):
                snap = resolve_pipeline_snapshot(cfg_auto, env=env)
                self.assertIsNotNone(snap.codex_cli_status)
                assert snap.codex_cli_status is not None
                self.assertEqual(snap.codex_cli_status["state"], "error")
                self.assertEqual(snap.provider, "codex-cli")

            # 2. Verified target vanishing before resolve_local_cli_command -> state="error", no openai fallback
            with (
                mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=(str(fake_codex), None)),
                mock.patch(
                    "agent_voice_input.local_cli.resolve_local_cli_command",
                    side_effect=FileNotFoundError(errno.ENOENT, "No such file or directory", str(fake_codex)),
                ),
            ):
                st_resolve_fnf = resolve_codex_cli_status(cfg_auto, env=env)
                self.assertIsNotNone(st_resolve_fnf)
                assert st_resolve_fnf is not None
                self.assertEqual(st_resolve_fnf["state"], "error")

            # 3. Direct codex_bin kwarg pointing to nonexistent path preserves missing_cli contract
            with mock.patch(
                "agent_voice_input.refiner_codex_cli._os_compat.spawn_process_tree",
                side_effect=FileNotFoundError(errno.ENOENT, "No such file or directory", str(root / "missing-bin")),
            ):
                st_direct_missing = resolve_codex_cli_status(
                    None, env=env, codex_bin=str(root / "missing-bin")
                )
                self.assertIsNotNone(st_direct_missing)
                assert st_direct_missing is not None
                self.assertEqual(st_direct_missing["state"], "missing_cli")

    def test_posix_explicit_cli_bin_nul_byte_fails_closed_without_crash(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m3c2-posix-nul-") as td:
            bad_path = f"/tmp/SecretNulTok991\x00codex"
            env = {"HOME": td, "PATH": "", "CODEX_BIN": bad_path}
            with mock.patch("agent_voice_input._os_compat.is_windows", return_value=False):
                resolved, err = local_cli.inspect_explicit_local_cli_bin(Path(bad_path), env=env)
                self.assertIsNone(resolved)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("ValueError", err)
                self.assertNotIn("SecretNulTok991", err)

                c_bin, c_err = config_mod.inspect_codex_bin(env)
                self.assertIsNone(c_bin)
                self.assertIsNotNone(c_err)
                assert c_err is not None
                self.assertIn("ValueError", c_err)
                self.assertNotIn("SecretNulTok991", c_err)


class TestWinTestHelpersLauncherContract(unittest.TestCase):
    """Verify fake Python CLI launcher selection (Python 3.10-3.14+), exit code, and PID contract."""

    def test_resolve_windows_venv_launcher_supports_py313_and_py310_and_fails_closed(self) -> None:
        from tests._win_test_helpers import _resolve_windows_venv_launcher

        with tempfile.TemporaryDirectory(prefix="avi-launcher-layout-") as td:
            root = Path(td)
            nt_dir = root / "Lib" / "venv" / "scripts" / "nt"
            nt_dir.mkdir(parents=True)

            # Empty layout MUST fail closed (never silently fall back to sys.executable)
            with self.assertRaises(RuntimeError):
                _resolve_windows_venv_launcher(base_prefix=root, gil_disabled=False)

            # Python 3.10-3.12 layout: Lib/venv/scripts/nt/python.exe
            py310_launcher = nt_dir / "python.exe"
            py310_launcher.write_bytes(b"MZ-310")
            self.assertEqual(
                _resolve_windows_venv_launcher(base_prefix=root, gil_disabled=False),
                py310_launcher,
            )

            # Python 3.13+ layout: venvlauncher.exe takes priority over legacy python.exe
            py313_launcher = nt_dir / "venvlauncher.exe"
            py313_launcher.write_bytes(b"MZ-313")
            self.assertEqual(
                _resolve_windows_venv_launcher(base_prefix=root, gil_disabled=False),
                py313_launcher,
            )

            # Free-threaded layout: venvlaunchert.exe takes priority when Py_GIL_DISABLED
            py313t_launcher = nt_dir / "venvlaunchert.exe"
            py313t_launcher.write_bytes(b"MZ-313t")
            self.assertEqual(
                _resolve_windows_venv_launcher(base_prefix=root, gil_disabled=True),
                py313t_launcher,
            )

    def test_write_fake_python_cli_real_launch_exit_code_and_ppid_semantics(self) -> None:
        from tests._win_test_helpers import _resolve_windows_venv_launcher, write_fake_python_cli

        with tempfile.TemporaryDirectory(prefix="avi-fake-cli-pid-") as td:
            root = Path(td)
            cli_path = write_fake_python_cli(
                root,
                "probe_cli",
                (
                    "import json, os, sys\n"
                    "print(json.dumps({'pid': os.getpid(), 'ppid': os.getppid(), 'msg': '中文测试'}, ensure_ascii=False))\n"
                    "sys.exit(7)\n"
                ),
            )
            min_env: dict[str, str] = {"PATH": ""}
            if os.name == "nt":
                launcher = _resolve_windows_venv_launcher()
                self.assertIn(launcher.name.lower(), ("venvlauncher.exe", "venvlaunchert.exe", "python.exe"))
                self.assertNotEqual(launcher.resolve(), Path(sys.executable).resolve())
                for key in ("SystemRoot", "WINDIR"):
                    val = os.environ.get(key)
                    if val:
                        min_env[key] = val

            argv = local_cli.resolve_local_cli_command(str(cli_path), env=min_env)
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=min_env,
            )
            try:
                stdout, stderr = proc.communicate(timeout=15.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)

            self.assertEqual(stderr, "", f"unexpected stderr from fake CLI: {stderr!r}")
            self.assertEqual(proc.returncode, 7)
            payload = json.loads(stdout.strip())
            self.assertEqual(payload["msg"], "中文测试")
            if os.name == "nt":
                self.assertEqual(payload["ppid"], proc.pid)
                self.assertNotEqual(payload["pid"], proc.pid)
            else:
                self.assertEqual(payload["pid"], proc.pid)


class TestWindowsStoreCodexFallbackAndInstallPs1(unittest.TestCase):
    """Offline tests for Microsoft Store codex.exe fallback, silent-upgrade refresh, and install.ps1 UX."""

    @staticmethod
    def _make_fake_winreg(
        packages: dict[str, tuple[Any, int] | BaseException],
        *,
        open_root_error: BaseException | None = None,
    ) -> tuple[Any, list[tuple[Any, str]]]:
        open_calls: list[tuple[Any, str]] = []
        root_token = object()

        class _FakeKey:
            def __init__(self, target: Any) -> None:
                self._target = target

            def __enter__(self) -> "_FakeKey":
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

        def _open_key(key: Any, sub_key: str) -> _FakeKey:
            open_calls.append((key, sub_key))
            expected_root = (
                r"Software\Classes\Local Settings\Software\Microsoft\Windows"
                r"\CurrentVersion\AppModel\Repository\Packages"
            )
            if key == "HKCU":
                if open_root_error is not None:
                    raise open_root_error
                if sub_key == expected_root:
                    return _FakeKey(root_token)
                raise FileNotFoundError(errno.ENOENT, "missing key", sub_key)
            if isinstance(key, _FakeKey) and key._target is root_token:
                if sub_key not in packages:
                    raise FileNotFoundError(errno.ENOENT, "missing subkey", sub_key)
                entry = packages[sub_key]
                if isinstance(entry, BaseException):
                    raise entry
                return _FakeKey(entry)
            raise OSError("unexpected key")

        def _enum_key(key: Any, idx: int) -> str:
            if not (isinstance(key, _FakeKey) and key._target is root_token):
                raise OSError("not root key")
            subkey_names = list(packages.keys())
            if idx < 0 or idx >= len(subkey_names):
                raise OSError(errno.ENOENT, "no more items")
            return subkey_names[idx]

        def _query_value_ex(key: Any, value_name: str) -> tuple[Any, int]:
            if value_name != "PackageRootFolder":
                raise FileNotFoundError(errno.ENOENT, "missing value", value_name)
            if isinstance(key, _FakeKey) and isinstance(key._target, tuple):
                return key._target
            raise FileNotFoundError(errno.ENOENT, "missing value", value_name)

        fake_mod = SimpleNamespace(
            HKEY_CURRENT_USER="HKCU",
            REG_SZ=1,
            REG_EXPAND_SZ=2,
            OpenKey=_open_key,
            EnumKey=_enum_key,
            QueryValueEx=_query_value_ex,
        )
        return fake_mod, open_calls

    def test_windows_store_codex_winreg_discovery_security_versioning_and_priority(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-win-store-codex-") as td:
            root = Path(td)
            user_home = root / "home"
            appdata = root / "appdata"
            path_dir = root / "pathbin"
            local_bin = user_home / ".local" / "bin"
            npm_dir = appdata / "npm"
            for d in (user_home, appdata, path_dir, local_bin, npm_dir):
                d.mkdir(parents=True, exist_ok=True)

            def _make_pkg(name: str, *, create_exe: bool = True) -> tuple[Path, Path]:
                pkg_root = root / "WindowsApps" / name
                exe = pkg_root / "app" / "resources" / "codex.exe"
                exe.parent.mkdir(parents=True, exist_ok=True)
                if create_exe:
                    exe.write_bytes(b"MZ-store-codex")
                return pkg_root, exe

            pkg_old, exe_old = _make_pkg("OpenAI.Codex_26.200.1.0_x64__2p2nqsd0c76g0")
            pkg_new, exe_new = _make_pkg("OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0")
            pkg_chat, exe_chat = _make_pkg("OpenAI.ChatGPT-Desktop_1.2025.999.0_arm64__2p2nqsd0c76g0")
            pkg_non_sz, _ = _make_pkg("OpenAI.Codex_98.0.0.0_x64__2p2nqsd0c76g0")
            pkg_evil_pub, _ = _make_pkg("OpenAI.Codex_99.0.0.0_x64__evil000000000")
            pkg_evil_pre, _ = _make_pkg("Evil.OpenAI.Codex_99.0.0.0_x64__2p2nqsd0c76g0")
            pkg_fake_name, _ = _make_pkg("OpenAI.Codex.Fake_99.0.0.0_x64__2p2nqsd0c76g0")
            pkg_extra_seg, _ = _make_pkg("OpenAI.Codex_99.0.0.0_x64_res_extra_2p2nqsd0c76g0")
            pkg_other, _ = _make_pkg("Microsoft.WindowsTerminal_1.22.0.0_x64__8wekyb3d8bbwe")

            packages: dict[str, tuple[Any, int] | BaseException] = {
                "OpenAI.Codex_99.0.0.0_x64__evil000000000": (str(pkg_evil_pub), 1),
                "Evil.OpenAI.Codex_99.0.0.0_x64__2p2nqsd0c76g0": (str(pkg_evil_pre), 1),
                "OpenAI.Codex.Fake_99.0.0.0_x64__2p2nqsd0c76g0": (str(pkg_fake_name), 1),
                "OpenAI.Codex_99.0.0.0_x64_res_extra_2p2nqsd0c76g0": (str(pkg_extra_seg), 1),
                "Microsoft.WindowsTerminal_1.22.0.0_x64__8wekyb3d8bbwe": (str(pkg_other), 1),
                "OpenAI.Codex_98.0.0.0_x64__2p2nqsd0c76g0": (str(pkg_non_sz), 2),  # non-REG_SZ rejected
                "OpenAI.Codex_97.0.0.0_x64__2p2nqsd0c76g0": (r"\\evil\share\pkg", 1),  # UNC rejected
                "OpenAI.Codex_96.0.0.0_x64__2p2nqsd0c76g0": FileNotFoundError("no value"),
                "OpenAI.Codex_95.0.0.0_x64__2p2nqsd0c76g0": ("   ", 1),  # blank rejected
                "OpenAI.Codex_94.0.0.0_x64__2p2nqsd0c76g0": (r"relative\pkg", 1),  # relative rejected
                "OpenAI.Codex_26.200.1.0_x64__2p2nqsd0c76g0": (str(pkg_old), 1),
                "OpenAI.ChatGPT-Desktop_1.2025.999.0_arm64__2p2nqsd0c76g0": (str(pkg_chat), 1),
                "OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0": (str(pkg_new), 1),
            }
            fake_winreg, open_calls = self._make_fake_winreg(packages)
            host_env = {
                "USERPROFILE": str(user_home),
                "HOME": str(user_home),
                "APPDATA": str(appdata),
                "PATH": "",
            }

            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch.dict(sys.modules, {"winreg": fake_winreg}),
                mock.patch.dict(os.environ, host_env, clear=True),
            ):
                # 1. Exact candidate list excludes non-REG_SZ (98.0.0.0), UNC, relative, blank,
                #    forged PublisherId/prefixes/segments and sorts numerically descending.
                self.assertEqual(
                    local_cli._discover_windows_store_codex_candidates(host_env),
                    [exe_new, exe_old, exe_chat],
                )
                self.assertEqual(
                    config_mod.inspect_codex_bin(host_env),
                    (os.path.abspath(str(exe_new)), None),
                )
                self.assertEqual(find_codex_bin(host_env), os.path.abspath(str(exe_new)))

                # 1b. Explicit non-empty CODEX_BIN (case-insensitive) NEVER falls back to Store
                #     even when the explicit file has disappeared in a non-hermetic host env.
                vanished_explicit = root / "vanished-explicit-codex.exe"
                for var_name in ("CODEX_BIN", "codex_bin"):
                    env_missing_exp = {**host_env, var_name: str(vanished_explicit)}
                    with self.subTest(explicit_var=var_name), mock.patch.dict(os.environ, env_missing_exp, clear=True):
                        open_calls.clear()
                        self.assertEqual(config_mod.inspect_codex_bin(env_missing_exp), (None, None))
                        self.assertEqual(local_cli._discover_windows_store_codex_candidates(env_missing_exp), [])
                        self.assertEqual(local_cli._discover_windows_store_codex_candidates(), [])
                        self.assertEqual(open_calls, [])

                # Whitespace-only CODEX_BIN is treated as unset and still allows Store fallback.
                env_blank_exp = {**host_env, "codex_bin": "   "}
                with mock.patch.dict(os.environ, env_blank_exp, clear=True):
                    self.assertEqual(
                        config_mod.inspect_codex_bin(env_blank_exp),
                        (os.path.abspath(str(exe_new)), None),
                    )

                # 2. Missing codex.exe in newest Store dir falls back to second-newest valid Store dir
                exe_new.unlink()
                self.assertEqual(
                    config_mod.inspect_codex_bin(host_env),
                    (os.path.abspath(str(exe_old)), None),
                )

                # 3. Falls back to ChatGPT-Desktop package when Codex packages lack codex.exe
                exe_old.unlink()
                self.assertEqual(
                    config_mod.inspect_codex_bin(host_env),
                    (os.path.abspath(str(exe_chat)), None),
                )

                # 4. Non-regular codex.exe (directory) is rejected by inspect_local_cli_candidate
                exe_chat.unlink()
                exe_chat.mkdir()
                bad_path, bad_err = config_mod.inspect_codex_bin(host_env)
                self.assertIsNone(bad_path)
                self.assertIsNotNone(bad_err)
                assert bad_err is not None
                self.assertIn("not a regular executable", bad_err)
                exe_chat.rmdir()

                # 5. Strict priority: CODEX_BIN > PATH > ~/.local/bin > %APPDATA%\npm > Store
                exe_new.write_bytes(b"MZ-store-codex")
                npm_exe = npm_dir / "codex.exe"
                npm_exe.write_bytes(b"MZ-npm-codex")
                self.assertEqual(find_codex_bin(host_env), os.path.abspath(str(npm_exe)))

                local_exe = local_bin / "codex.exe"
                local_exe.write_bytes(b"MZ-local-codex")
                self.assertEqual(find_codex_bin(host_env), os.path.abspath(str(local_exe)))

                path_exe = path_dir / "codex.exe"
                path_exe.write_bytes(b"MZ-path-codex")
                env_with_path = {**host_env, "PATH": str(path_dir)}
                self.assertEqual(find_codex_bin(env_with_path), os.path.abspath(str(path_exe)))

                explicit_exe = root / "custom-codex.exe"
                explicit_exe.write_bytes(b"MZ-explicit-codex")
                env_explicit = {**env_with_path, "CODEX_BIN": str(explicit_exe)}
                self.assertEqual(find_codex_bin(env_explicit), os.path.abspath(str(explicit_exe)))

                # 6. hermetic=True and non-codex CLI names strictly skip Store registry queries
                open_calls.clear()
                cands_herm = local_cli.local_cli_fallback_candidates(
                    "codex", home=user_home, env=host_env, hermetic=True
                )
                self.assertEqual(open_calls, [])
                self.assertFalse(any("WindowsApps" in str(p) for p in cands_herm))

                cands_agy = local_cli.local_cli_fallback_candidates(
                    "agy", home=user_home, env=host_env, hermetic=False
                )
                self.assertEqual(open_calls, [])
                self.assertFalse(any("WindowsApps" in str(p) for p in cands_agy))

            # 7. Missing registry root / OSError / missing winreg / non-Windows degrade cleanly to []
            fake_err_reg, _ = self._make_fake_winreg({}, open_root_error=FileNotFoundError("no root"))
            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch.dict(sys.modules, {"winreg": fake_err_reg}),
            ):
                self.assertEqual(local_cli._discover_windows_store_codex_candidates({}), [])

            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch.dict(sys.modules, {"winreg": None}),
            ):
                self.assertEqual(local_cli._discover_windows_store_codex_candidates({}), [])

            with mock.patch("agent_voice_input._os_compat.is_windows", return_value=False):
                self.assertEqual(local_cli._discover_windows_store_codex_candidates({}), [])

    def test_codex_cli_refiner_refreshes_store_path_once_on_silent_upgrade(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-store-refresh-") as td:
            root = Path(td)
            fake_script = root / "fake_codex.py"
            fake_script.write_text(_FAKE_CODEX_PY, encoding="utf-8")
            cfg_path = root / "cfg.json"
            log_path = root / "log.jsonl"
            cfg_path.write_text(json.dumps({"turn_mode": "ok"}), encoding="utf-8")
            rt_dir = root / "rt"

            old_bin = root / "WindowsApps" / "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0" / "app" / "resources" / "codex.exe"
            new_bin = root / "WindowsApps" / "OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0" / "app" / "resources" / "codex.exe"
            old_bin.parent.mkdir(parents=True)
            new_bin.parent.mkdir(parents=True)
            old_bin.write_bytes(b"MZ-old")
            new_bin.write_bytes(b"MZ-new")

            argv_stub = [sys.executable, "-I", "-X", "utf8", str(fake_script), str(cfg_path), str(log_path)]
            base_env = _python_child_base_env({"HOME": str(root), "USERPROFILE": str(root)})
            base_env.pop("CODEX_BIN", None)
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0, include_git_status=False))

            # 1. FileNotFoundError during spawn triggers a single refresh to new_bin and succeeds
            seen_resolve_targets: list[str] = []

            def _resolve_fnf_old(target: str, **_kw: Any) -> list[str]:
                seen_resolve_targets.append(target)
                if target == str(old_bin):
                    raise FileNotFoundError(errno.ENOENT, "old store version removed", target)
                return argv_stub

            inspect_seq = iter([(str(old_bin), None), (str(new_bin), None)])
            inspect_calls = 0

            def _inspect_seq(_env: Any) -> tuple[str | None, str | None]:
                nonlocal inspect_calls
                inspect_calls += 1
                return next(inspect_seq)

            ref = CodexCliRefiner(cfg, env=base_env, runtime_dir=rt_dir)
            try:
                with (
                    mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", side_effect=_inspect_seq),
                    mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", side_effect=_resolve_fnf_old),
                ):
                    res = ref.refine("测试升级刷新", session_key="store-upgrade-1")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "cleaned-1")
                self.assertEqual(inspect_calls, 2)
                self.assertEqual(seen_resolve_targets, [str(old_bin), str(new_bin)])
                self.assertIsNotNone(ref._worker)
                assert ref._worker is not None
                self.assertEqual(ref._worker.codex_bin, str(new_bin))
            finally:
                ref.close()

            # 1b. Real spawn_process_tree FileNotFoundError chained with real inspect_codex_bin + fake winreg
            pkg_old_root = old_bin.parents[2]
            pkg_new_root = new_bin.parents[2]
            reg_packages: dict[str, tuple[Any, int] | BaseException] = {
                "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0": (str(pkg_old_root), 1),
            }
            fake_reg_upgrade, _ = self._make_fake_winreg(reg_packages)
            store_host_env = {
                **base_env,
                "USERPROFILE": str(root / "u_home"),
                "HOME": str(root / "u_home"),
                "APPDATA": str(root / "u_appdata"),
                "PATH": "",
            }
            (root / "u_home").mkdir(exist_ok=True)
            (root / "u_appdata").mkdir(exist_ok=True)
            orig_spawn_tree = _os_compat.spawn_process_tree
            spawn_calls: list[str] = []

            def _spawn_cross_platform(argv: Any, *args: Any, **kwargs: Any) -> Any:
                if sys.platform == "win32":
                    return orig_spawn_tree(argv, *args, **kwargs)
                with mock.patch("agent_voice_input._os_compat.is_windows", return_value=False):
                    return orig_spawn_tree(argv, *args, **kwargs)

            last_resolved_target = [""]

            def _resolve_tagged(target: str, **_kw: Any) -> list[str]:
                last_resolved_target[0] = target
                return list(argv_stub)

            def _spawn_fail_first_then_real(argv: Any, *args: Any, **kwargs: Any) -> Any:
                spawn_calls.append(last_resolved_target[0])
                if len(spawn_calls) == 1:
                    # Simulate Store silent upgrade swapping package right at CreateProcess/execve time
                    reg_packages.clear()
                    reg_packages["OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0"] = (str(pkg_new_root), 1)
                    old_bin.unlink()
                    raise FileNotFoundError(errno.ENOENT, "old store executable vanished at spawn", str(old_bin))
                return _spawn_cross_platform(argv, *args, **kwargs)

            ref_spawn = CodexCliRefiner(cfg, env=store_host_env, runtime_dir=rt_dir)
            try:
                with (
                    mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                    mock.patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=True),
                    mock.patch("agent_voice_input._os_compat.harden_private_acl"),
                    mock.patch.dict(sys.modules, {"winreg": fake_reg_upgrade}),
                    mock.patch.dict(os.environ, store_host_env, clear=True),
                    mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", side_effect=_resolve_tagged),
                    mock.patch(
                        "agent_voice_input.refiner_codex_cli._os_compat.spawn_process_tree",
                        side_effect=_spawn_fail_first_then_real,
                    ),
                ):
                    res_sp = ref_spawn.refine("测试 spawn 阶段刷新", session_key="store-upgrade-1b")
                self.assertEqual(res_sp.used_fallback, "")
                self.assertEqual(res_sp.text, "cleaned-1")
                self.assertEqual(spawn_calls, [os.path.abspath(str(old_bin)), os.path.abspath(str(new_bin))])
                self.assertIsNotNone(ref_spawn._worker)
                assert ref_spawn._worker is not None
                self.assertEqual(ref_spawn._worker.codex_bin, os.path.abspath(str(new_bin)))
                rt_sp = ref_spawn.runtime_status()
                self.assertIsNotNone(rt_sp)
                assert rt_sp is not None
                self.assertEqual(rt_sp.codex_bin, os.path.abspath(str(new_bin)))
            finally:
                ref_spawn.close()

            # 2. Pre-spawn missing file (not os.path.isfile) refreshes directly before spawning
            if old_bin.exists():
                old_bin.unlink()
            seen_pre_targets: list[str] = []

            def _resolve_record(target: str, **_kw: Any) -> list[str]:
                seen_pre_targets.append(target)
                return argv_stub

            ref2 = CodexCliRefiner(cfg, env=base_env, runtime_dir=rt_dir)
            try:
                empty_dir = ref2._ensure_empty_workdir()
                with (
                    mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=(str(new_bin), None)) as m_insp,
                    mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", side_effect=_resolve_record),
                ):
                    ref2._run_app_server_session(
                        codex_bin=str(old_bin),
                        empty_dir=empty_dir,
                        timeout_sec=15.0,
                        turn_text_builder=None,
                        requested_model=cfg.refiner.effective_model("codex-cli"),
                        model_explicit=False,
                        requested_effort="low",
                        effort_explicit=False,
                        reuse_worker=True,
                    )
                self.assertEqual(m_insp.call_count, 1)
                self.assertEqual(seen_pre_targets, [str(new_bin)])
                self.assertIsNotNone(ref2._worker)
                assert ref2._worker is not None
                self.assertEqual(ref2._worker.codex_bin, str(new_bin))
            finally:
                ref2.close()

            # 3. Single-refresh bound: if refreshed new_bin ALSO raises FileNotFoundError, stop without loop
            old_bin.write_bytes(b"MZ-old")
            loop_inspect_calls = 0

            def _inspect_both_vanish(_env: Any) -> tuple[str | None, str | None]:
                nonlocal loop_inspect_calls
                loop_inspect_calls += 1
                return (str(old_bin), None) if loop_inspect_calls == 1 else (str(new_bin), None)

            ref3 = CodexCliRefiner(cfg, env=base_env, runtime_dir=rt_dir)
            try:
                with (
                    mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", side_effect=_inspect_both_vanish),
                    mock.patch(
                        "agent_voice_input.local_cli.resolve_local_cli_command",
                        side_effect=FileNotFoundError(errno.ENOENT, "vanished"),
                    ),
                ):
                    res_vanish = ref3.refine("双版本都消失", session_key="store-upgrade-2")
                self.assertEqual(res_vanish.used_fallback, "asr_draft")
                self.assertEqual(loop_inspect_calls, 2)
                rt_st = ref3.runtime_status()
                self.assertIsNotNone(rt_st)
                assert rt_st is not None
                self.assertEqual(rt_st.state, "missing_cli")
            finally:
                ref3.close()

            # 4a. Explicit CODEX_BIN that already vanished NEVER falls back to valid Store package
            reg_only_new, reg_open_calls = self._make_fake_winreg(
                {"OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0": (str(pkg_new_root), 1)}
            )
            old_bin.unlink()
            explicit_vanished_env = {**store_host_env, "CODEX_BIN": str(old_bin)}
            ref4a = CodexCliRefiner(cfg, env=explicit_vanished_env, runtime_dir=rt_dir)
            try:
                with (
                    mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                    mock.patch.dict(sys.modules, {"winreg": reg_only_new}),
                    mock.patch.dict(os.environ, explicit_vanished_env, clear=True),
                ):
                    res_exp_vanished = ref4a.refine("显式路径已删除不回退Store", session_key="store-upgrade-3a")
                self.assertEqual(res_exp_vanished.used_fallback, "asr_draft")
                self.assertEqual(reg_open_calls, [])
                rt_exp_v = ref4a.runtime_status()
                self.assertIsNotNone(rt_exp_v)
                assert rt_exp_v is not None
                self.assertEqual(rt_exp_v.state, "missing_cli")
            finally:
                ref4a.close()

            # 4b. Explicit CODEX_BIN vanishing right at spawn is never silently refreshed to another binary
            old_bin.write_bytes(b"MZ-old")
            explicit_env = {**base_env, "CODEX_BIN": str(old_bin)}
            ref4 = CodexCliRefiner(cfg, env=explicit_env, runtime_dir=rt_dir)
            try:
                with (
                    mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=(str(old_bin), None)) as m_exp_insp,
                    mock.patch(
                        "agent_voice_input.local_cli.resolve_local_cli_command",
                        side_effect=FileNotFoundError(errno.ENOENT, "explicit missing"),
                    ),
                ):
                    res_exp = ref4.refine("显式路径不刷新", session_key="store-upgrade-3")
                self.assertEqual(res_exp.used_fallback, "asr_draft")
                self.assertEqual(m_exp_insp.call_count, 1)
            finally:
                ref4.close()

            # 5. Unsafe error returned during refresh fails closed with source="config"
            err_calls = 0

            def _inspect_then_unsafe(_env: Any) -> tuple[str | None, str | None]:
                nonlocal err_calls
                err_calls += 1
                return (str(old_bin), None) if err_calls == 1 else (None, "broken npm shim")

            ref5 = CodexCliRefiner(cfg, env=base_env, runtime_dir=rt_dir)
            try:
                with (
                    mock.patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", side_effect=_inspect_then_unsafe),
                    mock.patch(
                        "agent_voice_input.local_cli.resolve_local_cli_command",
                        side_effect=FileNotFoundError(errno.ENOENT, "old gone"),
                    ),
                ):
                    res_unsafe = ref5.refine("刷新命中损坏shim", session_key="store-upgrade-4")
                self.assertEqual(res_unsafe.used_fallback, "asr_draft")
                self.assertIn("unsafe CLI entry", res_unsafe.warning)
                rt_unsafe = ref5.runtime_status()
                self.assertIsNotNone(rt_unsafe)
                assert rt_unsafe is not None
                self.assertEqual(rt_unsafe.status_category, "config_error")
            finally:
                ref5.close()

    def test_codex_cli_store_silent_upgrade_syncs_daemon_status_codex_cli_bin(self) -> None:
        class _StubPlatform:
            def is_shim_ok(self) -> bool:
                return True

            def start_hotkey_listener(self, *_a: object, **_kw: object) -> None:
                return None

            def close(self, **_kw: object) -> None:
                return None

        with tempfile.TemporaryDirectory(prefix="avi-store-status-sync-") as td:
            root = Path(td)
            fake_script = root / "fake_codex.py"
            fake_script.write_text(_FAKE_CODEX_PY, encoding="utf-8")
            cfg_path = root / "cfg.json"
            log_path = root / "log.jsonl"
            cfg_path.write_text(json.dumps({"turn_mode": "ok", "plan_type": "plus"}), encoding="utf-8")
            argv_stub = [sys.executable, "-I", "-X", "utf8", str(fake_script), str(cfg_path), str(log_path)]

            user_home = root / "home"
            appdata = root / "appdata"
            app_home = root / "app_home"
            rt_dir = root / "rt"
            for d in (user_home, appdata, app_home, rt_dir):
                d.mkdir(parents=True, exist_ok=True)

            pkg_old = root / "WindowsApps" / "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0"
            pkg_new = root / "WindowsApps" / "OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0"
            old_bin = pkg_old / "app" / "resources" / "codex.exe"
            new_bin = pkg_new / "app" / "resources" / "codex.exe"
            old_bin.parent.mkdir(parents=True)
            new_bin.parent.mkdir(parents=True)

            base_env = _python_child_base_env(
                {
                    "HOME": str(user_home),
                    "USERPROFILE": str(user_home),
                    "APPDATA": str(appdata),
                    "AGENT_VOICE_INPUT_HOME": str(app_home),
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                    "OPENAI_API_KEY": "synthKeyStoreSync9921",
                    "PATH": "",
                }
            )
            base_env.pop("CODEX_BIN", None)
            old_abs = os.path.abspath(str(old_bin))
            new_abs = os.path.abspath(str(new_bin))
            orig_spawn_tree = _os_compat.spawn_process_tree

            def _spawn_cross_platform(argv: Any, *args: Any, **kwargs: Any) -> Any:
                if sys.platform == "win32":
                    return orig_spawn_tree(argv, *args, **kwargs)
                with mock.patch("agent_voice_input._os_compat.is_windows", return_value=False):
                    return orig_spawn_tree(argv, *args, **kwargs)

            for prov_mode in ("codex-cli", "auto"):
                with self.subTest(provider=prov_mode):
                    old_bin.write_bytes(b"MZ-old")
                    new_bin.write_bytes(b"MZ-new")
                    reg_packages: dict[str, tuple[Any, int] | BaseException] = {
                        "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0": (str(pkg_old), 1),
                    }
                    fake_reg, _ = self._make_fake_winreg(reg_packages)
                    cfg = Config(
                        asr=AsrConfig(provider="openai"),
                        refiner=RefinerConfig(provider=prov_mode, max_retries=0, include_git_status=False),
                    )
                    with (
                        mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                        mock.patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=True),
                        mock.patch("agent_voice_input._os_compat.harden_private_acl"),
                        mock.patch.dict(sys.modules, {"winreg": fake_reg}),
                        mock.patch.dict(os.environ, base_env, clear=True),
                        mock.patch.object(
                            refiner_codex_cli,
                            "resolve_codex_cli_status",
                            return_value={"state": "chatgpt", "bin": old_abs, "reason": ""},
                        ),
                        mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                        mock.patch(
                            "agent_voice_input.refiner_codex_cli._os_compat.spawn_process_tree",
                            side_effect=_spawn_cross_platform,
                        ),
                    ):
                        d = daemon_mod.VoiceInputDaemon(
                            cfg,
                            env=base_env,
                            runtime_dir=rt_dir / prov_mode,
                            platform=_StubPlatform(),
                        )
                        try:
                            st0 = d.handle_control({"cmd": "status"})
                            ref0 = st0["pipeline"]["refiner"]
                            self.assertTrue(ref0["ready"])
                            self.assertEqual(ref0["codex_cli_bin"], old_abs)
                            if prov_mode == "codex-cli":
                                self.assertIn(old_abs, ref0["reason"])

                            # Silent Store upgrade: remove old version and switch registry to new version
                            old_bin.unlink()
                            reg_packages.clear()
                            reg_packages["OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0"] = (str(pkg_new), 1)

                            assert isinstance(d.refiner, CodexCliRefiner)
                            res1 = d.refiner.refine("升级后第一次精修", session_key=f"sync-{prov_mode}")
                            self.assertEqual(res1.used_fallback, "")
                            rt1 = d.refiner.runtime_status()
                            self.assertIsNotNone(rt1)
                            assert rt1 is not None
                            self.assertEqual(rt1.codex_bin, new_abs)

                            st1 = d.handle_control({"cmd": "status"})
                            ref1 = st1["pipeline"]["refiner"]
                            self.assertTrue(ref1["ready"])
                            self.assertEqual(ref1["codex_cli_bin"], new_abs)
                            self.assertNotIn(old_abs, ref1["reason"])
                            if prov_mode == "codex-cli":
                                self.assertIn(new_abs, ref1["reason"])

                            # Follow-up refine reuses upgraded worker and status remains stable
                            res2 = d.refiner.refine("升级后第二次精修", session_key=f"sync-{prov_mode}")
                            self.assertEqual(res2.used_fallback, "")
                            st2 = d.handle_control({"cmd": "status"})
                            self.assertEqual(st2["pipeline"]["refiner"]["codex_cli_bin"], new_abs)

                            # If Store package is later uninstalled completely, codex_cli_bin is cleared
                            new_bin.unlink()
                            res3 = d.refiner.refine("卸载后失败", session_key=f"sync-{prov_mode}")
                            self.assertEqual(res3.used_fallback, "asr_draft")
                            st3 = d.handle_control({"cmd": "status"})
                            ref3 = st3["pipeline"]["refiner"]
                            self.assertFalse(ref3["ready"])
                            self.assertEqual(ref3["codex_cli_state"], "missing_cli")
                            self.assertNotIn("codex_cli_bin", ref3)
                        finally:
                            d.close()

    def test_codex_cli_store_silent_upgrade_first_turn_usage_limit_and_auth_error_syncs_bin(self) -> None:
        class _StubPlatform:
            def is_shim_ok(self) -> bool:
                return True

            def start_hotkey_listener(self, *_a: object, **_kw: object) -> None:
                return None

            def close(self, **_kw: object) -> None:
                return None

        with tempfile.TemporaryDirectory(prefix="avi-store-fail-sync-") as td:
            root = Path(td)
            fake_script = root / "fake_codex.py"
            fake_script.write_text(_FAKE_CODEX_PY, encoding="utf-8")
            cfg_path = root / "cfg.json"
            log_path = root / "log.jsonl"
            argv_stub = [sys.executable, "-I", "-X", "utf8", str(fake_script), str(cfg_path), str(log_path)]

            user_home = root / "home"
            appdata = root / "appdata"
            app_home = root / "app_home"
            rt_dir = root / "rt"
            for d_path in (user_home, appdata, app_home, rt_dir):
                d_path.mkdir(parents=True, exist_ok=True)

            pkg_old = root / "WindowsApps" / "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0"
            pkg_new = root / "WindowsApps" / "OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0"
            pkg_v3 = root / "WindowsApps" / "OpenAI.Codex_26.1300.0.0_x64__2p2nqsd0c76g0"
            old_bin = pkg_old / "app" / "resources" / "codex.exe"
            new_bin = pkg_new / "app" / "resources" / "codex.exe"
            v3_bin = pkg_v3 / "app" / "resources" / "codex.exe"
            for b in (old_bin, new_bin, v3_bin):
                b.parent.mkdir(parents=True)

            base_env = _python_child_base_env(
                {
                    "HOME": str(user_home),
                    "USERPROFILE": str(user_home),
                    "APPDATA": str(appdata),
                    "AGENT_VOICE_INPUT_HOME": str(app_home),
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                    "OPENAI_API_KEY": "synthKeyStoreFailSync4421",
                    "PATH": "",
                }
            )
            base_env.pop("CODEX_BIN", None)
            old_abs = os.path.abspath(str(old_bin))
            new_abs = os.path.abspath(str(new_bin))
            v3_abs = os.path.abspath(str(v3_bin))
            orig_spawn_tree = _os_compat.spawn_process_tree

            def _spawn_cross_platform(argv: Any, *args: Any, **kwargs: Any) -> Any:
                if sys.platform == "win32":
                    return orig_spawn_tree(argv, *args, **kwargs)
                with mock.patch("agent_voice_input._os_compat.is_windows", return_value=False):
                    return orig_spawn_tree(argv, *args, **kwargs)

            for fail_mode in ("usage_limit", "auth_error"):
                with self.subTest(fail_mode=fail_mode):
                    old_bin.write_bytes(b"MZ-old")
                    new_bin.write_bytes(b"MZ-new")
                    v3_bin.write_bytes(b"MZ-v3")
                    cfg_path.write_text(json.dumps({"turn_mode": "ok", "plan_type": "plus"}), encoding="utf-8")
                    reg_packages: dict[str, tuple[Any, int] | BaseException] = {
                        "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0": (str(pkg_old), 1),
                    }
                    fake_reg, _ = self._make_fake_winreg(reg_packages)
                    cfg = Config(
                        asr=AsrConfig(provider="openai"),
                        refiner=RefinerConfig(provider="codex-cli", max_retries=0, include_git_status=False),
                    )
                    with (
                        mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                        mock.patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=True),
                        mock.patch("agent_voice_input._os_compat.harden_private_acl"),
                        mock.patch.dict(sys.modules, {"winreg": fake_reg}),
                        mock.patch.dict(os.environ, base_env, clear=True),
                        mock.patch.object(
                            refiner_codex_cli,
                            "resolve_codex_cli_status",
                            return_value={"state": "chatgpt", "bin": old_abs, "reason": ""},
                        ),
                        mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                        mock.patch(
                            "agent_voice_input.refiner_codex_cli._os_compat.spawn_process_tree",
                            side_effect=_spawn_cross_platform,
                        ),
                    ):
                        d = daemon_mod.VoiceInputDaemon(
                            cfg,
                            env=base_env,
                            runtime_dir=rt_dir / fail_mode,
                            platform=_StubPlatform(),
                        )
                        try:
                            assert isinstance(d.refiner, CodexCliRefiner)
                            # 1. Baseline refine succeeds on version A -> runtime & daemon hold old_abs
                            res0 = d.refiner.refine("升级前正常精修", session_key=f"pre-{fail_mode}")
                            self.assertEqual(res0.used_fallback, "")
                            st0 = d.handle_control({"cmd": "status"})
                            self.assertTrue(st0["pipeline"]["refiner"]["ready"])
                            self.assertEqual(st0["pipeline"]["refiner"]["codex_cli_bin"], old_abs)

                            # 2. Silent Store upgrade to B + first turn after handshake hits usage_limit / auth_error
                            old_bin.unlink()
                            reg_packages.clear()
                            reg_packages["OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0"] = (str(pkg_new), 1)
                            cfg_path.write_text(
                                json.dumps({"turn_mode": fail_mode, "plan_type": "plus"}),
                                encoding="utf-8",
                            )

                            res1 = d.refiner.refine("升级后首轮失败", session_key=f"post-{fail_mode}")
                            self.assertEqual(res1.used_fallback, "asr_draft")
                            rt1 = d.refiner.runtime_status()
                            self.assertIsNotNone(rt1)
                            assert rt1 is not None
                            self.assertFalse(rt1.ready)
                            self.assertEqual(rt1.status_category, fail_mode)
                            self.assertEqual(rt1.codex_bin, new_abs)

                            st1 = d.handle_control({"cmd": "status"})
                            ref1 = st1["pipeline"]["refiner"]
                            self.assertFalse(ref1["ready"])
                            self.assertEqual(ref1["status_category"], fail_mode)
                            self.assertEqual(ref1["codex_cli_bin"], new_abs)
                            if fail_mode == "usage_limit":
                                self.assertEqual(ref1.get("plan_type"), "plus")

                                # 3. Handshake while in usage_limit refreshes codex_cli_bin to v3 WITHOUT clearing usage_limit
                                new_bin.unlink()
                                reg_packages.clear()
                                reg_packages["OpenAI.Codex_26.1300.0.0_x64__2p2nqsd0c76g0"] = (str(pkg_v3), 1)
                                ul_mid_snaps: list[refiner_codex_cli.CodexRuntimeStatus] = []
                                orig_listener = d.refiner._runtime_status_listener

                                def _spy_ul_listener(snap: refiner_codex_cli.CodexRuntimeStatus) -> None:
                                    ul_mid_snaps.append(snap)
                                    if orig_listener is not None:
                                        orig_listener(snap)

                                d.refiner.set_runtime_status_listener(_spy_ul_listener)
                                try:
                                    res2 = d.refiner.refine("限额中再次升级", session_key=f"post-v3-{fail_mode}")
                                finally:
                                    d.refiner.set_runtime_status_listener(orig_listener)
                                self.assertEqual(res2.used_fallback, "asr_draft")
                                self.assertTrue(
                                    any(s.codex_bin == v3_abs for s in ul_mid_snaps),
                                    f"expected handshake listener sync to v3_abs, got {ul_mid_snaps!r}",
                                )
                                for mid in ul_mid_snaps:
                                    self.assertFalse(mid.ready)
                                    self.assertEqual(mid.status_category, "usage_limit")
                                st2 = d.handle_control({"cmd": "status"})
                                ref2 = st2["pipeline"]["refiner"]
                                self.assertFalse(ref2["ready"])
                                self.assertEqual(ref2["status_category"], "usage_limit")
                                self.assertEqual(ref2["codex_cli_bin"], v3_abs)

                                # 4. Stale expected_missing_seq blocks old handshake updates both during missing_cli and after recovery
                                v3_bin.unlink()
                                res3 = d.refiner.refine("彻底卸载", session_key=f"gone-{fail_mode}")
                                self.assertEqual(res3.used_fallback, "asr_draft")
                                self.assertFalse(
                                    d.refiner._update_runtime_plan_type(
                                        "plus",
                                        codex_bin=v3_abs,
                                        expected_missing_seq=0,
                                        notify_listener=True,
                                    )
                                )
                                st3 = d.handle_control({"cmd": "status"})
                                ref3 = st3["pipeline"]["refiner"]
                                self.assertEqual(ref3["codex_cli_state"], "missing_cli")
                                self.assertNotIn("codex_cli_bin", ref3)

                                # Restore v3 and recover to ready=True; late stale expected_missing_seq=0 must still be rejected
                                v3_bin.write_bytes(b"MZ-v3-restored")
                                cfg_path.write_text(
                                    json.dumps({"turn_mode": "ok", "plan_type": "plus"}),
                                    encoding="utf-8",
                                )
                                res4 = d.refiner.refine("恢复后成功", session_key=f"rec-v3-{fail_mode}")
                                self.assertEqual(res4.used_fallback, "")
                                self.assertFalse(
                                    d.refiner._update_runtime_plan_type(
                                        "pro",
                                        codex_bin=old_abs,
                                        expected_missing_seq=0,
                                        notify_listener=True,
                                    )
                                )
                                self.assertFalse(
                                    d.refiner._sync_verified_codex_bin(
                                        old_abs,
                                        expected_missing_seq=0,
                                        notify_listener=True,
                                    )
                                )
                                rt4 = d.refiner.runtime_status()
                                assert rt4 is not None
                                self.assertTrue(rt4.ready)
                                self.assertEqual(rt4.plan_type, "plus")
                                self.assertEqual(rt4.codex_bin, v3_abs)
                                st4 = d.handle_control({"cmd": "status"})
                                self.assertEqual(st4["pipeline"]["refiner"]["codex_cli_bin"], v3_abs)
                                self.assertEqual(st4["pipeline"]["refiner"].get("plan_type"), "plus")
                        finally:
                            d.close()

            # Hermetic CLI env (without PATH key) never accesses Windows Store registry even under is_windows()=True
            iso_env = {"HOME": str(user_home), "AGENT_VOICE_INPUT_HOME": str(app_home)}
            fake_reg_guard, open_calls = self._make_fake_winreg({})
            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch.dict(sys.modules, {"winreg": fake_reg_guard}),
                mock.patch.dict(os.environ, iso_env, clear=True),
            ):
                snap_iso = resolve_pipeline_snapshot(Config(), env=dict(os.environ))
            self.assertEqual(open_calls, [])
            self.assertIsNotNone(snap_iso.codex_cli_status)
            assert snap_iso.codex_cli_status is not None
            self.assertEqual(snap_iso.codex_cli_status["state"], "skipped")

    def test_codex_cli_store_silent_upgrade_post_handshake_config_error_and_transient_syncs_bin(self) -> None:
        class _StubPlatform:
            def is_shim_ok(self) -> bool:
                return True

            def start_hotkey_listener(self, *_a: object, **_kw: object) -> None:
                return None

            def close(self, **_kw: object) -> None:
                return None

        with tempfile.TemporaryDirectory(prefix="avi-store-r3-sync-") as td:
            root = Path(td)
            fake_script = root / "fake_codex.py"
            fake_script.write_text(_FAKE_CODEX_PY, encoding="utf-8")
            cfg_path = root / "cfg.json"
            log_path = root / "log.jsonl"
            argv_stub = [sys.executable, "-I", "-X", "utf8", str(fake_script), str(cfg_path), str(log_path)]

            user_home = root / "home"
            appdata = root / "appdata"
            app_home = root / "app_home"
            rt_dir = root / "rt"
            for d_path in (user_home, appdata, app_home, rt_dir):
                d_path.mkdir(parents=True, exist_ok=True)

            pkg_old = root / "WindowsApps" / "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0"
            pkg_new = root / "WindowsApps" / "OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0"
            old_bin = pkg_old / "app" / "resources" / "codex.exe"
            new_bin = pkg_new / "app" / "resources" / "codex.exe"
            for b in (old_bin, new_bin):
                b.parent.mkdir(parents=True)

            base_env = _python_child_base_env(
                {
                    "HOME": str(user_home),
                    "USERPROFILE": str(user_home),
                    "APPDATA": str(appdata),
                    "AGENT_VOICE_INPUT_HOME": str(app_home),
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                    "OPENAI_API_KEY": "synthKeyStoreR3Sync7719",
                    "PATH": "",
                }
            )
            base_env.pop("CODEX_BIN", None)
            old_abs = os.path.abspath(str(old_bin))
            new_abs = os.path.abspath(str(new_bin))
            orig_spawn_tree = _os_compat.spawn_process_tree

            def _spawn_cross_platform(argv: Any, *args: Any, **kwargs: Any) -> Any:
                if sys.platform == "win32":
                    return orig_spawn_tree(argv, *args, **kwargs)
                with mock.patch("agent_voice_input._os_compat.is_windows", return_value=False):
                    return orig_spawn_tree(argv, *args, **kwargs)

            # 1. Post-handshake model/list config_error preserves upgraded B; pre-handshake bad shim clears codex_cli_bin
            old_bin.write_bytes(b"MZ-old")
            new_bin.write_bytes(b"MZ-new")
            cfg_path.write_text(json.dumps({"turn_mode": "ok", "plan_type": "plus"}), encoding="utf-8")
            reg_packages: dict[str, tuple[Any, int] | BaseException] = {
                "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0": (str(pkg_old), 1),
            }
            fake_reg, _ = self._make_fake_winreg(reg_packages)
            cfg = Config(
                asr=AsrConfig(provider="openai"),
                refiner=RefinerConfig(provider="codex-cli", max_retries=0, include_git_status=False),
            )
            with (
                mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                mock.patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=True),
                mock.patch("agent_voice_input._os_compat.harden_private_acl"),
                mock.patch.dict(sys.modules, {"winreg": fake_reg}),
                mock.patch.dict(os.environ, base_env, clear=True),
                mock.patch.object(
                    refiner_codex_cli,
                    "resolve_codex_cli_status",
                    return_value={"state": "chatgpt", "bin": old_abs, "reason": ""},
                ),
                mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub) as m_resolve,
                mock.patch(
                    "agent_voice_input.refiner_codex_cli._os_compat.spawn_process_tree",
                    side_effect=_spawn_cross_platform,
                ),
            ):
                d = daemon_mod.VoiceInputDaemon(
                    cfg,
                    env=base_env,
                    runtime_dir=rt_dir / "cfg-err",
                    platform=_StubPlatform(),
                )
                try:
                    assert isinstance(d.refiner, CodexCliRefiner)
                    res0 = d.refiner.refine("升级前正常", session_key="cfg-pre")
                    self.assertEqual(res0.used_fallback, "")
                    self.assertEqual(d.handle_control({"cmd": "status"})["pipeline"]["refiner"]["codex_cli_bin"], old_abs)

                    # Silent upgrade to B whose model/list no longer offers default models -> post-handshake config_error
                    old_bin.unlink()
                    reg_packages.clear()
                    reg_packages["OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0"] = (str(pkg_new), 1)
                    cfg_path.write_text(
                        json.dumps(
                            {
                                "turn_mode": "ok",
                                "plan_type": "plus",
                                "models": [
                                    {
                                        "id": "gpt-other-incompatible",
                                        "model": "gpt-other-incompatible",
                                        "defaultReasoningEffort": "low",
                                        "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
                                    }
                                ],
                            }
                        ),
                        encoding="utf-8",
                    )
                    res_cfg = d.refiner.refine("升级后模型不兼容", session_key="cfg-post-b")
                    self.assertEqual(res_cfg.used_fallback, "asr_draft")
                    rt_cfg = d.refiner.runtime_status()
                    assert rt_cfg is not None
                    self.assertFalse(rt_cfg.ready)
                    self.assertEqual(rt_cfg.state, "error")
                    self.assertEqual(rt_cfg.status_category, "config_error")
                    self.assertEqual(rt_cfg.codex_bin, new_abs)
                    st_cfg = d.handle_control({"cmd": "status"})
                    ref_cfg = st_cfg["pipeline"]["refiner"]
                    self.assertFalse(ref_cfg["ready"])
                    self.assertEqual(ref_cfg["codex_cli_state"], "error")
                    self.assertEqual(ref_cfg["status_category"], "config_error")
                    self.assertEqual(ref_cfg["codex_cli_bin"], new_abs)

                    # Pre-handshake bad shim config_error clears stale codex_cli_bin
                    m_resolve.side_effect = ValueError("unsafe Windows CLI path (BatBadBut)")
                    res_bad_shim = d.refiner.refine("握手前坏shim", session_key="cfg-bad-shim")
                    self.assertEqual(res_bad_shim.used_fallback, "asr_draft")
                    rt_bad = d.refiner.runtime_status()
                    assert rt_bad is not None
                    self.assertFalse(rt_bad.ready)
                    self.assertEqual(rt_bad.status_category, "config_error")
                    self.assertEqual(rt_bad.codex_bin, "")
                    st_bad = d.handle_control({"cmd": "status"})
                    ref_bad = st_bad["pipeline"]["refiner"]
                    self.assertFalse(ref_bad["ready"])
                    self.assertEqual(ref_bad["status_category"], "config_error")
                    self.assertNotIn("codex_cli_bin", ref_bad)
                finally:
                    d.close()

            # 2. Initial auth_error on A OR startup-only snapshot on A -> upgrade to B -> transient 503 / tool sentinel
            for init_kind in ("auth_error", "startup_only"):
                for transient_mode in ("transient_503", "tool"):
                    with self.subTest(init_kind=init_kind, transient_mode=transient_mode):
                        old_bin.write_bytes(b"MZ-old")
                        new_bin.write_bytes(b"MZ-new")
                        cfg_path.write_text(
                            json.dumps(
                                {
                                    "turn_mode": "auth_error" if init_kind == "auth_error" else "ok",
                                    "plan_type": "plus",
                                }
                            ),
                            encoding="utf-8",
                        )
                        reg_packages = {
                            "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0": (str(pkg_old), 1),
                        }
                        fake_reg_t, _ = self._make_fake_winreg(reg_packages)
                        with (
                            mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                            mock.patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=True),
                            mock.patch("agent_voice_input._os_compat.harden_private_acl"),
                            mock.patch.dict(sys.modules, {"winreg": fake_reg_t}),
                            mock.patch.dict(os.environ, base_env, clear=True),
                            mock.patch.object(
                                refiner_codex_cli,
                                "resolve_codex_cli_status",
                                return_value={"state": "chatgpt", "bin": old_abs, "reason": ""},
                            ),
                            mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                            mock.patch(
                                "agent_voice_input.refiner_codex_cli._os_compat.spawn_process_tree",
                                side_effect=_spawn_cross_platform,
                            ),
                        ):
                            d = daemon_mod.VoiceInputDaemon(
                                cfg,
                                env=base_env,
                                runtime_dir=rt_dir / f"{init_kind}-{transient_mode}",
                                platform=_StubPlatform(),
                            )
                            try:
                                assert isinstance(d.refiner, CodexCliRefiner)
                                if init_kind == "auth_error":
                                    r_auth = d.refiner.refine("版本A认证失败", session_key=f"pre-auth-{transient_mode}")
                                    self.assertEqual(r_auth.used_fallback, "asr_draft")
                                    rt_pre = d.refiner.runtime_status()
                                    assert rt_pre is not None
                                    self.assertFalse(rt_pre.ready)
                                    self.assertEqual(rt_pre.status_category, "auth_error")
                                    self.assertEqual(rt_pre.codex_bin, old_abs)
                                    self.assertEqual(
                                        d.handle_control({"cmd": "status"})["pipeline"]["refiner"]["codex_cli_bin"],
                                        old_abs,
                                    )
                                else:
                                    # Startup snapshot only: runtime_status() is None, daemon holds old_abs
                                    self.assertIsNone(d.refiner.runtime_status())
                                    self.assertEqual(
                                        d.handle_control({"cmd": "status"})["pipeline"]["refiner"]["codex_cli_bin"],
                                        old_abs,
                                    )

                                # Silent Store upgrade to B + first turn after handshake hits transient 503 or tool sentinel
                                old_bin.unlink()
                                reg_packages.clear()
                                reg_packages["OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0"] = (str(pkg_new), 1)
                                cfg_path.write_text(
                                    json.dumps({"turn_mode": transient_mode, "plan_type": "plus"}),
                                    encoding="utf-8",
                                )

                                seen_snaps: list[refiner_codex_cli.CodexRuntimeStatus] = []
                                orig_l = d.refiner._runtime_status_listener

                                def _spy_l(snap: refiner_codex_cli.CodexRuntimeStatus) -> None:
                                    seen_snaps.append(snap)
                                    if orig_l is not None:
                                        orig_l(snap)

                                d.refiner.set_runtime_status_listener(_spy_l)
                                try:
                                    r_tr = d.refiner.refine("升级B首轮瞬态失败", session_key=f"post-{init_kind}-{transient_mode}")
                                finally:
                                    d.refiner.set_runtime_status_listener(orig_l)

                                self.assertEqual(r_tr.used_fallback, "asr_draft")
                                rt_post = d.refiner.runtime_status()
                                self.assertIsNotNone(rt_post)
                                assert rt_post is not None
                                self.assertEqual(rt_post.codex_bin, new_abs)
                                st_post = d.handle_control({"cmd": "status"})
                                ref_post = st_post["pipeline"]["refiner"]
                                self.assertEqual(ref_post["codex_cli_bin"], new_abs)
                                self.assertNotIn(old_abs, ref_post.get("reason", ""))
                                if init_kind == "auth_error":
                                    self.assertFalse(rt_post.ready)
                                    self.assertEqual(rt_post.status_category, "auth_error")
                                    self.assertEqual(rt_post.plan_type, "")
                                    self.assertFalse(ref_post["ready"])
                                    self.assertEqual(ref_post["status_category"], "auth_error")
                                    self.assertTrue(any(s.codex_bin == new_abs for s in seen_snaps))
                                    for s in seen_snaps:
                                        self.assertFalse(s.ready)
                                        self.assertEqual(s.status_category, "auth_error")
                                else:
                                    self.assertTrue(rt_post.ready)
                                    self.assertEqual(rt_post.state, "chatgpt")
                                    self.assertEqual(rt_post.plan_type, "plus")
                                    self.assertTrue(ref_post["ready"])
                                    self.assertEqual(ref_post["codex_cli_state"], "chatgpt")
                            finally:
                                d.close()

            # 3. Startup FileNotFoundError on A -> missing_cli -> upgrade to B -> first turn hits 503 / tool sentinel
            #    must report codex_cli_bin=B and never leak stale path A into reason or summary.
            for transient_mode in ("transient_503", "tool"):
                with self.subTest(init_kind="startup_missing_cli", transient_mode=transient_mode):
                    old_bin.write_bytes(b"MZ-old")
                    new_bin.write_bytes(b"MZ-new")
                    cfg_path.write_text(
                        json.dumps({"turn_mode": "ok", "plan_type": "plus"}),
                        encoding="utf-8",
                    )
                    reg_packages = {
                        "OpenAI.Codex_26.1000.0.0_x64__2p2nqsd0c76g0": (str(pkg_old), 1),
                    }
                    fake_reg_m, _ = self._make_fake_winreg(reg_packages)
                    fail_old_spawn = [False]

                    def _spawn_with_missing_race(argv: Any, *args: Any, **kwargs: Any) -> Any:
                        if fail_old_spawn[0]:
                            fail_old_spawn[0] = False
                            old_bin.unlink(missing_ok=True)
                            raise FileNotFoundError(old_abs)
                        return _spawn_cross_platform(argv, *args, **kwargs)

                    with (
                        mock.patch("agent_voice_input._os_compat.is_windows", return_value=True),
                        mock.patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=True),
                        mock.patch("agent_voice_input._os_compat.harden_private_acl"),
                        mock.patch.dict(sys.modules, {"winreg": fake_reg_m}),
                        mock.patch.dict(os.environ, base_env, clear=True),
                        mock.patch.object(
                            refiner_codex_cli,
                            "resolve_codex_cli_status",
                            return_value={"state": "chatgpt", "bin": old_abs, "reason": ""},
                        ),
                        mock.patch("agent_voice_input.local_cli.resolve_local_cli_command", return_value=argv_stub),
                        mock.patch(
                            "agent_voice_input.refiner_codex_cli._os_compat.spawn_process_tree",
                            side_effect=_spawn_with_missing_race,
                        ),
                    ):
                        d = daemon_mod.VoiceInputDaemon(
                            cfg,
                            env=base_env,
                            runtime_dir=rt_dir / f"startup-missing-{transient_mode}",
                            platform=_StubPlatform(),
                        )
                        try:
                            assert isinstance(d.refiner, CodexCliRefiner)
                            # Baseline refine succeeds on version A
                            r_ok = d.refiner.refine("版本A正常精修", session_key=f"pre-miss-{transient_mode}")
                            self.assertEqual(r_ok.used_fallback, "")
                            self.assertEqual(
                                d.handle_control({"cmd": "status"})["pipeline"]["refiner"]["codex_cli_bin"],
                                old_abs,
                            )

                            # Worker on A exits; next refine discovers A, then A vanishes during spawn while B is not yet ready
                            assert d.refiner._worker is not None
                            d.refiner._worker.stop(fast=True)
                            fail_old_spawn[0] = True
                            r_miss = d.refiner.refine("版本A启动消失", session_key=f"miss-{transient_mode}")
                            self.assertEqual(r_miss.used_fallback, "asr_draft")
                            self.assertIn("not found", r_miss.warning)
                            rt_miss = d.refiner.runtime_status()
                            self.assertIsNotNone(rt_miss)
                            assert rt_miss is not None
                            self.assertFalse(rt_miss.ready)
                            self.assertEqual(rt_miss.state, "missing_cli")
                            self.assertEqual(rt_miss.status_category, "missing_cli")
                            self.assertEqual(rt_miss.codex_bin, "")
                            self.assertNotIn(old_abs, rt_miss.reason)
                            st_miss = d.handle_control({"cmd": "status"})
                            ref_miss = st_miss["pipeline"]["refiner"]
                            self.assertFalse(ref_miss["ready"])
                            self.assertEqual(ref_miss["codex_cli_state"], "missing_cli")
                            self.assertEqual(ref_miss["status_category"], "missing_cli")
                            self.assertNotIn("codex_cli_bin", ref_miss)
                            self.assertNotIn(old_abs, ref_miss.get("reason", ""))
                            self.assertNotIn(old_abs, st_miss["pipeline"].get("summary", ""))

                            # Upgrade to B completes handshake, then first turn hits 503 / tool sentinel
                            reg_packages.clear()
                            reg_packages["OpenAI.Codex_26.1218.5643.0_x64__2p2nqsd0c76g0"] = (str(pkg_new), 1)
                            cfg_path.write_text(
                                json.dumps({"turn_mode": transient_mode, "plan_type": "plus"}),
                                encoding="utf-8",
                            )
                            seen_snaps: list[refiner_codex_cli.CodexRuntimeStatus] = []
                            orig_l = d.refiner._runtime_status_listener

                            def _spy_m(snap: refiner_codex_cli.CodexRuntimeStatus) -> None:
                                seen_snaps.append(snap)
                                if orig_l is not None:
                                    orig_l(snap)

                            d.refiner.set_runtime_status_listener(_spy_m)
                            try:
                                r_tr = d.refiner.refine(
                                    "升级B首轮瞬态失败",
                                    session_key=f"post-miss-{transient_mode}",
                                )
                            finally:
                                d.refiner.set_runtime_status_listener(orig_l)

                            self.assertEqual(r_tr.used_fallback, "asr_draft")
                            rt_post = d.refiner.runtime_status()
                            self.assertIsNotNone(rt_post)
                            assert rt_post is not None
                            self.assertFalse(rt_post.ready)
                            self.assertEqual(rt_post.state, "missing_cli")
                            self.assertEqual(rt_post.status_category, "missing_cli")
                            self.assertEqual(rt_post.codex_bin, new_abs)
                            self.assertNotIn(old_abs, rt_post.reason)
                            self.assertEqual(rt_post.reason, "codex CLI not found during worker startup")

                            st_post = d.handle_control({"cmd": "status"})
                            ref_post = st_post["pipeline"]["refiner"]
                            self.assertFalse(ref_post["ready"])
                            self.assertEqual(ref_post["codex_cli_state"], "missing_cli")
                            self.assertEqual(ref_post["status_category"], "missing_cli")
                            self.assertEqual(ref_post["codex_cli_bin"], new_abs)
                            self.assertNotIn(old_abs, ref_post.get("reason", ""))
                            self.assertNotIn(old_abs, st_post["pipeline"].get("summary", ""))

                            self.assertTrue(any(s.codex_bin == new_abs for s in seen_snaps))
                            for s in seen_snaps:
                                self.assertFalse(s.ready)
                                self.assertEqual(s.status_category, "missing_cli")
                                self.assertNotIn(old_abs, s.reason)
                        finally:
                            d.close()

    def test_install_ps1_uv_update_shell_full_path_and_ascii_contract(self) -> None:
        raw = (REPO_ROOT / "install.ps1").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "install.ps1 must not have a UTF-8 BOM")
        self.assertTrue(all(b < 128 for b in raw), "install.ps1 must stay pure 7-bit ASCII")
        text = raw.decode("ascii")
        self.assertNotIn('Persist user PATH (no UAC): uv tool update-shell', text)
        self.assertNotIn('(e.g. run: uv tool update-shell)', text)
        self.assertNotIn("""'& "' + $uvBin + '"'""", text)
        self.assertNotIn("""'& "' + $aviBin + '"'""", text)
        self.assertNotIn("""Session PATH: `$env:PATH = '" + $binDir + ";'""", text)
        self.assertIn("function Quote-PsLiteral([string]$Value)", text)
        self.assertIn('"& " + (Quote-PsLiteral $aviBin)', text)
        self.assertIn('"& " + (Quote-PsLiteral $uvBin)', text)
        self.assertIn('$uvInSessionPath = $null -ne (Get-Command uv -ErrorAction SilentlyContinue)', text)
        self.assertIn(r'''& "$env:USERPROFILE\.local\bin\uv.exe"''', text)
        self.assertIn('$uvUpdateShellCmd = $uvRunCmd + " tool update-shell"', text)
        self.assertIn(
            'Write-Host ("  Session PATH: `$env:PATH = " + (Quote-PsLiteral ($binDir + ";")) + " + `$env:PATH")',
            text,
        )
        self.assertIn('Write-Host ("  Persist user PATH (no UAC): " + $uvUpdateShellCmd)', text)
        self.assertIn('Add " + $binDir + " to your user PATH and open a new terminal', text)

        # Verify Quote-PsLiteral behavior on paths with spaces, $, backticks, and single quotes
        text_lf = text.replace("\r\n", "\n")
        q_start = text_lf.index("function Quote-PsLiteral([string]$Value)")
        q_end = text_lf.index("\n}\n", q_start) + 3
        quote_fn_src = text_lf[q_start:q_end]
        tricky_paths = (
            r"C:\Program Files\Dev Tools\uv.exe",
            r"C:\Tools\$Dev\uv.exe",
            r"C:\Users\O'Brien\`Tools\$Bin\agent-voice-input.exe",
            r"C:\Users\O'Brien\$Dev\`bin",
        )
        # Pure-Python contract check matching PowerShell single-quoted literal escaping
        for sample in tricky_paths:
            expected_lit = "'" + sample.replace("'", "''") + "'"
            self.assertTrue(expected_lit.startswith("'") and expected_lit.endswith("'"))
            self.assertEqual(expected_lit[1:-1].replace("''", "'"), sample)

        # Execute real PowerShell AST + evaluation verification whenever PowerShell is installed
        ps_exe = shutil.which("pwsh") or shutil.which("powershell.exe")
        if ps_exe:
            ps_check = quote_fn_src + r"""
$samples = @(
    'C:\Program Files\Dev Tools\uv.exe',
    'C:\Tools\$Dev\uv.exe',
    'C:\Users\O''Brien\`Tools\$Bin\agent-voice-input.exe',
    'C:\Users\O''Brien\$Dev\`bin'
)
$Dev = 'EXPANDED_BUG'
$Bin = 'EXPANDED_BUG'
foreach ($s in $samples) {
    $q = Quote-PsLiteral $s
    $cmds = @(
        ('& ' + $q + ' tool update-shell'),
        ('& ' + $q + ' init'),
        ('$env:PATH = ' + (Quote-PsLiteral ($s + ';')) + ' + $env:PATH')
    )
    foreach ($c in $cmds) {
        $tokens = $null
        $errors = $null
        [void][System.Management.Automation.Language.Parser]::ParseInput($c, [ref]$tokens, [ref]$errors)
        if ($errors.Count -gt 0) {
            throw ("PowerShell parse error for: " + $c + " -> " + $errors[0].Message)
        }
    }
    $evalPath = Invoke-Expression $q
    if ($evalPath -cne $s) {
        throw ("Literal mismatch: expected=[" + $s + "] got=[" + $evalPath + "]")
    }
    $evalPrefix = Invoke-Expression (Quote-PsLiteral ($s + ';'))
    if ($evalPrefix -cne ($s + ';')) {
        throw ("Session PATH prefix mismatch: expected=[" + $s + ";] got=[" + $evalPrefix + "]")
    }
}
Write-Output "PS_LITERAL_OK"
"""
            ps_env = {
                **os.environ,
                "POWERSHELL_UPDATECHECK": "Off",
                "POWERSHELL_TELEMETRY_OPTOUT": "1",
                "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
                "DOTNET_NOLOGO": "1",
            }
            proc = subprocess.run(
                [ps_exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", ps_check],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=ps_env,
                timeout=60,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
            self.assertIn("PS_LITERAL_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
