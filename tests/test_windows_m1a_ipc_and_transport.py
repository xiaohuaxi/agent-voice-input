"""Offline unit tests for M1-A: Win32 private ACLs, Windows loopback TCP ControlServer, and ReverseTcpShimTransport."""
from __future__ import annotations

import ctypes
import errno
import io
import json
import os
from pathlib import Path
import socket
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
PKG_DIR = SRC_ROOT / "agent_voice_input"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _entry, _os_compat, _shim_transport, control_ipc  # noqa: E402
from agent_voice_input.cancel import CancelToken  # noqa: E402
from agent_voice_input.config import Config, ConfigError, ensure_app_dir, ensure_secure_dir  # noqa: E402
from agent_voice_input.daemon import VoiceInputDaemon  # noqa: E402
from agent_voice_input.platform_common import (  # noqa: E402
    JsonlShimMixin,
    PasteOutcome,
    _ShimWriter,
    _write_line_to_pipe,
)


def _make_tcp_socketpair() -> tuple[socket.socket, socket.socket]:
    """Create a connected loopback AF_INET TCP socket pair (cross-platform, works on Windows)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            cli.connect(("127.0.0.1", port))
            peer, _ = srv.accept()
            return cli, peer
        except BaseException:
            cli.close()
            raise
    finally:
        srv.close()


def _make_fake_win32_security_api(
    *,
    user_sid: str = "S-1-5-21-1000-2000-3000-1001",
    owner_sid: str | None = "S-1-5-32-544",
    path_owner_sid: str = "S-1-5-21-1000-2000-3000-1001",
    open_token_ok: int = 1,
    get_named_rc: int = 0,
    set_named_rc: int = 0,
    conv_sd_ok: int = 1,
    dacl_present: int = 1,
) -> tuple[_os_compat._Win32SecurityApi, dict[str, Any]]:
    """Build a deterministic in-memory fake ``_Win32SecurityApi`` tracking SDDL, flags, and handle/memory frees."""
    state: dict[str, Any] = {
        "last_err": 0,
        "closed_handles": [],
        "freed_ptrs": [],
        "sddls": [],
        "set_calls": [],
        "sid_ptrs": {0x1111: user_sid, 0x2222: owner_sid or "", 0x3333: path_owner_sid},
        "str_ptrs": {},
        "next_ptr": 0x5000,
    }
    ptr_size = ctypes.sizeof(ctypes.c_void_p)

    def _alloc_ptr(val: str = "") -> int:
        p = state["next_ptr"]
        state["next_ptr"] += 0x10
        if val:
            state["str_ptrs"][p] = val
        return p

    def _open_process_token(_proc: int, _access: int, out_h: Any) -> int:
        if not open_token_ok:
            state["last_err"] = 5
            return 0
        ctypes.cast(out_h, ctypes.POINTER(ctypes.c_void_p)).contents.value = 0x7001
        return 1

    def _get_token_info(_tok: int, info_class: int, buf: Any, size: int, out_len: Any) -> int:
        needed = ptr_size * 2
        ctypes.cast(out_len, ctypes.POINTER(ctypes.c_uint32)).contents.value = needed
        if buf is None or size < needed:
            state["last_err"] = _os_compat._ERROR_INSUFFICIENT_BUFFER
            return 0
        sid_ptr = 0x1111 if info_class == _os_compat._TOKEN_USER else (0x2222 if owner_sid else 0)
        ctypes.c_void_p.from_buffer(buf).value = sid_ptr
        return 1

    def _conv_sid_to_str(sid_ptr: int, out_str_ptr: Any) -> int:
        sid_val = state["sid_ptrs"].get(sid_ptr, "")
        if not sid_val:
            state["last_err"] = 87
            return 0
        p = _alloc_ptr(sid_val)
        ctypes.cast(out_str_ptr, ctypes.POINTER(ctypes.c_void_p)).contents.value = p
        return 1

    def _conv_str_sd(sddl: str, _rev: int, out_sd: Any, _out_sz: Any) -> int:
        state["sddls"].append(sddl)
        if not conv_sd_ok:
            state["last_err"] = 1336
            return 0
        p = _alloc_ptr()
        ctypes.cast(out_sd, ctypes.POINTER(ctypes.c_void_p)).contents.value = p
        return 1

    def _get_sd_dacl(_sd: int, out_present: Any, out_dacl: Any, _out_def: Any) -> int:
        ctypes.cast(out_present, ctypes.POINTER(ctypes.c_int)).contents.value = dacl_present
        ctypes.cast(out_dacl, ctypes.POINTER(ctypes.c_void_p)).contents.value = 0x9001 if dacl_present else 0
        return 1

    def _get_named_sec(
        _path: str, _obj_type: int, _sec_info: int, out_owner: Any, _g: Any, _d: Any, _s: Any, out_sd: Any
    ) -> int:
        if get_named_rc != 0:
            return get_named_rc
        ctypes.cast(out_owner, ctypes.POINTER(ctypes.c_void_p)).contents.value = 0x3333
        ctypes.cast(out_sd, ctypes.POINTER(ctypes.c_void_p)).contents.value = _alloc_ptr()
        return 0

    def _set_named_sec(
        path: str, obj_type: int, sec_info: int, _o: Any, _g: Any, dacl: Any, _s: Any
    ) -> int:
        state["set_calls"].append((path, obj_type, sec_info, dacl))
        return set_named_rc

    api = _os_compat._Win32SecurityApi(
        get_current_process=lambda: 0xFFFF,
        open_process_token=_open_process_token,
        get_token_information=_get_token_info,
        convert_sid_to_string_sid=_conv_sid_to_str,
        convert_string_sd_to_sd=_conv_str_sd,
        get_sd_dacl=_get_sd_dacl,
        get_named_security_info=_get_named_sec,
        set_named_security_info=_set_named_sec,
        close_handle=lambda h: state["closed_handles"].append(h) or 1,
        local_free=lambda p: state["freed_ptrs"].append(p) or 0,
        get_last_error=lambda: state["last_err"],
        set_last_error=lambda v: state.__setitem__("last_err", v),
        c_int=ctypes.c_int,
        c_uint32=ctypes.c_uint32,
        c_void_p=ctypes.c_void_p,
        create_string_buffer=ctypes.create_string_buffer,
        sizeof=ctypes.sizeof,
        byref=ctypes.byref,
        wstring_at=lambda p: state["str_ptrs"][p],
    )
    return api, state


class TestWin32PrivateAclAndDirVerification(unittest.TestCase):
    """Minimal Win32 owner verification, fixed SDDL hardening, and config.py dir convergence."""

    def test_owner_sid_and_sddl_hardening_mocked_windows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m1a-acl-") as td:
            root = Path(td)
            priv_dir = root / "rt"
            priv_dir.mkdir()
            priv_file = priv_dir / "control.json"
            priv_file.write_text("{}", encoding="utf-8")

            api, st = _make_fake_win32_security_api()
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api),
            ):
                # 1. TokenUser and TokenOwner both match; path=None returns True with documented fallback
                self.assertTrue(_os_compat.is_owned_by_current_user(os.lstat(priv_dir), path=priv_dir))
                self.assertTrue(_os_compat.is_owned_by_current_user(os.lstat(priv_dir)))
                self.assertEqual(len(st["closed_handles"]), 1)
                self.assertGreaterEqual(len(st["freed_ptrs"]), 4)

                # 2. Directory SDDL includes OICI; file SDDL omits OICI; both set PROTECTED_DACL
                _os_compat.harden_private_acl(priv_dir, is_dir=True)
                _os_compat.harden_private_acl(priv_file, is_dir=False)
                expected_uid = "S-1-5-21-1000-2000-3000-1001"
                self.assertEqual(
                    st["sddls"],
                    [
                        f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{expected_uid})",
                        f"D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{expected_uid})",
                    ],
                )
                expected_flags = (
                    _os_compat._DACL_SECURITY_INFORMATION
                    | _os_compat._PROTECTED_DACL_SECURITY_INFORMATION
                )
                self.assertEqual(st["set_calls"][0][2], expected_flags)
                self.assertEqual(st["set_calls"][1][2], expected_flags)

                # 3. chmod_private / mkdir_private route to harden_private_acl
                st["sddls"].clear()
                _os_compat.chmod_private(priv_file, 0o600)
                _os_compat.mkdir_private(root / "sub_priv", mode=0o700)
                self.assertEqual(len(st["sddls"]), 2)
                self.assertNotIn("OICI", st["sddls"][0])
                self.assertIn("OICI", st["sddls"][1])

                # 4. Elevated owner SID (TokenOwner = Administrators) also passes ownership check
                api_elev, _ = _make_fake_win32_security_api(path_owner_sid="s-1-5-32-544")
                with mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_elev):
                    self.assertTrue(_os_compat.is_owned_by_current_user(os.lstat(priv_dir), path=priv_dir))

                # 5. Foreign owner SID fails ownership check and verify_private_dir / mkdir_private / chmod_private
                # MUST reject with 0 calls to SetNamedSecurityInfoW (P1-3)
                api_foreign, st_f = _make_fake_win32_security_api(
                    path_owner_sid="S-1-5-21-9999-9999-9999-500"
                )
                with mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_foreign):
                    self.assertFalse(_os_compat.is_owned_by_current_user(os.lstat(priv_dir), path=priv_dir))
                    with self.assertRaises(PermissionError):
                        _os_compat.verify_private_dir(priv_dir, tighten=True)
                    with self.assertRaises(PermissionError):
                        _os_compat.mkdir_private(priv_dir, mode=0o700)
                    with self.assertRaises(PermissionError):
                        _os_compat.chmod_private(priv_file, 0o600)
                    with self.assertRaises(PermissionError):
                        _os_compat.chmod_private(priv_dir, 0o700, is_dir=True)
                self.assertEqual(st_f["set_calls"], [])

                # 6. Access denied on GetNamedSecurityInfoW fails closed (False); SetNamedSecurityInfoW raises PermissionError
                api_denied, st_d = _make_fake_win32_security_api(get_named_rc=5, set_named_rc=5)
                with mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_denied):
                    self.assertFalse(_os_compat.is_owned_by_current_user(os.lstat(priv_dir), path=priv_dir))
                    with self.assertRaises(PermissionError):
                        _os_compat.harden_private_acl(priv_dir, is_dir=True)
                self.assertTrue(st_d["freed_ptrs"], "SD must still be freed via LocalFree on error")

                # 7. Non-directory & reparse-link rejection in verify_private_dir / mkdir_private / chmod_private (0 ACL writes)
                with self.assertRaises(NotADirectoryError):
                    _os_compat.verify_private_dir(priv_file)
                st["set_calls"].clear()
                fake_junc = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003)
                with mock.patch.object(_os_compat.os, "lstat", return_value=fake_junc):
                    with self.assertRaises(OSError) as cm:
                        _os_compat.verify_private_dir(priv_dir)
                    self.assertEqual(cm.exception.errno, errno.ELOOP)
                    with self.assertRaises(OSError) as cm_mk:
                        _os_compat.mkdir_private(priv_dir, mode=0o700)
                    self.assertEqual(cm_mk.exception.errno, errno.ELOOP)
                    with self.assertRaises(OSError) as cm_ch:
                        _os_compat.chmod_private(priv_dir, 0o700, is_dir=True)
                    self.assertEqual(cm_ch.exception.errno, errno.ELOOP)
                self.assertEqual(st["set_calls"], [])

                # 8. OpenProcessToken / ConvertStringSD / GetSecurityDescriptorDacl failure paths raise OSError
                api_bad_tok, _ = _make_fake_win32_security_api(open_token_ok=0)
                with mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_bad_tok):
                    with self.assertRaises(OSError):
                        _os_compat.harden_private_acl(priv_dir, is_dir=True)
                api_bad_sd, _ = _make_fake_win32_security_api(conv_sd_ok=0)
                with mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_bad_sd):
                    with self.assertRaises(OSError):
                        _os_compat.harden_private_acl(priv_dir, is_dir=True)
                api_no_dacl, st_nd = _make_fake_win32_security_api(dacl_present=0)
                with mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_no_dacl):
                    with self.assertRaises(OSError):
                        _os_compat.harden_private_acl(priv_dir, is_dir=True)
                self.assertTrue(st_nd["freed_ptrs"])

        # POSIX no-op check
        with mock.patch.object(_os_compat, "is_windows", return_value=False):
            _os_compat.harden_private_acl(Path("/nonexistent-posix-noop"), is_dir=True)

    def test_config_ensure_secure_and_app_dir_converge_on_windows_primitives(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m1a-cfg-") as td:
            root = Path(td)
            api_ok, st_ok = _make_fake_win32_security_api()
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_ok),
            ):
                rt = ensure_secure_dir(root / "runtime")
                self.assertTrue(rt.is_dir())
                self.assertEqual(len(st_ok["set_calls"]), 1)

                app = ensure_app_dir(root / "nested" / ".agent-voice-input", create=True)
                self.assertTrue(app.is_dir())
                # Pre-existing dir verified without re-hardening
                prev_sets = len(st_ok["set_calls"])
                self.assertEqual(ensure_app_dir(app, create=True), app)
                self.assertEqual(len(st_ok["set_calls"]), prev_sets)

                # Reparse junction rejected by ensure_secure_dir
                fake_junc = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003)
                with mock.patch("agent_voice_input.config.os.lstat", return_value=fake_junc):
                    with self.assertRaises(ConfigError):
                        ensure_secure_dir(rt)

            # Foreign owner rejected as ConfigError by both ensure_secure_dir and ensure_app_dir
            api_bad, _ = _make_fake_win32_security_api(path_owner_sid="S-1-5-21-0-0-0-999")
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_bad),
            ):
                with self.assertRaises(ConfigError):
                    ensure_secure_dir(root / "runtime")
                with self.assertRaises(ConfigError):
                    ensure_app_dir(root / "nested" / ".agent-voice-input", create=True)

    @unittest.skipUnless(os.name == "nt", "Native Windows NTFS real ACL verification")
    def test_native_windows_real_ntfs_acl_and_owner(self) -> None:
        ps_script = (
            "$acl = Get-Acl -LiteralPath $env:AVI_ACL_PATH; "
            "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value; "
            "$rules = @($acl.Access | ForEach-Object { @{ "
            "sid = $_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value; "
            "rights = $_.FileSystemRights.ToString(); "
            "inherit = $_.InheritanceFlags.ToString(); "
            "type = $_.AccessControlType.ToString(); "
            "inherited = [bool]$_.IsInherited } }); "
            "@{ protected = [bool]$acl.AreAccessRulesProtected; me = $me; rules = $rules } "
            "| ConvertTo-Json -Depth 4 -Compress"
        )

        def _inspect_ntfs_acl(target: Path) -> dict[str, Any]:
            env = dict(os.environ)
            env["AVI_ACL_PATH"] = str(target)
            res = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=20.0,
                env=env,
                check=True,
            )
            data = json.loads(res.stdout)
            if isinstance(data.get("rules"), dict):
                data["rules"] = [data["rules"]]
            return data

        with tempfile.TemporaryDirectory(prefix="avi-m1a-ntfs-") as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            self.assertTrue(_os_compat.is_owned_by_current_user(os.lstat(rt), path=rt))
            # Idempotent re-hardening on directory and file succeeds cleanly
            _os_compat.harden_private_acl(rt, is_dir=True)
            dir_acl = _inspect_ntfs_acl(rt)
            self.assertTrue(dir_acl["protected"], "directory DACL must be protected")
            allowed_sids = {"S-1-5-18", "S-1-5-32-544", dir_acl["me"]}
            dir_sids = {r["sid"] for r in dir_acl["rules"]}
            self.assertIn(dir_acl["me"], dir_sids)
            self.assertTrue(dir_sids <= allowed_sids, f"unexpected dir ACE SIDs: {dir_sids}")
            for rule in dir_acl["rules"]:
                self.assertFalse(rule["inherited"])
                self.assertEqual(rule["type"], "Allow")
                self.assertIn("FullControl", rule["rights"])
                self.assertIn("ContainerInherit", rule["inherit"])
                self.assertIn("ObjectInherit", rule["inherit"])

            f = rt / "secret.json"
            f.write_text('{"ok":true}\n', encoding="utf-8")
            _os_compat.harden_private_acl(f, is_dir=False)
            self.assertTrue(_os_compat.is_owned_by_current_user(os.lstat(f), path=f))
            file_acl = _inspect_ntfs_acl(f)
            self.assertTrue(file_acl["protected"], "file DACL must be protected")
            file_sids = {r["sid"] for r in file_acl["rules"]}
            self.assertIn(file_acl["me"], file_sids)
            self.assertTrue(file_sids <= allowed_sids, f"unexpected file ACE SIDs: {file_sids}")
            for rule in file_acl["rules"]:
                self.assertFalse(rule["inherited"])
                self.assertEqual(rule["type"], "Allow")
                self.assertIn("FullControl", rule["rights"])
                self.assertEqual(rule["inherit"], "None")


class TestWindowsLoopbackControlServer(unittest.TestCase):
    """Windows loopback TCP ControlServer, auth enforcement, disconnect detection, and _entry fallback."""

    def _start_tcp_server_loop(
        self,
        rt: Path,
        handler: Any,
    ) -> tuple[control_ipc.ControlServer, threading.Event, threading.Thread, list[str]]:
        srv = control_ipc.ControlServer(rt, use_tcp=True)
        srv.start()
        stop_evt = threading.Event()
        auth_errors: list[str] = []

        def _loop() -> None:
            while not stop_evt.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    req = srv.read_request(conn)
                    resp = handler(req, conn)
                    if resp is not None:
                        control_ipc.send_control_reply(conn, resp)
                except control_ipc.ControlAuthError as exc:
                    auth_errors.append(str(exc))
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

        th = threading.Thread(target=_loop, name="test-tcp-ctrl", daemon=True)
        th.start()
        return srv, stop_evt, th, auth_errors

    def test_control_json_schema_auth_and_rejections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m1a-ctrl-") as td:
            rt = Path(td)
            seen_reqs: list[dict[str, Any]] = []

            def _handle(req: dict[str, Any], _conn: socket.socket) -> dict[str, Any]:
                seen_reqs.append(dict(req))
                if req.get("cmd") == "status":
                    return {"ok": True, "state": "idle", "pid": os.getpid()}
                return {"ok": True, "echo": req.get("cmd")}

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
            ):
                srv, stop_evt, th, auth_errors = self._start_tcp_server_loop(rt, _handle)
                try:
                    # 1. control.json contains strictly {port, token, pid} (no dead fields)
                    ep_path = rt / "control.json"
                    self.assertTrue(control_ipc.has_control_endpoint(rt))
                    self.assertEqual(control_ipc.control_endpoint_path(rt), ep_path)
                    ep_data = json.loads(ep_path.read_text(encoding="utf-8"))
                    self.assertEqual(set(ep_data.keys()), {"port", "token", "pid"})
                    self.assertEqual(ep_data["port"], srv.port)
                    self.assertEqual(ep_data["pid"], os.getpid())
                    self.assertEqual(len(ep_data["token"]), 64)

                    # 2. Valid authenticated command succeeds, strips auth_token, never mutates caller dict
                    caller_payload = {"cmd": "ping"}
                    resp = control_ipc.send_control_command(rt, caller_payload, timeout_sec=3.0)
                    self.assertEqual(resp, {"ok": True, "echo": "ping"})
                    self.assertNotIn("auth_token", caller_payload)
                    self.assertNotIn("auth_token", seen_reqs[-1])

                    # 3. probe_daemon_status succeeds over loopback TCP
                    st_resp = control_ipc.probe_daemon_status(rt, timeout_sec=3.0)
                    self.assertTrue(st_resp["ok"])
                    self.assertEqual(st_resp["state"], "idle")

                    # 4. Wrong, missing, non-string, non-ASCII token, and malformed JSON -> silent close
                    bad_frames = [
                        json.dumps({"cmd": "status", "auth_token": "wrong" * 10}) + "\n",
                        json.dumps({"cmd": "status"}) + "\n",
                        json.dumps({"cmd": "status", "auth_token": 12345}) + "\n",
                        json.dumps({"cmd": "status", "auth_token": "非ASCII令牌"}) + "\n",
                        "not-json\n",
                        "[]\n",
                    ]
                    for frame in bad_frames:
                        with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as s:
                            s.settimeout(2.0)
                            s.sendall(frame.encode("utf-8"))
                            try:
                                reply = s.recv(4096)
                            except ConnectionResetError:
                                reply = b""
                            self.assertEqual(reply, b"", f"unauth frame must close silently: {frame!r}")

                    # Auth errors have fixed message and never leak token
                    self.assertEqual(len(auth_errors), len(bad_frames))
                    for err_msg in auth_errors:
                        self.assertEqual(err_msg, "unauthorized control request")
                        self.assertNotIn(ep_data["token"], err_msg)

                    # 5. Slow-drip unauthenticated connection times out within short 0.3s window
                    t0 = time.monotonic()
                    with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as s:
                        s.settimeout(2.0)
                        s.sendall(b'{"cmd":"status"')  # no newline
                        try:
                            reply = s.recv(4096)
                        except ConnectionResetError:
                            reply = b""
                    dt = time.monotonic() - t0
                    self.assertEqual(reply, b"")
                    self.assertLess(dt, 1.5)

                    # 6. Oversized frame (> CONTROL_REQUEST_MAX_BYTES) rejected and closed silently
                    with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as s:
                        s.settimeout(2.0)
                        try:
                            s.sendall(b"x" * (control_ipc.CONTROL_REQUEST_MAX_BYTES + 128) + b"\n")
                        except OSError:
                            pass
                        try:
                            reply = s.recv(4096)
                        except OSError:
                            reply = b""
                    self.assertEqual(reply, b"")
                finally:
                    stop_evt.set()
                    srv.close(remove_endpoint=True)
                    th.join(timeout=3.0)
                self.assertFalse((rt / "control.json").exists())

    def test_stale_pid_and_unsafe_endpoint_rejected_before_connect(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m1a-stale-") as td:
            rt = Path(td)
            ep = rt / "control.json"
            # Bind an unrelated loopback listener to prove client never connects when PID is dead
            decoy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                decoy.bind(("127.0.0.1", 0))
                decoy.listen(1)
                decoy_port = decoy.getsockname()[1]
                ep.write_text(
                    json.dumps({"port": decoy_port, "token": "a" * 64, "pid": 999999}) + "\n",
                    encoding="utf-8",
                )
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="gone"),
                ):
                    with self.assertRaises(ConnectionRefusedError):
                        control_ipc.send_control_command(rt, {"cmd": "status"}, timeout_sec=1.0)
                    st = control_ipc.probe_daemon_status(rt, timeout_sec=1.0)
                    self.assertEqual(st, {"ok": False, "state": "stopped"})

                # Foreign runtime_dir owner or foreign control.json owner rejected without modifying ACL (P2-1)
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "harden_private_acl") as m_harden,
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=False),
                ):
                    with self.assertRaises(RuntimeError):
                        control_ipc.send_control_command(rt, {"cmd": "status"}, timeout_sec=1.0)
                    m_harden.assert_not_called()

                def _owner_only_dir(_st: Any, *, expected_uid: Any = None, path: Any = None) -> bool:
                    del expected_uid
                    return Path(path) == rt

                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "harden_private_acl") as m_harden2,
                    mock.patch.object(_os_compat, "is_owned_by_current_user", side_effect=_owner_only_dir),
                ):
                    with self.assertRaises(RuntimeError):
                        control_ipc.send_control_command(rt, {"cmd": "status"}, timeout_sec=1.0)
                    m_harden2.assert_not_called()

                # Reparse-link endpoint rejected
                fake_link = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_reparse_tag=0xA000000C, st_size=64)
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                    mock.patch.object(control_ipc.os, "lstat", return_value=fake_link),
                ):
                    with self.assertRaises(RuntimeError):
                        control_ipc.send_control_command(rt, {"cmd": "status"}, timeout_sec=1.0)

                # Malformed JSON / invalid port rejected
                ep.write_text('{"port": 0, "token": "x", "pid": 1}\n', encoding="utf-8")
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                ):
                    with self.assertRaises(RuntimeError):
                        control_ipc.send_control_command(rt, {"cmd": "status"}, timeout_sec=1.0)
            finally:
                decoy.close()

    def test_tcp_peer_disconnect_detection_and_daemon_close_unlink_guard(self) -> None:
        cli, srv_conn = _make_tcp_socketpair()
        try:
            self.assertFalse(control_ipc._is_control_peer_disconnected(srv_conn))
            cli.close()
            dl = time.monotonic() + 2.0
            while time.monotonic() < dl and not control_ipc._is_control_peer_disconnected(srv_conn):
                time.sleep(0.005)
            self.assertTrue(control_ipc._is_control_peer_disconnected(srv_conn))
        finally:
            try:
                cli.close()
            except OSError:
                pass
            srv_conn.close()

        # Winsock-style ConnectionResetError on MSG_PEEK also reports disconnected
        class _RstSocket:
            family = socket.AF_INET

            def fileno(self) -> int:
                return 10

            def recv(self, _n: int, _flags: int = 0) -> bytes:
                raise ConnectionResetError(errno.ECONNRESET, "reset by peer")

        rst_sock = _RstSocket()
        with mock.patch.object(control_ipc.select, "select", return_value=([rst_sock], [], [])):
            self.assertTrue(control_ipc._is_control_peer_disconnected(rst_sock))  # type: ignore[arg-type]

        # daemon.close() tolerates PermissionError during endpoint/pid unlink and still closes platform + lock
        with tempfile.TemporaryDirectory(prefix="avi-m1a-close-") as td:
            rt = Path(td)
            plat_closed = threading.Event()

            class _MiniPlat:
                def start_event_listener(self, *_a: Any, **_kw: Any) -> None:
                    pass

                def close(self, *, deadline: float | None = None) -> None:
                    del deadline
                    plat_closed.set()

            cfg = Config()
            cfg.asr.provider = "openrouter"
            cfg.refiner.provider = "off"
            d = VoiceInputDaemon(cfg, runtime_dir=rt, platform=_MiniPlat(), env={})  # type: ignore[arg-type]
            d.acquire_lock()
            d.pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
            with mock.patch.object(Path, "unlink", side_effect=PermissionError("win file in use")):
                d.close()
            self.assertTrue(plat_closed.is_set())
            self.assertIsNone(d._lock_fd)

    def test_daemon_handle_control_client_tcp_auth_and_error_behavior(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m1a-dh-") as td:
            rt = Path(td)

            class _MiniPlat:
                def close(self, *, deadline: float | None = None) -> None:
                    del deadline

            cfg = Config()
            cfg.asr.provider = "openrouter"
            cfg.refiner.provider = "off"
            d = VoiceInputDaemon(cfg, runtime_dir=rt, platform=_MiniPlat(), env={})  # type: ignore[arg-type]
            try:
                srv = control_ipc.ControlServer(rt, use_tcp=True)
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                    mock.patch.object(_os_compat, "harden_private_acl"),
                ):
                    srv.start()
                d._ctrl_server = srv
                token = json.loads((rt / "control.json").read_text(encoding="utf-8"))["token"]

                # Case A: unauth -> silent close
                c1, s1 = _make_tcp_socketpair()
                try:
                    c1.sendall(b'{"cmd":"status","auth_token":"bad"}\n')
                    d._handle_control_client(s1)
                    c1.settimeout(1.0)
                    try:
                        self.assertEqual(c1.recv(1024), b"")
                    except ConnectionResetError:
                        pass
                finally:
                    c1.close()

                # Case B: authenticated handler error -> returns JSON error reply
                c2, s2 = _make_tcp_socketpair()
                try:
                    c2.sendall((json.dumps({"cmd": "status", "auth_token": token}) + "\n").encode("utf-8"))
                    with mock.patch.object(d, "handle_control", side_effect=RuntimeError("boom")):
                        d._handle_control_client(s2)
                    c2.settimeout(1.0)
                    reply = json.loads(c2.recv(4096).decode("utf-8"))
                    self.assertFalse(reply["ok"])
                    self.assertIn("boom", reply["error"])
                finally:
                    c2.close()
                srv.close(remove_endpoint=True)
            finally:
                d.close()

    def test_control_server_and_daemon_survive_transient_accept_errors(self) -> None:
        # P1-1: ConnectionResetError / ConnectionAbortedError / InterruptedError on accept() must NOT kill daemon
        with tempfile.TemporaryDirectory(prefix="avi-m1a-accept-") as td:
            rt = Path(td)
            cli, srv_conn = _make_tcp_socketpair()
            try:
                calls = [0]

                class _FlakyListenSock:
                    def gettimeout(self) -> float:
                        return 0.3

                    def accept(self) -> tuple[socket.socket, tuple[str, int]]:
                        calls[0] += 1
                        if calls[0] == 1:
                            raise ConnectionResetError(errno.ECONNRESET, "peer reset before accept")
                        if calls[0] == 2:
                            raise ConnectionAbortedError(errno.ECONNABORTED, "aborted before accept")
                        if calls[0] == 3:
                            raise InterruptedError(errno.EINTR, "interrupted")
                        return srv_conn, ("127.0.0.1", 50000)

                    def close(self) -> None:
                        pass

                ctrl = control_ipc.ControlServer(rt, use_tcp=True)
                ctrl._sock = _FlakyListenSock()  # type: ignore[assignment]
                got_conn, _addr = ctrl.accept()
                self.assertIs(got_conn, srv_conn)
                self.assertEqual(calls[0], 4)
                ctrl.close(remove_endpoint=False)
            finally:
                cli.close()
                srv_conn.close()

            # Daemon serve_forever also survives transient accept errors raised by ControlServer.accept()
            class _MiniPlat:
                def start_event_listener(self, *_a: Any, **_kw: Any) -> None:
                    pass

                def close(self, *, deadline: float | None = None) -> None:
                    del deadline

            cfg = Config()
            cfg.asr.provider = "openrouter"
            cfg.refiner.provider = "off"
            d = VoiceInputDaemon(cfg, runtime_dir=rt, platform=_MiniPlat(), env={})  # type: ignore[arg-type]
            accept_calls = [0]
            real_ctrl_cls = control_ipc.ControlServer

            class _TransientAcceptServer(real_ctrl_cls):
                def accept(self) -> tuple[socket.socket, Any]:
                    accept_calls[0] += 1
                    if accept_calls[0] == 1:
                        raise ConnectionResetError("WSAECONNRESET")
                    if accept_calls[0] == 2:
                        raise ConnectionAbortedError("WSAECONNABORTED")
                    return super().accept()

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                mock.patch("agent_voice_input.daemon.ControlServer", _TransientAcceptServer),
            ):
                th = threading.Thread(target=d.serve_forever, daemon=True)
                th.start()
                try:
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and not (rt / "control.json").is_file():
                        time.sleep(0.01)
                    st = control_ipc.probe_daemon_status(rt, timeout_sec=3.0)
                    self.assertTrue(st["ok"])
                    self.assertEqual(st["state"], "idle")
                    self.assertGreaterEqual(accept_calls[0], 3)
                    shut = control_ipc.send_control_command(rt, {"cmd": "shutdown"}, timeout_sec=3.0)
                    self.assertTrue(shut["ok"])
                    th.join(timeout=3.0)
                    self.assertFalse(th.is_alive())
                finally:
                    d._stop_evt.set()
                    th.join(timeout=2.0)

    def test_entry_fast_path_returns_none_on_windows(self) -> None:
        with mock.patch.object(os, "name", "nt"):
            self.assertIsNone(_entry._try_fast_control_command(["toggle"], env={}))
            self.assertIsNone(_entry._try_fast_control_command(["cancel"], env={}))

    def test_control_server_sets_exclusive_addr_use_and_never_reuseaddr(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m1a-sockopt-") as td:
            rt = Path(td)
            seen_opts: list[tuple[int, int, int]] = []
            real_socket = control_ipc.socket.socket

            class _SpySocket(real_socket):
                def setsockopt(self, level: int, optname: int, value: Any, *args: Any) -> None:
                    seen_opts.append((level, optname, int(value) if isinstance(value, int) else 0))
                    if optname == 0xDEAD:
                        return
                    super().setsockopt(level, optname, value, *args)

            class _SocketProxy:
                AF_INET = socket.AF_INET
                SOCK_STREAM = socket.SOCK_STREAM
                SOL_SOCKET = socket.SOL_SOCKET
                SO_EXCLUSIVEADDRUSE = 0xDEAD

                @staticmethod
                def socket(*args: Any, **kwargs: Any) -> _SpySocket:
                    return _SpySocket(*args, **kwargs)

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(control_ipc, "socket", _SocketProxy),
            ):
                srv = control_ipc.ControlServer(rt, use_tcp=True)
                srv.start()
                try:
                    self.assertIn((socket.SOL_SOCKET, 0xDEAD, 1), seen_opts)
                    reuse_opt = getattr(socket, "SO_REUSEADDR", None)
                    if reuse_opt is not None:
                        self.assertNotIn((socket.SOL_SOCKET, reuse_opt, 1), seen_opts)
                finally:
                    srv.close(remove_endpoint=True)

    def test_daemon_serve_forever_tcp_status_disconnect_cancel_and_shutdown(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m1a-e2e-") as td:
            import struct
            import wave

            rt = Path(td)
            wav_file = rt / "sample.wav"
            with wave.open(str(wav_file), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(struct.pack("<h", 3000) * 4800)
            asr_entered = threading.Event()
            asr_release = threading.Event()
            asr_cancelled = threading.Event()
            delivered: list[str] = []

            class _FakeAsr:
                provider_name = "openrouter"

                def transcribe(self, *_a: Any, cancel_token: CancelToken | None = None, **_kw: Any) -> Any:
                    if cancel_token is not None:
                        cancel_token.register_abort(asr_cancelled.set)
                    asr_entered.set()
                    asr_release.wait(timeout=3.0)
                    if cancel_token is not None:
                        cancel_token.checkpoint()
                    from agent_voice_input.asr_base import AsrResult

                    return AsrResult(text="hello world", provider="openrouter", model="m", latency_ms=1)

            class _FakePlat:
                def start_event_listener(self, *_a: Any, **_kw: Any) -> None:
                    pass

                def is_shim_ok(self) -> bool:
                    return True

                def get_foreground_window(self, **_kw: Any) -> Any:
                    from agent_voice_input.platform_common import ForegroundWindow

                    return ForegroundWindow(1, "WindowsTerminal", "codex")

                def deliver_text(
                    self,
                    text: str,
                    seq_id: int = 0,
                    target_hwnd: int = 0,
                    **_kw: Any,
                ) -> PasteOutcome:
                    del seq_id, target_hwnd, _kw
                    delivered.append(text)
                    return PasteOutcome(pasted=True, clipboard=False)

                def hud(self, *_a: Any, **_kw: Any) -> None:
                    pass

                def close(self, *, deadline: float | None = None) -> None:
                    del deadline

            class _FakeTracker:
                home = rt
                proc_root = None
                last_sync_remote_vetoed = False
                last_sync_target_drifted = False
                last_route_evidence = None

                def active_session_cwds(self) -> list[str]:
                    return []

                def sync_session(self, **_kw: Any) -> Any:
                    return None

                def build_asr_context(self, *_a: Any, **_kw: Any) -> Any:
                    from agent_voice_input.session_ctx import AsrContext

                    return AsrContext()

                def close(self) -> None:
                    pass

            cfg = Config()
            cfg.asr.provider = "openrouter"
            cfg.refiner.provider = "off"
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
            ):
                d = VoiceInputDaemon(
                    cfg,
                    runtime_dir=rt,
                    platform=_FakePlat(),  # type: ignore[arg-type]
                    asr_provider=_FakeAsr(),  # type: ignore[arg-type]
                    tracker=_FakeTracker(),  # type: ignore[arg-type]
                    env={},
                )
                srv_th = threading.Thread(target=d.serve_forever, daemon=True)
                srv_th.start()
                try:
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and not (rt / "control.json").is_file():
                        time.sleep(0.01)
                    self.assertTrue((rt / "control.json").is_file())
                    st = control_ipc.probe_daemon_status(rt, timeout_sec=3.0)
                    self.assertTrue(st["ok"])
                    self.assertEqual(st["state"], "idle")

                    # Send selftest_wav over raw TCP with valid token, then drop socket mid-ASR
                    last_srv_conn: list[socket.socket] = []
                    orig_handle = d._handle_control_client

                    def _spy_handle(conn: socket.socket) -> None:
                        last_srv_conn.append(conn)
                        orig_handle(conn)

                    d._handle_control_client = _spy_handle  # type: ignore[method-assign]
                    ep = json.loads((rt / "control.json").read_text(encoding="utf-8"))
                    raw_s = socket.create_connection(("127.0.0.1", ep["port"]), timeout=2.0)
                    try:
                        req_line = json.dumps(
                            {
                                "cmd": "selftest_wav",
                                "auth_token": ep["token"],
                                "wav_path": str(wav_file),
                                "use_live_window": True,
                                "deliver": True,
                                "no_diag": True,
                                "timeout_sec": 10.0,
                            }
                        ) + "\n"
                        raw_s.sendall(req_line.encode("utf-8"))
                        self.assertTrue(asr_entered.wait(timeout=3.0))
                    finally:
                        raw_s.close()

                    # Server-side TCP socket observes peer EOF via select + MSG_PEEK == b""
                    dl_eof = time.monotonic() + 2.0
                    while time.monotonic() < dl_eof and (
                        not last_srv_conn or not control_ipc._is_control_peer_disconnected(last_srv_conn[-1])
                    ):
                        time.sleep(0.005)
                    self.assertTrue(
                        last_srv_conn and control_ipc._is_control_peer_disconnected(last_srv_conn[-1])
                    )
                    asr_release.set()
                    lock_released = False
                    dl_done = time.monotonic() + 3.0
                    while time.monotonic() < dl_done:
                        if d._selftest_lock.acquire(blocking=False):
                            d._selftest_lock.release()
                            lock_released = True
                            break
                        time.sleep(0.01)
                    self.assertTrue(
                        lock_released,
                        "selftest_wav worker must release _selftest_lock after disconnect",
                    )
                    self.assertTrue(
                        asr_cancelled.is_set(),
                        "disconnected TCP client's selftest_wav must trigger cancel signal",
                    )
                    self.assertEqual(
                        delivered,
                        [],
                        "disconnected TCP client's selftest_wav must never deliver",
                    )

                    # Positive control: connected client selftest_wav(deliver=True) invokes deliver_text
                    ok_res = control_ipc.send_control_command(
                        rt,
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "use_live_window": True,
                            "deliver": True,
                            "no_diag": True,
                            "timeout_sec": 10.0,
                        },
                        timeout_sec=10.0,
                    )
                    self.assertTrue(ok_res.get("ok"), ok_res)
                    self.assertTrue(ok_res.get("pasted"), ok_res)
                    self.assertEqual(len(delivered), 1)
                    self.assertEqual(delivered, ["hello world"])

                    # Graceful shutdown via control command
                    shut = control_ipc.send_control_command(rt, {"cmd": "shutdown"}, timeout_sec=3.0)
                    self.assertTrue(shut["ok"])
                    srv_th.join(timeout=4.0)
                    self.assertFalse(srv_th.is_alive())
                    self.assertEqual(len(delivered), 1)
                    self.assertFalse((rt / "control.json").exists())
                finally:
                    asr_release.set()
                    d._stop_evt.set()
                    srv_th.join(timeout=3.0)


class TestUnifiedWriteLoopAndReverseTcpTransport(unittest.TestCase):
    """Unified 3-state non-blocking write loop, ReverseTcpShimTransport, and JsonlShimMixin integration."""

    def test_write_nonblocking_frame_three_state_contract_on_socket(self) -> None:
        cli, peer = _make_tcp_socketpair()
        try:
            cli.setblocking(False)
            abort_evt = threading.Event()
            # 1. Normal send on real socket
            st, reason = _shim_transport.write_nonblocking_frame(
                cli, b'{"cmd":"ping"}\n', time.monotonic() + 2.0, abort_evt
            )
            self.assertEqual((st, reason), ("sent", ""))
            peer.settimeout(2.0)
            self.assertEqual(peer.recv(1024), b'{"cmd":"ping"}\n')

            # 2. Pre-cancelled token -> zero-byte not_sent
            tok = CancelToken()
            tok.cancel("user")
            st, reason = _shim_transport.write_nonblocking_frame(
                cli, b'{"cmd":"ping"}\n', time.monotonic() + 2.0, abort_evt, cancel_token=tok
            )
            self.assertEqual((st, reason), ("not_sent", "cancelled"))

            # 3. Cancelled *during* select() wait -> post-select recheck blocks send_fn completely
            tok2 = CancelToken()
            send_called: list[int] = []

            def _cancel_in_select(_r: Any, w: Any, _x: Any, _t: Any) -> tuple[list[Any], list[Any], list[Any]]:
                tok2.cancel("mid_select")
                return [], list(w), []

            with mock.patch.object(_shim_transport.select, "select", side_effect=_cancel_in_select):
                st, reason = _shim_transport.write_nonblocking_frame(
                    cli,
                    b'{"cmd":"ping"}\n',
                    time.monotonic() + 2.0,
                    abort_evt,
                    cancel_token=tok2,
                    send_fn=lambda chunk: send_called.append(len(chunk)) or len(chunk),
                )
            self.assertEqual((st, reason), ("not_sent", "cancelled"))
            self.assertEqual(send_called, [])

            # 4. Zero-byte deadline expired -> not_sent timeout
            st, reason = _shim_transport.write_nonblocking_frame(
                cli, b'{"cmd":"ping"}\n', time.monotonic() - 1.0, abort_evt
            )
            self.assertEqual((st, reason), ("not_sent", "timeout"))

            # 5. nonblocking_start busy when select reports not writable
            with mock.patch.object(_shim_transport.select, "select", return_value=([], [], [])):
                st, reason = _shim_transport.write_nonblocking_frame(
                    cli, b'{"cmd":"hud_level"}\n', time.monotonic() + 1.0, abort_evt, nonblocking_start=True
                )
            self.assertEqual((st, reason), ("not_sent", "busy"))

            # 6. Partial write followed by deadline expiry -> ("partial", "timeout")
            writes = [0]

            def _partial_then_block(_chunk: memoryview) -> int:
                if writes[0] == 0:
                    writes[0] += 1
                    return 4
                raise BlockingIOError()

            st, reason = _shim_transport.write_nonblocking_frame(
                cli,
                b'{"cmd":"hud","state":"recording"}\n',
                time.monotonic() + 0.04,
                abort_evt,
                send_fn=_partial_then_block,
            )
            self.assertEqual((st, reason), ("partial", "timeout"))

            # 7. Partial write followed by broken socket -> ("partial", "broken")
            writes2 = [0]

            def _partial_then_rst(_chunk: memoryview) -> int:
                if writes2[0] == 0:
                    writes2[0] += 1
                    return 3
                raise ConnectionResetError("rst")

            st, reason = _shim_transport.write_nonblocking_frame(
                cli, b"abcdefgh\n", time.monotonic() + 1.0, abort_evt, send_fn=_partial_then_rst
            )
            self.assertEqual((st, reason), ("partial", "broken"))
        finally:
            cli.close()
            peer.close()

    @unittest.skipIf(os.name == "nt", "POSIX pipe fd test")
    def test_write_line_to_pipe_uses_unified_loop(self) -> None:
        r_fd, w_fd = os.pipe()
        w_file = os.fdopen(w_fd, "w", encoding="utf-8")
        try:
            st, reason = _write_line_to_pipe(
                w_file, '{"cmd":"ping"}\n', time.monotonic() + 2.0, threading.Event()
            )
            self.assertEqual((st, reason), ("sent", ""))
            self.assertEqual(os.read(r_fd, 64), b'{"cmd":"ping"}\n')
        finally:
            w_file.close()
            os.close(r_fd)

    def test_partial_write_poison_wakes_blocked_reader_without_concurrent_close(self) -> None:
        # P1-2: poison() MUST NOT call sock.close() while reader is inside select()/recv();
        # final close runs strictly after reader exits readline(), and default poll slice is 0.2s.
        self.assertEqual(_shim_transport._READ_POLL_INTERVAL_SEC, 0.2)
        cli, peer = _make_tcp_socketpair()
        fuse = io.StringIO()
        events: list[str] = []
        in_select = threading.Event()
        real_select = _shim_transport.select.select
        real_close = cli.close

        class _TrackingSockProxy:
            def __getattr__(self, name: str) -> Any:
                return getattr(cli, name)

            def fileno(self) -> int:
                return cli.fileno()

            def shutdown(self, how: int) -> None:
                events.append("shutdown")
                cli.shutdown(how)

            def close(self) -> None:
                events.append("close")
                real_close()

        tracked_sock = _TrackingSockProxy()

        def _spy_select(r: Any, w: Any, x: Any, t: float) -> Any:
            if tracked_sock in r:
                events.append("select_enter")
                in_select.set()
                try:
                    return real_select(r, w, x, t)
                finally:
                    events.append("select_exit")
            return real_select(r, w, x, t)

        transport = _shim_transport.ReverseTcpShimTransport(
            tracked_sock,  # type: ignore[arg-type]
            stdin_fuse=fuse,
        )
        read_done = threading.Event()
        read_res: list[str] = []

        class _FakeProc:
            stdin = fuse
            stdout = None

            def poll(self) -> None:
                return None

        poison_evt = threading.Event()
        writer = _ShimWriter(
            _FakeProc(),  # type: ignore[arg-type]
            on_poison=lambda _p, _w: poison_evt.set(),
            transport=transport,
        )

        def _reader() -> None:
            read_res.append(transport.readline())
            read_done.set()

        with mock.patch.object(_shim_transport.select, "select", side_effect=_spy_select):
            r_th = threading.Thread(target=_reader, daemon=True)
            r_th.start()
            try:
                self.assertTrue(in_select.wait(timeout=2.0), "reader must enter select() before poison")
                with mock.patch.object(
                    transport, "write_line", return_value=("partial", "timeout")
                ):
                    status, reason = writer.write_sync('{"cmd":"ping"}\n', time.monotonic() + 2.0)
                self.assertEqual((status, reason), ("partial", "timeout"))
                self.assertTrue(poison_evt.wait(timeout=2.0))
                self.assertTrue(read_done.wait(timeout=1.5))
                self.assertEqual(read_res, [""])
                self.assertTrue(transport.closed)
                self.assertTrue(fuse.closed)
                writer.close(send_quit=False)
            finally:
                writer.close(send_quit=False)
                transport.close()
                peer.close()
                r_th.join(timeout=2.0)

        self.assertEqual(events.count("close"), 1, f"socket must close exactly once: {events}")
        self.assertIn("shutdown", events)
        last_select_exit = len(events) - 1 - events[::-1].index("select_exit")
        self.assertGreater(
            events.index("close"),
            last_select_exit,
            f"sock.close() MUST run strictly after select() exits: {events}",
        )

    def test_poison_wakes_within_poll_slice_even_when_shutdown_is_ignored(self) -> None:
        # P1-2: even if Winsock ignores SHUT_RDWR, 0.2s select poll deterministically wakes and closes sock
        cli, peer = _make_tcp_socketpair()

        entered_select = threading.Event()

        class _NoOpShutdownSock:
            def __getattr__(self, name: str) -> Any:
                return getattr(cli, name)

            def fileno(self) -> int:
                entered_select.set()
                return cli.fileno()

            def shutdown(self, _how: int) -> None:
                raise OSError("ignored")

        transport = _shim_transport.ReverseTcpShimTransport(
            _NoOpShutdownSock(),  # type: ignore[arg-type]
            read_poll_sec=0.2,
        )
        read_done = threading.Event()
        read_res: list[str] = []

        def _reader() -> None:
            read_res.append(transport.readline())
            read_done.set()

        r_th = threading.Thread(target=_reader, daemon=True)
        r_th.start()
        try:
            self.assertTrue(entered_select.wait(timeout=2.0), "reader did not enter select() within 2s")
            t0 = time.monotonic()
            transport.poison()
            self.assertTrue(read_done.wait(timeout=2.0))
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertEqual(read_res, [""])
            self.assertEqual(cli.fileno(), -1, "reader finally must close socket cleanly")
        finally:
            transport.close()
            peer.close()
            r_th.join(timeout=2.0)

    def test_reverse_tcp_readline_linear_scan_on_large_frame_and_coalesced_followup(self) -> None:
        # P2-3: large frame (>1 MiB over 16 KiB recv chunks) scans linearly and preserves coalesced next line
        cli, peer = _make_tcp_socketpair()
        transport = _shim_transport.ReverseTcpShimTransport(cli)
        payload = "A" * (1_500_000)
        frame1 = (json.dumps({"reply": "rec_stop", "wav_b64": payload}) + "\n").encode("utf-8")
        frame2 = b'{"event":"after_large"}\n'
        send_err: list[BaseException] = []

        def _sender() -> None:
            try:
                peer.sendall(frame1 + frame2)
            except BaseException as exc:
                send_err.append(exc)

        s_th = threading.Thread(target=_sender, daemon=True)
        s_th.start()
        try:
            t0 = time.monotonic()
            line1 = transport.readline()
            dt = time.monotonic() - t0
            line2 = transport.readline()
            s_th.join(timeout=3.0)
            self.assertEqual(send_err, [])
            self.assertEqual(len(json.loads(line1)["wav_b64"]), len(payload))
            self.assertEqual(json.loads(line2), {"event": "after_large"})
            self.assertLess(dt, 2.0, f"large frame readline unexpectedly slow: {dt:.3f}s")
        finally:
            transport.close()
            peer.close()
            s_th.join(timeout=2.0)

    def test_spawn_reverse_tcp_survives_transient_accept_reset(self) -> None:
        # P1-1: transient ConnectionResetError/ConnectionAbortedError on listener accept() must NOT kill child
        child_script = (
            "import json, socket, sys\n"
            "port = int(sys.argv[1])\n"
            "tok = sys.stdin.readline().strip()\n"
            "s = socket.create_connection(('127.0.0.1', port), timeout=5.0)\n"
            "s.sendall((json.dumps({'auth': tok}) + '\\n' + json.dumps({'event': 'ready'}) + '\\n').encode('utf-8'))\n"
            "while sys.stdin.readline():\n"
            "    pass\n"
            "s.close()\n"
        )
        real_socket_cls = _shim_transport.socket.socket
        injected = [0]

        class _FlakyAcceptSocket(real_socket_cls):
            def accept(self) -> tuple[socket.socket, Any]:
                injected[0] += 1
                if injected[0] == 1:
                    raise ConnectionResetError(errno.ECONNRESET, "transient reset")
                if injected[0] == 2:
                    raise ConnectionAbortedError(errno.ECONNABORTED, "transient abort")
                return super().accept()

        with mock.patch.object(_shim_transport.socket, "socket", _FlakyAcceptSocket):
            proc, transport = _shim_transport.spawn_reverse_tcp_shim_transport(
                lambda port: [sys.executable, "-c", child_script, str(port)],
                handshake_timeout_sec=5.0,
            )
        try:
            self.assertGreaterEqual(injected[0], 3)
            self.assertIsNone(proc.poll())
            self.assertEqual(json.loads(transport.readline()), {"event": "ready"})
            transport.close()
            self.assertEqual(proc.wait(timeout=3.0), 0)
        finally:
            transport.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2.0)

    def test_jsonl_shim_mixin_forwards_cold_timeout_and_records_handshake_failure_backoff(self) -> None:
        # P2-2: _ensure_shim forwards _shim_ready_timeout + stop_evt and routes handshake TimeoutError /
        # ShimHandshakeError through fail_count, backoff, and respawn scheduling.
        seen_budgets: list[tuple[float | None, bool]] = []

        class _BudgetBridge(JsonlShimMixin):
            _shim_graceful = False
            _shim_ready_timeout = 180.0
            _shim_label = "win_shim"

            def __init__(self, fail_exc: BaseException) -> None:
                self.cfg = Config()
                self.env: dict[str, str] = {}
                self._fail_exc = fail_exc
                self._init_shim_bridge()

            def _build_shim_cmd(self, *, stop_evt: threading.Event | None = None) -> list[str]:
                del stop_evt
                return ["fake-win-shim"]

            def _spawn_shim_transport(
                self,
                cmd: list[str],
                *,
                handshake_timeout_sec: float | None = None,
                stop_evt: threading.Event | None = None,
            ) -> tuple[subprocess.Popen[str], _shim_transport.ReverseTcpShimTransport | None]:
                del cmd
                seen_budgets.append((handshake_timeout_sec, stop_evt is not None))
                raise self._fail_exc

        for exc in (
            TimeoutError("timed out waiting for shim tcp handshake"),
            _shim_transport.ShimHandshakeError("shim exited before tcp handshake completed (rc=1)"),
        ):
            bridge = _BudgetBridge(exc)
            try:
                with mock.patch.object(bridge, "_schedule_respawn_if_needed") as m_respawn:
                    bridge.start_event_listener(lambda _e: None)
                self.assertEqual(bridge._shim_fail_count, 1)
                self.assertGreater(bridge._shim_retry_after, time.monotonic())
                self.assertTrue(bridge.last_shim_error)
                self.assertGreaterEqual(m_respawn.call_count, 1)
            finally:
                bridge.close()

        self.assertEqual(seen_budgets, [(180.0, True), (180.0, True)])

    def test_spawn_reverse_tcp_auth_stdin_broken_pipe_routes_to_backoff_without_crashing(self) -> None:
        # Early child exit causing BrokenPipeError during auth token write must convert to
        # ShimHandshakeError (never leaking the token) and enter JsonlShimMixin backoff/respawn
        # even when _shim_graceful=False.
        captured_tokens: list[str] = []
        cleanup_state = {"stdin_closed": False, "killed": False, "waited": False}

        class _BrokenStdin:
            def write(self, data: str) -> int:
                captured_tokens.append(data.strip())
                raise BrokenPipeError("shim exited before reading auth token")

            def flush(self) -> None:
                pass

            def close(self) -> None:
                cleanup_state["stdin_closed"] = True

        class _EarlyExitProc:
            def __init__(self) -> None:
                self.stdin = _BrokenStdin()
                self.stdout = None
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def kill(self) -> None:
                cleanup_state["killed"] = True
                self.returncode = -9

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                cleanup_state["waited"] = True
                if self.returncode is None:
                    self.returncode = 1
                return self.returncode

        class _BrokenPipeTcpBridge(JsonlShimMixin):
            _shim_graceful = False
            _shim_ready_timeout = 5.0
            _shim_label = "win_shim"

            def __init__(self) -> None:
                self.cfg = Config()
                self.env: dict[str, str] = {}
                self._init_shim_bridge()

            def _build_shim_cmd(self, *, stop_evt: threading.Event | None = None) -> list[str]:
                del stop_evt
                return ["fake-win-shim"]

            def _spawn_shim_transport(
                self,
                cmd: list[str],
                *,
                handshake_timeout_sec: float | None = None,
                stop_evt: threading.Event | None = None,
            ) -> tuple[subprocess.Popen[str], _shim_transport.ReverseTcpShimTransport]:
                return _shim_transport.spawn_reverse_tcp_shim_transport(
                    lambda port: [*cmd, "-Port", str(port)],
                    handshake_timeout_sec=handshake_timeout_sec or 5.0,
                    stop_evt=stop_evt,
                    popen_fn=lambda *_a, **_kw: _EarlyExitProc(),  # type: ignore[arg-type,return-value]
                )

        bridge = _BrokenPipeTcpBridge()
        try:
            with mock.patch.object(bridge, "_schedule_respawn_if_needed") as m_respawn:
                bridge.start_event_listener(lambda _e: None)
            self.assertEqual(bridge._shim_fail_count, 1)
            self.assertGreater(bridge._shim_retry_after, time.monotonic())
            self.assertIn("shim stdin closed during TCP authentication", bridge.last_shim_error)
            self.assertEqual(len(captured_tokens), 1)
            self.assertEqual(len(captured_tokens[0]), 64)
            self.assertNotIn(captured_tokens[0], bridge.last_shim_error)
            self.assertGreaterEqual(m_respawn.call_count, 1)
            self.assertTrue(cleanup_state["stdin_closed"])
            self.assertTrue(cleanup_state["killed"])
            self.assertTrue(cleanup_state["waited"])
        finally:
            bridge.close()

    def test_spawn_reverse_tcp_handshake_coalesced_ready_rogue_reject_and_listener_close(self) -> None:
        # Real Python child script simulating win_shim -Transport tcp -Port <port>
        child_script = (
            "import json, socket, sys\n"
            "port = int(sys.argv[1])\n"
            "tok = sys.stdin.readline().strip()\n"
            "s = socket.create_connection(('127.0.0.1', port), timeout=5.0)\n"
            "s.sendall((json.dumps({'auth': tok}) + '\\n' + json.dumps({'event': 'ready', 'mode': 'tap'}) + '\\n').encode('utf-8'))\n"
            "buf = b''\n"
            "while b'\\n' not in buf:\n"
            "    ch = s.recv(4096)\n"
            "    if not ch: break\n"
            "    buf += ch\n"
            "if buf:\n"
            "    msg = json.loads(buf.decode('utf-8').splitlines()[0])\n"
            "    if msg.get('cmd') == 'ping':\n"
            "        s.sendall((json.dumps({'reply': 'pong', 'seq_id': msg['seq_id']}) + '\\n').encode('utf-8'))\n"
            "# Wait for stdin EOF fuse before exiting\n"
            "while sys.stdin.readline():\n"
            "    pass\n"
            "s.close()\n"
        )
        observed_port: list[int] = []
        observed_cmd: list[str] = []

        def _build_cmd(port: int) -> list[str]:
            observed_port.append(port)
            # Launch rogue probe against the listening port right before child connects
            def _rogue() -> None:
                for bad in (b'{"auth":"wrong"}\n', b'{"auth":"\xe4\xb8\xad"}\n', b"garbage\n"):
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as rs:
                            rs.sendall(bad)
                            rs.recv(128)
                    except OSError:
                        pass

            threading.Thread(target=_rogue, daemon=True).start()
            cmd = [sys.executable, "-c", child_script, str(port)]
            observed_cmd.extend(cmd)
            return cmd

        proc, transport = _shim_transport.spawn_reverse_tcp_shim_transport(
            _build_cmd, handshake_timeout_sec=5.0
        )
        try:
            # Token never leaked into argv
            self.assertEqual(len(observed_port), 1)
            self.assertEqual(len(observed_cmd), 4)
            # Listener socket MUST already be closed after auth
            with self.assertRaises(OSError):
                with socket.create_connection(("127.0.0.1", observed_port[0]), timeout=0.5):
                    pass
            # Coalesced ready frame delivered immediately on first readline()
            first = json.loads(transport.readline())
            self.assertEqual(first["event"], "ready")
            # Bidirectional RPC works
            st, _ = transport.write_line(
                '{"cmd":"ping","seq_id":7}\n', time.monotonic() + 2.0, threading.Event()
            )
            self.assertEqual(st, "sent")
            reply = json.loads(transport.readline())
            self.assertEqual(reply, {"reply": "pong", "seq_id": 7})
            # Closing transport closes stdin fuse -> child exits cleanly on its own
            transport.close()
            self.assertEqual(proc.wait(timeout=3.0), 0)
        finally:
            transport.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2.0)

    def test_spawn_reverse_tcp_cleanup_on_early_exit_and_abort(self) -> None:
        # Child exits immediately before connecting -> raises RuntimeError and cleans up cleanly
        with self.assertRaises(RuntimeError):
            _shim_transport.spawn_reverse_tcp_shim_transport(
                lambda _port: [sys.executable, "-c", "import sys; sys.exit(2)"],
                handshake_timeout_sec=3.0,
            )

        # Pre-set stop_evt aborts immediately and kills/reaps sleeping child
        stop_evt = threading.Event()
        stop_evt.set()
        spawned: list[subprocess.Popen[str]] = []
        real_popen = subprocess.Popen

        def _spy_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[str]:
            p = real_popen(*args, **kwargs)
            spawned.append(p)
            return p

        with self.assertRaises(RuntimeError):
            _shim_transport.spawn_reverse_tcp_shim_transport(
                lambda _port: [sys.executable, "-c", "import time; time.sleep(30)"],
                handshake_timeout_sec=3.0,
                stop_evt=stop_evt,
                popen_fn=_spy_popen,
            )
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())

    def test_jsonl_shim_mixin_graceful_quit_does_not_race_kill_on_tcp_eof(self) -> None:
        # Child completes TCP handshake, emits ready, then on {"cmd":"quit"} closes TCP FIRST,
        # sleeps briefly to simulate hook teardown, and writes marker file before exiting rc=0.
        with tempfile.TemporaryDirectory(prefix="avi-m1a-grace-") as td:
            marker = Path(td) / "clean_exit.txt"
            child_script = (
                "import json, pathlib, socket, sys, time\n"
                "port, marker = int(sys.argv[1]), pathlib.Path(sys.argv[2])\n"
                "tok = sys.stdin.readline().strip()\n"
                "s = socket.create_connection(('127.0.0.1', port), timeout=5.0)\n"
                "s.sendall((json.dumps({'auth': tok}) + '\\n' + json.dumps({'event': 'ready'}) + '\\n').encode('utf-8'))\n"
                "buf = b''\n"
                "while True:\n"
                "    ch = s.recv(4096)\n"
                "    if not ch: break\n"
                "    buf += ch\n"
                "    if b'\\n' in buf:\n"
                "        line, buf = buf.split(b'\\n', 1)\n"
                "        msg = json.loads(line.decode('utf-8'))\n"
                "        if msg.get('cmd') == 'ping':\n"
                "            s.sendall((json.dumps({'reply': 'ok', 'seq_id': msg['seq_id']}) + '\\n').encode('utf-8'))\n"
                "        elif msg.get('cmd') == 'quit':\n"
                "            s.close()\n"
                "            time.sleep(0.12)\n"
                "            marker.write_text('graceful', encoding='utf-8')\n"
                "            sys.exit(0)\n"
            )

            class _TcpBridge(JsonlShimMixin):
                def __init__(self) -> None:
                    self.cfg = Config()
                    self.env: dict[str, str] = {}
                    self._init_shim_bridge()

                def _build_shim_cmd(self, *, stop_evt: threading.Event | None = None) -> list[str]:
                    del stop_evt
                    return [sys.executable, "-c", child_script]

                def _spawn_shim_transport(
                    self,
                    cmd: list[str],
                    *,
                    handshake_timeout_sec: float | None = None,
                    stop_evt: threading.Event | None = None,
                ) -> tuple[subprocess.Popen[str], _shim_transport.ReverseTcpShimTransport]:
                    return _shim_transport.spawn_reverse_tcp_shim_transport(
                        lambda port: [*cmd, str(port), str(marker)],
                        handshake_timeout_sec=handshake_timeout_sec or 5.0,
                        stop_evt=stop_evt,
                    )

            bridge = _TcpBridge()
            try:
                self.assertTrue(bridge._ensure_shim())
                proc = bridge._shim
                self.assertIsNotNone(proc)
                res = bridge._shim_rpc({"cmd": "ping"}, timeout_sec=3.0)
                self.assertEqual(res, {"reply": "ok", "seq_id": 101})
                bridge.close()
                assert proc is not None
                self.assertEqual(proc.returncode, 0, "_shim_reader EOF must NOT pre-emptively kill proc during graceful close")
                self.assertEqual(marker.read_text(encoding="utf-8"), "graceful")
            finally:
                bridge.close()


class TestWinShimAsciiContract(unittest.TestCase):
    """Verify win_shim.ps1 and win_shim/*.cs remain strict 7-bit ASCII without BOM and support TCP flags."""

    def test_win_shim_files_are_7bit_ascii_no_bom_and_expose_tcp_params(self) -> None:
        ps1 = PKG_DIR / "win_shim.ps1"
        cs_files = sorted((PKG_DIR / "win_shim").glob("*.cs"))
        self.assertTrue(ps1.is_file())
        self.assertTrue(cs_files)
        for path in (ps1, *cs_files):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}")
            bad = [b for b in raw if b > 0x7F]
            self.assertEqual(bad, [], f"non-ASCII bytes found in {path.name}")
        ps1_text = ps1.read_text(encoding="ascii")
        self.assertIn('[ValidateSet("stdio", "tcp")]', ps1_text)
        self.assertIn("[int]$Port = 0", ps1_text)


if __name__ == "__main__":
    unittest.main()
