"""Offline unit tests for standalone ``agent_voice_input.openai_oauth``."""

from __future__ import annotations

import ast
import base64
import contextlib
import errno
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
import types
import typing
from typing import Callable
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
import uuid

from agent_voice_input import openai_oauth as oauth
from agent_voice_input._vendor.py_zerokit import atomic_io as _zk_atomic_io
from agent_voice_input._vendor.py_zerokit import file_lock as _zk_file_lock


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _int_to_b64u(val: int) -> str:
    length = max(1, (val.bit_length() + 7) // 8)
    return _b64u(val.to_bytes(length, "big"))


class _RsaTestKey:
    """Pure-stdlib deterministic RSA keypair for offline RS256 tests."""

    def __init__(self, *, kid: str, p: int, q: int, e: int = 65537) -> None:
        self.kid = kid
        self.e = e
        self.n = p * q
        self.k = (self.n.bit_length() + 7) // 8
        phi = (p - 1) * (q - 1)
        self.d = pow(e, -1, phi)

    def to_jwk(self, *, use: str = "sig", alg: str = "RS256") -> dict[str, str]:
        return {
            "kty": "RSA",
            "kid": self.kid,
            "use": use,
            "alg": alg,
            "n": _int_to_b64u(self.n),
            "e": _int_to_b64u(self.e),
        }

    def sign_jwt(
        self,
        payload: dict[str, object],
        *,
        header_overrides: dict[str, object] | None = None,
    ) -> str:
        header: dict[str, object] = {"alg": "RS256", "typ": "JWT", "kid": self.kid}
        if header_overrides:
            header.update(header_overrides)
        header_b64 = _b64u(
            json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        payload_b64 = _b64u(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        digest = hashlib.sha256(signing_input).digest()
        digest_info = oauth._SHA256_DIGEST_INFO_PREFIX + digest
        ps_len = self.k - len(digest_info) - 3
        em = b"\x00\x01" + (b"\xff" * ps_len) + b"\x00" + digest_info
        sig_int = pow(int.from_bytes(em, "big"), self.d, self.n)
        sig_b64 = _b64u(sig_int.to_bytes(self.k, "big"))
        return f"{header_b64}.{payload_b64}.{sig_b64}"


# Deterministic 2048-bit & 1024-bit prime offsets (zero embedded key material).
_BASE_1024 = 3 << 1022
_KEY_1 = _RsaTestKey(kid="key-1", p=_BASE_1024 + 1037, q=_BASE_1024 + 102799)
_KEY_2 = _RsaTestKey(kid="key-2", p=_BASE_1024 + 200921, q=_BASE_1024 + 300451)
_BASE_512 = 3 << 510
_WEAK_KEY = _RsaTestKey(kid="weak-1", p=_BASE_512 + 761, q=_BASE_512 + 10097)


# Independent OpenSSL-computed 2048-bit RS256 Known-Answer Test (KAT) vector
# (public modulus n, e=65537, and signature computed by `openssl dgst -sha256 -sign`
# without touching production `_SHA256_DIGEST_INFO_PREFIX`; throwaway private key discarded).
_OPENSSL_KAT_N_HEX = (
    "a1145d069f1176ed093011c84405aae979fe45373fa5918eb8737d8230f23e59"
    "9f451109d58aa73a7d60bc8533fc299d4e4720297b8e2f10d8be53b58706da15"
    "54d784dd872f876c750ef7226d9cdff34e582d7d62aa72c409488319d7ec6d10"
    "6637d58e540a5ee1e96947e70eea460185d5abee23d93477e4fb556470e761bd"
    "617ade4b4484c5b89ed5ac9a03c774d542b6070d4ad57c2d3770565e9adf81f5"
    "31418fc3515d024bbb87496eceae57c2068717abdb03b148de9e8b320c86a6b9"
    "b5621162697d4726140cb2a8b8fd14392c1dfb126343e56945e805e5ed18ee27"
    "d46f06fb0fa1b0e14902ab873e0f255862a3f8c188210b19283a142f3f1e42f9"
)
_OPENSSL_KAT_SIG_HEX = (
    "09c4a7ff7e5d70df888df8bfda448a2f32807a177cd163fa89dfca1150509d72"
    "de4eff64687a3263c084291380e1211e2cb4fb30620740da907edca38a70f18b"
    "42658d9d79c2494b2b371061965adab6c12d6a3f879878471eb54f867ce8b157"
    "696e461984d182e1f7de50e6cc3ae8ba1c744a53bd46dbf4600e4df49693a94f"
    "8af7ecdf55f6b9236c703fd64ba07ac02b4d5dfa34dc27221166940190ac9c77"
    "419be23299bc57c7b8cc9dbe72527c0b14bfeeb9ca381a6dddbc97065b407e82"
    "e0fac493215566824b2d9c3d234b5b4d3c1b1257d555403e46faf0ac3edb21e2"
    "f3f8a2e93bed71f756fd05da16f48beffe4a23256a5e2a877ce88348c336e43c"
)


class _MockIdpServer:
    """Real loopback HTTP server simulating OpenAI OAuth token/revoke/JWKS endpoints."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.token_requests: list[dict[str, str]] = []
        self.revoke_requests: list[dict[str, str]] = []
        self.jwks_requests: int = 0
        self.jwks_keys: list[dict[str, str]] = [_KEY_1.to_jwk()]
        self.jwks_status: int = 200
        self.jwks_raw_body: bytes | None = None
        self.jwks_hook: Callable[[], None] | None = None
        self.token_handler = self._default_token_handler
        self.revoke_handler = self._default_revoke_handler
        self._server = HTTPServer(("127.0.0.1", 0), self._make_handler())
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()
        port = self._server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        self.endpoints = oauth.OAuthEndpoints(
            issuer=oauth.ISSUER,
            authorize_url=f"{base}/api/accounts/authorize",
            token_url=f"{base}/api/accounts/oauth/token",
            revoke_url=f"{base}/api/accounts/oauth/revoke",
            jwks_url=f"{base}/.well-known/jwks.json",
            resource=oauth.DEFAULT_RESOURCE,
        )

    def _default_token_handler(self, form: dict[str, str]) -> tuple[int, dict[str, object]]:
        return 500, {"error": "unconfigured"}

    def _default_revoke_handler(self, form: dict[str, str]) -> tuple[int, dict[str, object]]:
        return 200, {"revoked": True}

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        idp = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _reply(self, code: int, body: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/.well-known/jwks.json":
                    with idp.lock:
                        idp.jwks_requests += 1
                        status = idp.jwks_status
                        raw = idp.jwks_raw_body
                        keys = list(idp.jwks_keys)
                        hook = idp.jwks_hook
                    if hook is not None:
                        hook()
                    body = (
                        raw
                        if raw is not None
                        else json.dumps({"keys": keys}).encode("utf-8")
                    )
                    self._reply(status, body)
                    return
                self._reply(404, b'{"error":"not_found"}')

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8")
                parsed = {
                    k: v[0]
                    for k, v in urllib.parse.parse_qs(raw_body, keep_blank_values=True).items()
                }
                if self.path == "/api/accounts/oauth/token":
                    with idp.lock:
                        idp.token_requests.append(parsed)
                    code, payload = idp.token_handler(parsed)
                    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                    self._reply(code, body)
                    return
                if self.path == "/api/accounts/oauth/revoke":
                    with idp.lock:
                        idp.revoke_requests.append(parsed)
                    code, payload = idp.revoke_handler(parsed)
                    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                    self._reply(code, body)
                    return
                self._reply(404, b'{"error":"not_found"}')

        return _Handler

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _http_get(url: str) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8")
            headers = dict(exc.headers.items())
            code = exc.code
        finally:
            exc.close()
        return code, headers, body


class TestOpenAIOAuthIsolationAndHelpers(unittest.TestCase):
    def test_zero_business_module_imports(self) -> None:
        src_path = Path(oauth.__file__).resolve()
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        stdlib = set(sys.stdlib_module_names) | {"__future__"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], stdlib)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    self.assertIn((node.module or "").split(".")[0], stdlib)
                else:
                    self.assertEqual(node.level, 1)
                    self.assertTrue(
                        (node.module or "").startswith("_vendor.py_zerokit."),
                        f"Unexpected package import: {node.module}",
                    )

    def test_constants_and_repr_redaction(self) -> None:
        self.assertEqual(oauth.ISSUER, "https://auth.openai.com")
        self.assertEqual(oauth.DEFAULT_RESOURCE, "https://api.openai.com/v1")
        self.assertEqual(oauth.REQUIRED_SCOPE, "chatgpt.tokens.use.direct")
        res = oauth.AccessTokenResult(
            access_token="super-secret-access-token",
            profile="default",
            account_sub="user-1",
            expires_at=1700003600,
        )
        self.assertNotIn("super-secret-access-token", repr(res))
        self.assertIn("<redacted>", repr(res))
        cb_payload = oauth._CallbackPayload(code="super-secret-auth-code", client_id="app_1")
        self.assertNotIn("super-secret-auth-code", repr(cb_payload))

    def test_pkce_rfc7636_vector_and_generation(self) -> None:
        # RFC 7636 Appendix B test vector.
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        expected = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        computed = oauth._b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
        self.assertEqual(computed, expected)

        gen_v, gen_c = oauth._generate_pkce_pair()
        self.assertGreaterEqual(len(gen_v), 43)
        self.assertLessEqual(len(gen_v), 128)
        self.assertEqual(
            gen_c,
            oauth._b64url_encode(hashlib.sha256(gen_v.encode("ascii")).digest()),
        )

    def test_small_helpers(self) -> None:
        self.assertEqual(oauth._validate_profile_name("work_1-prod.a"), "work_1-prod.a")
        for bad in ("", ".", "..", "a/b", "bad space", "x" * 65):
            with self.assertRaises(oauth.OAuthStorageError):
                oauth._validate_profile_name(bad)

        self.assertEqual(oauth._mask_client_id(""), "")
        self.assertEqual(oauth._mask_client_id("abcd"), "...")
        self.assertEqual(oauth._mask_client_id("abcdef"), "ab...")
        self.assertEqual(oauth._mask_client_id("app_1234567890"), "app_1234...")

        self.assertEqual(oauth._mask_email("alice@example.com"), "a***@example.com")
        self.assertEqual(oauth._mask_email("invalid"), "")
        self.assertEqual(oauth._mask_email("@example.com"), "")

        self.assertEqual(oauth._parse_timestamp(1700000000), 1700000000)
        self.assertEqual(oauth._parse_timestamp(1700000000000), 1700000000)
        self.assertEqual(oauth._parse_timestamp("1700000000"), 1700000000)
        self.assertEqual(oauth._parse_timestamp("1700000000.5"), 1700000000)
        self.assertEqual(oauth._parse_timestamp("2026-01-01T00:00:00Z"), 1767225600)
        self.assertEqual(oauth._parse_timestamp("2026-01-01T00:00:00"), 1767225600)
        self.assertEqual(oauth._parse_timestamp("not-a-date"), 0)
        self.assertEqual(oauth._parse_timestamp(True), 0)
        self.assertEqual(oauth._parse_timestamp(-10), 0)
        self.assertEqual(oauth._parse_timestamp(""), 0)
        self.assertEqual(oauth._parse_timestamp([]), 0)
        for bad_ts in (
            float("nan"),
            float("inf"),
            float("-inf"),
            "nan",
            "inf",
            "-inf",
            "1e500",
            10**400,
            10**20,
            "9" * 200,
            1e20,
        ):
            self.assertEqual(oauth._parse_timestamp(bad_ts), 0, repr(bad_ts))

        self.assertEqual(oauth._parse_expires_in("3600"), 3600)
        self.assertEqual(oauth._parse_expires_in(3600.9), 3600)
        self.assertEqual(oauth._parse_expires_in(True, default=123), 123)
        self.assertEqual(oauth._parse_expires_in("bad", default=123), 123)
        self.assertEqual(oauth._parse_expires_in(-5), 0)
        for bad_exp in (
            float("nan"),
            float("inf"),
            float("-inf"),
            "nan",
            "inf",
            "-inf",
            "1e500",
            10**400,
            -(10**400),
            10**15,
            "9" * 100,
            [],
        ):
            self.assertEqual(oauth._parse_expires_in(bad_exp, default=123), 123, repr(bad_exp))

        self.assertEqual(oauth._sanitize_error_code("Invalid_Grant"), "invalid_grant")
        self.assertEqual(oauth._sanitize_error_code("bad value with spaces", "fallback"), "fallback")
        self.assertEqual(oauth._sanitize_error_code("unlisted_secret_token", "fallback"), "fallback")
        self.assertEqual(oauth._sanitize_error_code(None, "fallback"), "fallback")

        self.assertFalse(oauth._has_required_scope(""))
        self.assertFalse(oauth._has_required_scope("   "))
        self.assertFalse(oauth._has_required_scope("openid profile"))
        self.assertTrue(oauth._has_required_scope(f"openid {oauth.REQUIRED_SCOPE}"))
        self.assertEqual(oauth._parse_timestamp("1969-01-01T00:00:00Z"), 0)

        self.assertEqual(oauth._effective_url_port(urllib.parse.urlsplit("http://example.com/a")), 80)
        self.assertEqual(oauth._effective_url_port(urllib.parse.urlsplit("https://example.com/a")), 443)
        self.assertIsNone(oauth._effective_url_port(urllib.parse.urlsplit("ftp://example.com/a")))

        self.assertEqual(oauth._find_line_break(b"abc"), -1)
        self.assertEqual(oauth._find_line_break(b"ab\ncd"), 2)
        self.assertEqual(oauth._find_line_break(b"ab\rcd"), 2)
        self.assertEqual(oauth._find_line_break(b"ab\r\ncd"), 2)
        self.assertEqual(oauth._find_line_break(b"ab\n\rcd"), 2)

        with self.assertRaises(ValueError):
            oauth._decode_jwt_parts(123)  # type: ignore[arg-type]
        arr_b64 = _b64u(b"[]")
        obj_b64 = _b64u(b"{}")
        with self.assertRaises(ValueError):
            oauth._decode_jwt_parts(f"{arr_b64}.{obj_b64}.{_b64u(b's')}")
        with self.assertRaises(ValueError):
            oauth._decode_jwt_parts(f"{obj_b64}.{arr_b64}.{_b64u(b's')}")

        self.assertIsNone(oauth._parse_rsa_jwk({"kty": "RSA", "n": 123, "e": "AQAB"}))
        self.assertFalse(
            oauth._verify_rs256_signature(b"msg", b"\x01" * 10, n=(1 << 80) - 1, e=3, k=10)
        )

        # _best_effort_revoke skips network when token/client_id absent or dynamic_agent_client.
        called = False

        def _should_not_call(*_args: object) -> tuple[int, bytes]:
            nonlocal called
            called = True
            return 200, b"{}"

        for cid, tok in (("", "t"), ("app_1", ""), (oauth.DYNAMIC_CLIENT_ID, "t")):
            ok, err = oauth._best_effort_revoke(
                revoke_url="http://127.0.0.1:1/revoke",
                client_id=cid,
                token=tok,
                token_type_hint="refresh_token",
                timeout_sec=1.0,
                http_request_fn=_should_not_call,
            )
            self.assertEqual((ok, err), (False, ""))
        self.assertFalse(called)

        # _post_form_json handles non-dict JSON and invalid JSON payloads gracefully.
        sc1, p1, _ = oauth._post_form_json(
            "http://127.0.0.1:1/t",
            {"a": "1"},
            timeout_sec=1.0,
            http_request_fn=lambda *_a: (200, b"[]"),
        )
        self.assertEqual((sc1, p1), (200, None))
        sc2, p2, _ = oauth._post_form_json(
            "http://127.0.0.1:1/t",
            {"a": "1"},
            timeout_sec=1.0,
            http_request_fn=lambda *_a: (502, b"bad gateway"),
        )
        self.assertEqual((sc2, p2), (502, None))

        # Additional _extract_oauth_error_code fallthrough branches.
        self.assertEqual(
            oauth._extract_oauth_error_code(400, json.dumps({"error": {"code": ""}}).encode()),
            "http_400",
        )
        self.assertEqual(
            oauth._extract_oauth_error_code(
                400,
                json.dumps(
                    {"error": "bad_request", "error_code": "invalid_request", "error_description": 123}
                ).encode(),
            ),
            "bad_request",
        )
        self.assertEqual(
            oauth._extract_oauth_error_code(
                400,
                json.dumps(
                    {"error": "bad_request", "error_description": "something unrelated"}
                ).encode(),
            ),
            "bad_request",
        )
        self.assertEqual(
            oauth._extract_oauth_error_code(400, json.dumps({"other": "x"}).encode()),
            "http_400",
        )

        # Callback query missing code/error and bare '?' paste.
        self.assertIsNone(oauth._parse_callback_query("state=s", expected_state="s"))
        self.assertIsNone(oauth._parse_callback_query("state=s&code=", expected_state="s"))
        self.assertIsNone(oauth._parse_pasted_callback_url("?", expected_state="s"))

    def test_python39_import_compat_no_runtime_pep604_unions(self) -> None:
        # HttpRequestFn must use typing.Optional[bytes] (not runtime PEP 604 `bytes | None`).
        args = typing.get_args(oauth.HttpRequestFn)
        self.assertEqual(len(args), 2)
        param_types = args[0]
        self.assertEqual(len(param_types), 5)
        body_type = param_types[3]
        valid_origins = {typing.Union}
        if hasattr(types, "UnionType"):
            valid_origins.add(types.UnionType)
        self.assertIn(typing.get_origin(body_type), valid_origins)
        self.assertEqual(set(typing.get_args(body_type)), {bytes, type(None)})

        # AST audit: no runtime (non-annotation) PEP 604 union with None / type names.
        src_path = Path(oauth.__file__).resolve()
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        runtime_type_unions: list[tuple[int, str]] = []

        def _is_type_like_operand(expr: ast.AST) -> bool:
            if isinstance(expr, ast.Constant) and expr.value is None:
                return True
            if isinstance(expr, ast.Name) and expr.id in (
                "str",
                "bytes",
                "int",
                "float",
                "bool",
                "dict",
                "list",
                "tuple",
                "set",
                "Path",
                "Any",
            ):
                return True
            return False

        def _visit_runtime(node: ast.AST) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    _visit_runtime(dec)
                for default in node.args.defaults:
                    _visit_runtime(default)
                for kw_default in node.args.kw_defaults:
                    if kw_default is not None:
                        _visit_runtime(kw_default)
                for stmt in node.body:
                    _visit_runtime(stmt)
                return
            if isinstance(node, ast.AnnAssign):
                _visit_runtime(node.target)
                if node.value is not None:
                    _visit_runtime(node.value)
                return
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                if _is_type_like_operand(node.left) or _is_type_like_operand(node.right):
                    runtime_type_unions.append((node.lineno, ast.unparse(node)))
            for child in ast.iter_child_nodes(node):
                _visit_runtime(child)

        _visit_runtime(tree)
        self.assertEqual(runtime_type_unions, [])

    def test_default_open_browser_platform_branches(self) -> None:
        fake_ok = mock.Mock(returncode=0)
        with (
            mock.patch.object(oauth.sys, "platform", "darwin"),
            mock.patch.object(oauth.subprocess, "run", return_value=fake_ok) as run_mock,
        ):
            self.assertTrue(oauth._default_open_browser("https://auth.openai.com/x"))
            self.assertEqual(run_mock.call_args.args[0], ["/usr/bin/open", "https://auth.openai.com/x"])

        with (
            mock.patch.object(oauth.sys, "platform", "linux"),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            self.assertFalse(oauth._default_open_browser("https://auth.openai.com/x"))

        with (
            mock.patch.object(oauth.sys, "platform", "linux"),
            mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=True),
            mock.patch.object(oauth.shutil, "which", return_value=None),
        ):
            self.assertFalse(oauth._default_open_browser("https://auth.openai.com/x"))

        with (
            mock.patch.object(oauth.sys, "platform", "linux"),
            mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=True),
            mock.patch.object(oauth.shutil, "which", return_value="/usr/bin/xdg-open"),
            mock.patch.object(oauth.subprocess, "run", return_value=fake_ok) as run_mock,
        ):
            self.assertTrue(oauth._default_open_browser("https://auth.openai.com/x"))
            self.assertEqual(
                run_mock.call_args.args[0],
                ["/usr/bin/xdg-open", "https://auth.openai.com/x"],
            )

        with (
            mock.patch.object(oauth.sys, "platform", "darwin"),
            mock.patch.object(oauth.subprocess, "run", side_effect=OSError("no open")),
        ):
            self.assertFalse(oauth._default_open_browser("https://auth.openai.com/x"))

        with (
            mock.patch.object(oauth.sys, "platform", "freebsd"),
            mock.patch.object(oauth.os, "name", "posix"),
        ):
            self.assertFalse(oauth._default_open_browser("https://auth.openai.com/x"))

        # Reject non-http(s) URLs and malformed URLs before invoking any launcher.
        self.assertFalse(oauth._default_open_browser("file:///etc/passwd"))
        self.assertFalse(oauth._default_open_browser("javascript:alert(1)"))
        self.assertFalse(oauth._default_open_browser("http://[::1"))

        # Windows: prefer os.startfile(url), falling back to webbrowser.open(url) on failure/absence.
        startfile_ok = mock.Mock()
        with (
            mock.patch.object(oauth.sys, "platform", "win32"),
            mock.patch.object(oauth.os, "name", "nt"),
            mock.patch.object(os, "startfile", startfile_ok, create=True),
            mock.patch("webbrowser.open") as wb_open,
        ):
            self.assertTrue(oauth._default_open_browser("https://auth.openai.com/x"))
            startfile_ok.assert_called_once_with("https://auth.openai.com/x")
            wb_open.assert_not_called()

        startfile_fail = mock.Mock(side_effect=OSError("no association"))
        with (
            mock.patch.object(oauth.sys, "platform", "win32"),
            mock.patch.object(oauth.os, "name", "nt"),
            mock.patch.object(os, "startfile", startfile_fail, create=True),
            mock.patch("webbrowser.open", return_value=True) as wb_open,
        ):
            self.assertTrue(oauth._default_open_browser("https://auth.openai.com/x"))
            startfile_fail.assert_called_once_with("https://auth.openai.com/x")
            wb_open.assert_called_once_with("https://auth.openai.com/x")

        with (
            mock.patch.object(oauth.sys, "platform", "win32"),
            mock.patch.object(oauth.os, "name", "nt"),
            mock.patch.object(os, "startfile", None, create=True),
            mock.patch("webbrowser.open", side_effect=RuntimeError("no browser")),
        ):
            self.assertFalse(oauth._default_open_browser("https://auth.openai.com/x"))

    def test_401_refresh_identity_and_freshness_helpers(self) -> None:
        self.assertIn("require_401_account_sub", oauth.__all__)
        self.assertIn("is_fresh_401_token", oauth.__all__)

        # 1. require_401_account_sub: valid non-blank sub is stripped and returned.
        self.assertEqual(
            oauth.require_401_account_sub(profile="work", account_sub="  sub-123  "),
            "sub-123",
        )

        # 2. require_401_account_sub: empty / whitespace sub raises missing_account_sub with login_cmd.
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_cmd:
            oauth.require_401_account_sub(
                profile="work",
                account_sub="   ",
                login_cmd="agent-voice-input auth login --profile work",
            )
        self.assertEqual(ctx_cmd.exception.code, "missing_account_sub")
        self.assertEqual(ctx_cmd.exception.profile, "work")
        self.assertEqual(
            str(ctx_cmd.exception),
            "ChatGPT OAuth credentials are missing account identity (account_sub); "
            "refusing 401 retry — run 'agent-voice-input auth login --profile work'.",
        )

        # 3. require_401_account_sub: empty sub without login_cmd uses generic prompt and default profile.
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_default:
            oauth.require_401_account_sub(profile="  ", account_sub="")
        self.assertEqual(ctx_default.exception.code, "missing_account_sub")
        self.assertEqual(ctx_default.exception.profile, oauth.DEFAULT_PROFILE)
        self.assertEqual(
            str(ctx_default.exception),
            "ChatGPT OAuth credentials are missing account identity (account_sub); "
            "refusing 401 retry — please sign in again.",
        )

        # 4. is_fresh_401_token: cross-account switch (without and with login_cmd).
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_sw:
            oauth.is_fresh_401_token(
                profile="work",
                expected_sub="sub-a",
                actual_sub="sub-b",
                rejected_token="tok-old",
                access_token="tok-new",
            )
        self.assertEqual(ctx_sw.exception.code, "account_switched")
        self.assertEqual(ctx_sw.exception.profile, "work")
        self.assertEqual(
            str(ctx_sw.exception),
            "ChatGPT OAuth account changed during 401 refresh; refusing cross-account retry.",
        )

        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_sw_cmd:
            oauth.is_fresh_401_token(
                profile="work",
                expected_sub="sub-a",
                actual_sub="sub-b",
                rejected_token="tok-old",
                access_token="tok-new",
                login_cmd="agent-voice-input auth login --profile work",
            )
        self.assertEqual(ctx_sw_cmd.exception.code, "account_switched")
        self.assertEqual(ctx_sw_cmd.exception.profile, "work")
        self.assertEqual(
            str(ctx_sw_cmd.exception),
            "ChatGPT OAuth account changed during 401 refresh; refusing cross-account retry "
            "— run 'agent-voice-input auth login --profile work'.",
        )

        # 5. is_fresh_401_token: blank actual_sub or expected_sub raises account_switched.
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_empty_act:
            oauth.is_fresh_401_token(
                profile="",
                expected_sub="sub-a",
                actual_sub="  ",
                rejected_token="tok-old",
                access_token="tok-new",
            )
        self.assertEqual(ctx_empty_act.exception.code, "account_switched")
        self.assertEqual(ctx_empty_act.exception.profile, oauth.DEFAULT_PROFILE)

        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_empty_exp:
            oauth.is_fresh_401_token(
                profile="work",
                expected_sub="",
                actual_sub="sub-a",
                rejected_token="tok-old",
                access_token="tok-new",
            )
        self.assertEqual(ctx_empty_exp.exception.code, "account_switched")
        self.assertEqual(ctx_empty_exp.exception.profile, "work")

        # 6. is_fresh_401_token: same token, empty token, whitespace-only token, or CTL/newline token returns False.
        self.assertFalse(
            oauth.is_fresh_401_token(
                profile="default",
                expected_sub="sub-a",
                actual_sub="sub-a",
                rejected_token="tok-same",
                access_token="tok-same",
            )
        )
        for bad_tok in ("", "   ", "\t", "tok-new\n", "tok-new\r\nX-Injected: 1"):
            self.assertFalse(
                oauth.is_fresh_401_token(
                    profile="default",
                    expected_sub="sub-a",
                    actual_sub="sub-a",
                    rejected_token="tok-old",
                    access_token=bad_tok,
                ),
                repr(bad_tok),
            )

        # 7. is_fresh_401_token: matching sub (trimmed) and rotated non-empty token returns True.
        self.assertTrue(
            oauth.is_fresh_401_token(
                profile="default",
                expected_sub=" sub-a ",
                actual_sub="sub-a",
                rejected_token="tok-old",
                access_token="tok-fresh",
            )
        )


class TestRs256JwtAndJwksCache(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="oauth-jwt-")
        self.auth_dir = Path(self._tmp.name) / "auth"
        self.now = 1760000000.0
        self.base_claims: dict[str, object] = {
            "iss": oauth.ISSUER,
            "aud": "app_client_001",
            "sub": "user_abc",
            "email": "alice@example.com",
            "exp": int(self.now) + 3600,
            "iat": int(self.now),
            "nonce": "nonce-123",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rs256_valid_string_and_list_aud(self) -> None:
        tok = _KEY_1.sign_jwt(self.base_claims)
        claims = oauth._verify_rs256_jwt(
            tok,
            [_KEY_1.to_jwk()],
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_client_001",
            expected_nonce="nonce-123",
            expected_sub="user_abc",
            now=self.now,
        )
        self.assertEqual(claims["sub"], "user_abc")

        list_claims = dict(self.base_claims)
        list_claims["aud"] = ["other_aud", "app_client_001"]
        list_claims["azp"] = "app_client_001"
        tok2 = _KEY_1.sign_jwt(list_claims)
        verified = oauth._verify_rs256_jwt(
            tok2,
            [_KEY_1.to_jwk()],
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_client_001",
            now=self.now,
        )
        self.assertEqual(verified["sub"], "user_abc")

    def test_rs256_rejects_tampering_alg_none_weak_keys_and_bad_claims(self) -> None:
        tok = _KEY_1.sign_jwt(self.base_claims)
        h_b64, p_b64, s_b64 = tok.split(".")

        # Tampered signature
        sig_raw = bytearray(oauth._b64url_decode(s_b64))
        sig_raw[-1] ^= 0x01
        bad_sig_tok = f"{h_b64}.{p_b64}.{_b64u(bytes(sig_raw))}"
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._verify_rs256_jwt(
                bad_sig_tok,
                [_KEY_1.to_jwk()],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_client_001",
                now=self.now,
            )
        self.assertEqual(ctx.exception.code, "id_token_bad_sig")

        # Tampered payload
        tampered_payload = dict(self.base_claims, sub="attacker")
        tampered_p_b64 = _b64u(json.dumps(tampered_payload).encode("utf-8"))
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._verify_rs256_jwt(
                f"{h_b64}.{tampered_p_b64}.{s_b64}",
                [_KEY_1.to_jwk()],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_client_001",
                now=self.now,
            )
        self.assertEqual(ctx.exception.code, "id_token_bad_sig")

        # alg=none
        none_tok = _KEY_1.sign_jwt(self.base_claims, header_overrides={"alg": "none"})
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._verify_rs256_jwt(
                none_tok,
                [_KEY_1.to_jwk()],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_client_001",
                now=self.now,
            )
        self.assertEqual(ctx.exception.code, "id_token_alg")

        # crit extension
        crit_tok = _KEY_1.sign_jwt(self.base_claims, header_overrides={"crit": ["exp"]})
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._verify_rs256_jwt(
                crit_tok,
                [_KEY_1.to_jwk()],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_client_001",
                now=self.now,
            )
        self.assertEqual(ctx.exception.code, "id_token_crit")

        # Weak 1024-bit RSA key
        weak_tok = _WEAK_KEY.sign_jwt(self.base_claims)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._verify_rs256_jwt(
                weak_tok,
                [_WEAK_KEY.to_jwk()],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_client_001",
                now=self.now,
            )
        self.assertEqual(ctx.exception.code, "id_token_weak_key")

        # Even exponent JWK rejected
        even_jwk = dict(_KEY_1.to_jwk(), e=_int_to_b64u(2))
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._verify_rs256_jwt(
                tok,
                [even_jwk],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_client_001",
                now=self.now,
            )
        self.assertEqual(ctx.exception.code, "id_token_weak_key")

        # Claim rejections: iss, aud, azp, exp, nbf, sub, nonce, expected_sub
        bad_cases: list[tuple[dict[str, object], dict[str, object], str]] = [
            (dict(self.base_claims, iss="https://evil.example"), {}, "id_token_iss"),
            (dict(self.base_claims, aud="wrong_client"), {}, "id_token_aud"),
            (
                dict(self.base_claims, aud=["app_client_001", "other"], azp="other"),
                {},
                "id_token_aud",
            ),
            (dict(self.base_claims, exp=int(self.now) - 120), {}, "id_token_expired"),
            (dict(self.base_claims, exp="not-num"), {}, "id_token_exp"),
            (dict(self.base_claims, nbf=int(self.now) + 600), {}, "id_token_nbf"),
            (dict(self.base_claims, nbf=True), {}, "id_token_nbf"),
            (dict(self.base_claims, sub="   "), {}, "id_token_sub"),
            (dict(self.base_claims), {"expected_nonce": "other-nonce"}, "id_token_nonce"),
            (dict(self.base_claims), {"expected_sub": "other-sub"}, "sub_mismatch"),
        ]
        for claims_dict, extra_kw, expected_code in bad_cases:
            bad_tok = _KEY_1.sign_jwt(claims_dict)
            with self.assertRaises(oauth.OAuthAuthRequiredError, msg=expected_code) as ctx:
                oauth._verify_rs256_jwt(
                    bad_tok,
                    [_KEY_1.to_jwk()],
                    expected_issuer=oauth.ISSUER,
                    expected_client_id="app_client_001",
                    now=self.now,
                    **extra_kw,  # type: ignore[arg-type]
                )
            self.assertEqual(ctx.exception.code, expected_code)

        # Malformed JWT string
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._verify_rs256_jwt(
                "not.a.valid!jwt",
                [_KEY_1.to_jwk()],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_client_001",
                now=self.now,
            )
        self.assertEqual(ctx.exception.code, "id_token_malformed")

    def test_rs256_independent_openssl_kat_and_rsa_boundaries(self) -> None:
        header = {"alg": "RS256", "kid": "openssl-kat-1", "typ": "JWT"}
        payload = {
            "aud": "app_kat_client",
            "exp": 1760003600,
            "iat": 1760000000,
            "iss": oauth.ISSUER,
            "nonce": "kat-nonce-1",
            "sub": "user_kat_001",
        }
        h_b64 = _b64u(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        p_b64 = _b64u(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        sig_bytes = bytes.fromhex(_OPENSSL_KAT_SIG_HEX)
        kat_jwt = f"{h_b64}.{p_b64}.{_b64u(sig_bytes)}"
        kat_jwk = {
            "kty": "RSA",
            "kid": "openssl-kat-1",
            "use": "sig",
            "alg": "RS256",
            "n": _b64u(bytes.fromhex(_OPENSSL_KAT_N_HEX)),
            "e": _int_to_b64u(65537),
        }
        verified = oauth._verify_rs256_jwt(
            kat_jwt,
            [kat_jwk],
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_kat_client",
            expected_nonce="kat-nonce-1",
            expected_sub="user_kat_001",
            now=1760000000.0,
        )
        self.assertEqual(verified["sub"], "user_kat_001")

        # Flipping a single bit in the OpenSSL KAT signature must fail.
        bad_sig = bytearray(sig_bytes)
        bad_sig[0] ^= 0x01
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._verify_rs256_jwt(
                f"{h_b64}.{p_b64}.{_b64u(bytes(bad_sig))}",
                [kat_jwk],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_kat_client",
                now=1760000000.0,
            )
        self.assertEqual(ctx.exception.code, "id_token_bad_sig")

        # M1/L2: RSA public key parameter boundaries.
        even_n_jwk = dict(_KEY_1.to_jwk(), n=_int_to_b64u(_KEY_1.n - 1))
        self.assertIsNone(oauth._parse_rsa_jwk(even_n_jwk))
        # Modulus > 8192 bits (1025 bytes) rejected before int conversion.
        huge_n_bytes = b"\x80" + (b"\x00" * 1023) + b"\x01"
        self.assertIsNone(oauth._parse_rsa_jwk(dict(_KEY_1.to_jwk(), n=_b64u(huge_n_bytes))))
        # Overlong base64url string for n or e rejected early.
        self.assertIsNone(oauth._parse_rsa_jwk(dict(_KEY_1.to_jwk(), n="A" * 2000)))
        self.assertIsNone(oauth._parse_rsa_jwk(dict(_KEY_1.to_jwk(), e="A" * 20)))
        # Exponent > 8 bytes (9 bytes) rejected.
        self.assertIsNone(
            oauth._parse_rsa_jwk(dict(_KEY_1.to_jwk(), e=_b64u(b"\x01" + b"\x00" * 7 + b"\x01")))
        )
        # Signature byte length mismatch (k - 1 and k + 1) and sig_int >= n rejected.
        tok = _KEY_1.sign_jwt(self.base_claims)
        th, tp, _ = tok.split(".")
        for bad_sig_bytes in (
            b"\x01" * (_KEY_1.k - 1),
            b"\x01" * (_KEY_1.k + 1),
            _KEY_1.n.to_bytes(_KEY_1.k, "big"),
            b"\xff" * _KEY_1.k,
        ):
            with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
                oauth._verify_rs256_jwt(
                    f"{th}.{tp}.{_b64u(bad_sig_bytes)}",
                    [_KEY_1.to_jwk()],
                    expected_issuer=oauth.ISSUER,
                    expected_client_id="app_client_001",
                    now=self.now,
                )
            self.assertEqual(ctx.exception.code, "id_token_bad_sig")

    def test_rs256_oidc_claim_hardening(self) -> None:
        # Strict iss equality (no trailing-slash normalization).
        bad_cases: list[tuple[dict[str, object], dict[str, object], str]] = [
            (dict(self.base_claims, iss=oauth.ISSUER + "/"), {}, "id_token_iss"),
            # azp present on single-aud token must still match client_id.
            (dict(self.base_claims, azp="other_client"), {}, "id_token_aud"),
            # Multi-element aud MUST contain matching azp.
            (dict(self.base_claims, aud=["app_client_001", "other"]), {}, "id_token_aud"),
            # exp / nbf reject NaN, Inf, overflow ints, bool.
            (dict(self.base_claims, exp=float("nan")), {}, "id_token_exp"),
            (dict(self.base_claims, exp=float("inf")), {}, "id_token_exp"),
            (dict(self.base_claims, exp=10**400), {}, "id_token_exp"),
            (dict(self.base_claims, exp=True), {}, "id_token_exp"),
            (dict(self.base_claims, nbf=float("nan")), {}, "id_token_nbf"),
            (dict(self.base_claims, nbf=float("-inf")), {}, "id_token_nbf"),
            (dict(self.base_claims, nbf=10**400), {}, "id_token_nbf"),
            # Non-ASCII external strings must not raise TypeError in compare_digest.
            (dict(self.base_claims, aud="客户_非ASCII"), {}, "id_token_aud"),
            (dict(self.base_claims, azp="客户_非ASCII"), {}, "id_token_aud"),
            (dict(self.base_claims, nonce="非ASCII_nonce"), {"expected_nonce": "nonce-123"}, "id_token_nonce"),
            (dict(self.base_claims, sub="用户_非ASCII"), {"expected_sub": "user_abc"}, "sub_mismatch"),
        ]
        for claims_dict, extra_kw, expected_code in bad_cases:
            bad_tok = _KEY_1.sign_jwt(claims_dict)
            with self.assertRaises(oauth._IdTokenVerificationError, msg=expected_code) as ctx:
                oauth._verify_rs256_jwt(
                    bad_tok,
                    [_KEY_1.to_jwk()],
                    expected_issuer=oauth.ISSUER,
                    expected_client_id="app_client_001",
                    now=self.now,
                    **extra_kw,  # type: ignore[arg-type]
                )
            self.assertEqual(ctx.exception.code, expected_code)

        # Matching non-ASCII sub/nonce/aud/azp succeeds cleanly.
        unicode_claims = dict(
            self.base_claims,
            aud="客户端_01",
            azp="客户端_01",
            sub="用户_01",
            nonce="随机数_01",
        )
        ok_tok = _KEY_1.sign_jwt(unicode_claims)
        verified = oauth._verify_rs256_jwt(
            ok_tok,
            [_KEY_1.to_jwk()],
            expected_issuer=oauth.ISSUER,
            expected_client_id="客户端_01",
            expected_nonce="随机数_01",
            expected_sub="用户_01",
            now=self.now,
        )
        self.assertEqual(verified["sub"], "用户_01")

    def test_jwks_24h_cache_and_kid_rotation(self) -> None:
        idp = _MockIdpServer()
        self.addCleanup(idp.close)

        tok1 = _KEY_1.sign_jwt(self.base_claims)
        oauth._verify_id_token_with_jwks(
            self.auth_dir,
            tok1,
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_client_001",
            jwks_url=idp.endpoints.jwks_url,
            timeout_sec=5.0,
            now=self.now,
        )
        self.assertEqual(idp.jwks_requests, 1)
        cache_path = self.auth_dir / oauth.JWKS_CACHE_FILENAME
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.lstat(cache_path).st_mode), 0o600)
        else:
            self.assertTrue(oauth._is_mode_private(os.lstat(cache_path).st_mode, cache_path))

        # Second call within 24h hits cache (no network fetch).
        oauth._verify_id_token_with_jwks(
            self.auth_dir,
            tok1,
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_client_001",
            jwks_url=idp.endpoints.jwks_url,
            timeout_sec=5.0,
            now=self.now + 3600,
        )
        self.assertEqual(idp.jwks_requests, 1)

        # Rotate to key-2 (missing kid in cache) -> forces immediate refresh.
        idp.jwks_keys = [_KEY_1.to_jwk(), _KEY_2.to_jwk()]
        tok2 = _KEY_2.sign_jwt(self.base_claims)
        oauth._verify_id_token_with_jwks(
            self.auth_dir,
            tok2,
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_client_001",
            jwks_url=idp.endpoints.jwks_url,
            timeout_sec=5.0,
            now=self.now + 3601,
        )
        self.assertEqual(idp.jwks_requests, 2)

        # After 24h TTL expires -> refetches JWKS.
        claims_later = dict(self.base_claims, exp=int(self.now + oauth.JWKS_CACHE_TTL_SEC + 7200))
        tok3 = _KEY_2.sign_jwt(claims_later)
        oauth._verify_id_token_with_jwks(
            self.auth_dir,
            tok3,
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_client_001",
            jwks_url=idp.endpoints.jwks_url,
            timeout_sec=5.0,
            now=self.now + oauth.JWKS_CACHE_TTL_SEC + 4000,
        )
        self.assertEqual(idp.jwks_requests, 3)

        # Corrupt cache file is safely ignored and refetched.
        cache_path.write_text("{corrupt", encoding="utf-8")
        oauth._verify_id_token_with_jwks(
            self.auth_dir,
            tok3,
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_client_001",
            jwks_url=idp.endpoints.jwks_url,
            timeout_sec=5.0,
            now=self.now + oauth.JWKS_CACHE_TTL_SEC + 4010,
        )
        self.assertEqual(idp.jwks_requests, 4)

        # Non-dict root, invalid metadata, and oversized cache files are also ignored & refetched.
        for bad_cache in (
            "[]",
            json.dumps({"fetched_at": 0, "keys": [_KEY_2.to_jwk()]}),
            json.dumps({"fetched_at": int(self.now), "keys": "not-a-list"}),
            " " * (oauth._MAX_STORE_BYTES + 16),
        ):
            cache_path.write_text(bad_cache, encoding="utf-8")
            before = idp.jwks_requests
            oauth._verify_id_token_with_jwks(
                self.auth_dir,
                tok3,
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_client_001",
                jwks_url=idp.endpoints.jwks_url,
                timeout_sec=5.0,
                now=self.now + oauth.JWKS_CACHE_TTL_SEC + 4020,
            )
            self.assertEqual(idp.jwks_requests, before + 1)

    def test_rs256_kid_aud_and_nbf_edge_cases(self) -> None:
        # Invalid kid header (empty string / non-string) rejected.
        for bad_kid in ("", 123):
            bad_tok = _KEY_1.sign_jwt(self.base_claims, header_overrides={"kid": bad_kid})
            with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
                oauth._verify_rs256_jwt(
                    bad_tok,
                    [_KEY_1.to_jwk()],
                    expected_issuer=oauth.ISSUER,
                    expected_client_id="app_client_001",
                    now=self.now,
                )
            self.assertEqual(ctx.exception.code, "id_token_kid")

        # Unknown kid with no matching JWK rejected.
        missing_kid_tok = _KEY_1.sign_jwt(self.base_claims, header_overrides={"kid": "unknown-kid"})
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._verify_rs256_jwt(
                missing_kid_tok,
                [_KEY_1.to_jwk()],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_client_001",
                now=self.now,
            )
        self.assertEqual(ctx.exception.code, "id_token_key_missing")

        # Non-string/empty aud rejected.
        for bad_aud in (123, [], [123]):
            bad_tok = _KEY_1.sign_jwt(dict(self.base_claims, aud=bad_aud))
            with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
                oauth._verify_rs256_jwt(
                    bad_tok,
                    [_KEY_1.to_jwk()],
                    expected_issuer=oauth.ISSUER,
                    expected_client_id="app_client_001",
                    now=self.now,
                )
            self.assertEqual(ctx.exception.code, "id_token_aud")

        # Valid past nbf succeeds cleanly.
        nbf_tok = _KEY_1.sign_jwt(dict(self.base_claims, nbf=int(self.now) - 30))
        verified = oauth._verify_rs256_jwt(
            nbf_tok,
            [_KEY_1.to_jwk()],
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_client_001",
            now=self.now,
        )
        self.assertEqual(verified["sub"], "user_abc")


class TestOpenAIOAuthEndToEndFlows(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="oauth-e2e-")
        self.auth_dir = Path(self._tmp.name) / "auth"
        self.idp = _MockIdpServer()
        self.now = 1760000000.0
        self._bg_threads: list[threading.Thread] = []
        self._bg_errors: list[BaseException] = []

    def _spawn_bg(self, fn: Callable[[], None]) -> threading.Thread:
        def _runner() -> None:
            try:
                fn()
            except BaseException as exc:
                self._bg_errors.append(exc)

        thread = threading.Thread(target=_runner, daemon=True)
        self._bg_threads.append(thread)
        thread.start()
        return thread

    def _join_bg_threads(self) -> None:
        threads = list(self._bg_threads)
        self._bg_threads.clear()
        for thread in threads:
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive(), "Background callback thread did not finish")
        errors = list(self._bg_errors)
        self._bg_errors.clear()
        self.assertEqual(errors, [])

    def tearDown(self) -> None:
        try:
            self._join_bg_threads()
        finally:
            self.idp.close()
            self._tmp.cleanup()

    def _make_id_token(
        self,
        *,
        client_id: str = "app_issued_001",
        sub: str = "user_alpha",
        email: str = "alpha@example.com",
        nonce: str | None = None,
        exp: int | None = None,
        key: _RsaTestKey = _KEY_1,
    ) -> str:
        payload: dict[str, object] = {
            "iss": oauth.ISSUER,
            "aud": client_id,
            "sub": sub,
            "email": email,
            "exp": int(self.now) + 3600 if exp is None else exp,
            "iat": int(self.now),
        }
        if nonce is not None:
            payload["nonce"] = nonce
        return key.sign_jwt(payload)

    def _run_login(
        self,
        *,
        profile: str = "default",
        new_account: bool = False,
        issued_client_id: str | None = "app_issued_001",
        sub: str = "user_alpha",
        email: str = "alpha@example.com",
        scope: str = oauth.DEFAULT_SCOPES,
        access_token: str = "tok_access_1",
        refresh_token: str = "tok_refresh_1",
        token_type: str = "Bearer",
        send_noise_requests: bool = False,
        override_nonce: str | None = None,
        captured_auth_params: list[dict[str, str]] | None = None,
        earliest_refresh_at: int | None = None,
    ) -> oauth.LoginResult:
        state_holder: dict[str, str] = {}
        noise_results: list[tuple[int, dict[str, str], str]] = []

        def _token_handler(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            # Validate PKCE S256 verifier against challenge captured from authorize URL.
            expected_challenge = state_holder["code_challenge"]
            actual_challenge = oauth._b64url_encode(
                hashlib.sha256(form["code_verifier"].encode("ascii")).digest()
            )
            if actual_challenge != expected_challenge:
                return 400, {"error": "invalid_grant"}
            cid = form["client_id"]
            tok_nonce = state_holder["nonce"] if override_nonce is None else override_nonce
            payload: dict[str, object] = {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": self._make_id_token(
                    client_id=cid, sub=sub, email=email, nonce=tok_nonce
                ),
                "expires_in": 3600,
                "scope": scope,
                "token_type": token_type,
            }
            if earliest_refresh_at is not None:
                payload["earliest_refresh_at"] = earliest_refresh_at
            return 200, payload

        self.idp.token_handler = _token_handler

        def _open_browser(url: str) -> bool:
            parsed = urllib.parse.urlsplit(url)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            state_holder.update(q)
            if captured_auth_params is not None:
                captured_auth_params.append(q)
            redirect_uri = q["redirect_uri"]
            self.assertTrue(redirect_uri.startswith("http://127.0.0.1:"))
            self.assertNotIn("localhost", redirect_uri)

            def _deliver() -> None:
                base = redirect_uri.split(oauth.CALLBACK_PATH)[0]
                if send_noise_requests:
                    noise_results.append(_http_get(f"{base}/favicon.ico"))
                    noise_results.append(
                        _http_get(f"{redirect_uri}?state=WRONG_STATE&code=SHOULD_NOT_REFLECT")
                    )
                cb_params: dict[str, str] = {"state": q["state"], "code": "code_xyz"}
                if issued_client_id is not None:
                    cb_params["client_id"] = issued_client_id
                cb_url = f"{redirect_uri}?{urllib.parse.urlencode(cb_params)}"
                noise_results.append(_http_get(cb_url))

            self._spawn_bg(_deliver)
            return True

        res = oauth.login(
            self.auth_dir,
            profile=profile,
            new_account=new_account,
            endpoints=self.idp.endpoints,
            open_browser_fn=_open_browser,
            notify_fn=lambda _m: None,
            allow_stdin_paste=False,
            now_fn=lambda: self.now,
        )
        self._join_bg_threads()
        if send_noise_requests:
            self.assertEqual(noise_results[0][0], 404)
            self.assertEqual(noise_results[1][0], 400)
            self.assertNotIn("WRONG_STATE", noise_results[1][2])
            self.assertNotIn("SHOULD_NOT_REFLECT", noise_results[1][2])
            self.assertEqual(noise_results[2][0], 200)
            self.assertEqual(noise_results[2][1].get("Cache-Control"), "no-store")
            self.assertNotIn("<script", noise_results[2][2].lower())
            self.assertNotIn("code_xyz", noise_results[2][2])
        return res

    def _assert_urn_uuid4(self, value: str) -> None:
        self.assertTrue(value.startswith("urn:uuid:"), f"Expected urn:uuid: prefix, got {value!r}")
        raw_uuid = value[len("urn:uuid:") :]
        parsed = uuid.UUID(raw_uuid)
        self.assertEqual(parsed.version, 4)
        self.assertEqual(value, f"urn:uuid:{parsed}")

    def test_loopback_login_repeat_reuse_and_new_account(self) -> None:
        captured: list[dict[str, str]] = []
        res1 = self._run_login(send_noise_requests=True, captured_auth_params=captured)
        self.assertEqual(res1.profile, "default")
        self.assertEqual(res1.account_sub, "user_alpha")
        self.assertEqual(res1.account_email_masked, "a***@example.com")
        self.assertFalse(res1.reused_client)

        # First login uses dynamic_agent_client + agent_name_hint + urn:uuid:<uuid4> ext_agent_host_id.
        self.assertEqual(captured[0]["client_id"], oauth.DYNAMIC_CLIENT_ID)
        self.assertEqual(captured[0]["agent_name_hint"], oauth.DEFAULT_APP_NAME)
        self._assert_urn_uuid4(captured[0]["ext_agent_host_id"])
        self.assertEqual(captured[0]["resource"], oauth.DEFAULT_RESOURCE)
        raw_store1 = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(
            raw_store1["profiles"]["default"]["ext_agent_host_id"],
            captured[0]["ext_agent_host_id"],
        )

        # Verify directory/file permissions.
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.lstat(self.auth_dir).st_mode), 0o700)
        else:
            self.assertTrue(oauth._is_mode_private(os.lstat(self.auth_dir).st_mode, self.auth_dir))
        for fname in (
            oauth.STORE_FILENAME,
            oauth.JWKS_CACHE_FILENAME,
            oauth.STORE_LOCK_FILENAME,
            oauth.LOGIN_LOCK_FILENAME,
        ):
            p = self.auth_dir / fname
            self.assertTrue(p.is_file(), fname)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(os.lstat(p).st_mode), 0o600, fname)
            else:
                self.assertTrue(oauth._is_mode_private(os.lstat(p).st_mode, p), fname)

        # Repeat login reuses issued client_id and MUST omit agent_name_hint.
        res2 = self._run_login(issued_client_id=None, captured_auth_params=captured)
        self.assertTrue(res2.reused_client)
        self.assertEqual(captured[1]["client_id"], "app_issued_001")
        self.assertNotIn("agent_name_hint", captured[1])

        # Reused-client login with missing ext_agent_host_id backfills a valid urn:uuid:<uuid4>.
        store_no_host = oauth._read_store(self.auth_dir)
        assert store_no_host is not None
        store_no_host["profiles"]["default"]["ext_agent_host_id"] = ""
        oauth._write_store(self.auth_dir, store_no_host)
        res_backfill = self._run_login(issued_client_id=None, captured_auth_params=captured)
        self.assertTrue(res_backfill.reused_client)
        self.assertEqual(captured[2]["client_id"], "app_issued_001")
        self.assertNotIn("ext_agent_host_id", captured[2])
        raw_backfill = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self._assert_urn_uuid4(raw_backfill["profiles"]["default"]["ext_agent_host_id"])

        # --new-account forces fresh dynamic registration with a new urn:uuid:<uuid4>.
        res3 = self._run_login(
            new_account=True,
            issued_client_id="app_issued_002",
            captured_auth_params=captured,
        )
        self.assertFalse(res3.reused_client)
        self.assertEqual(captured[3]["client_id"], oauth.DYNAMIC_CLIENT_ID)
        self.assertEqual(captured[3]["agent_name_hint"], oauth.DEFAULT_APP_NAME)
        self._assert_urn_uuid4(captured[3]["ext_agent_host_id"])
        self.assertNotEqual(captured[3]["ext_agent_host_id"], captured[0]["ext_agent_host_id"])
        raw_store3 = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(
            raw_store3["profiles"]["default"]["ext_agent_host_id"],
            captured[3]["ext_agent_host_id"],
        )

    def test_login_rejects_dynamic_client_id_missing_scope_and_fail_closed_id_token(self) -> None:
        # Callback returning dynamic_agent_client must be rejected.
        with self.assertRaises(oauth.OAuthLoginError):
            self._run_login(issued_client_id=oauth.DYNAMIC_CLIENT_ID)
        self.assertFalse((self.auth_dir / oauth.STORE_FILENAME).exists())

        # Callback missing client_id during dynamic registration must be rejected.
        with self.assertRaises(oauth.OAuthLoginError):
            self._run_login(issued_client_id=None)

        # Missing required scope -> revokes token and refuses to store.
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            self._run_login(scope="openid profile email offline_access")
        self.assertEqual(ctx.exception.code, "missing_scope")
        self.assertEqual(len(self.idp.revoke_requests), 1)
        self.assertFalse((self.auth_dir / oauth.STORE_FILENAME).exists())

        # Nonce mismatch on initial login -> fail-closed + revoke.
        with self.assertRaises(oauth.OAuthLoginError):
            self._run_login(override_nonce="wrong-nonce")
        self.assertEqual(len(self.idp.revoke_requests), 2)
        self.assertFalse((self.auth_dir / oauth.STORE_FILENAME).exists())

        # JWKS unavailable on initial login (with cold JWKS cache) -> fail-closed + revoke.
        jwks_cache = self.auth_dir / oauth.JWKS_CACHE_FILENAME
        if jwks_cache.exists():
            jwks_cache.unlink()
        self.idp.jwks_status = 503
        with self.assertRaises(oauth.OAuthLoginError):
            self._run_login()
        self.assertEqual(len(self.idp.revoke_requests), 3)
        self.assertFalse((self.auth_dir / oauth.STORE_FILENAME).exists())

    def test_login_manual_stdin_paste_and_concurrent_lock(self) -> None:
        if os.name == "posix":
            r_fd, w_fd = os.pipe()
            r_stream = os.fdopen(r_fd, "rb", buffering=0)
            self.addCleanup(r_stream.close)
            notices: list[str] = []
            state_holder: dict[str, str] = {}

            def _token_handler(form: dict[str, str]) -> tuple[int, dict[str, object]]:
                return 200, {
                    "access_token": "tok_pasted",
                    "refresh_token": "ref_pasted",
                    "id_token": self._make_id_token(
                        client_id=form["client_id"], nonce=state_holder["nonce"]
                    ),
                    "expires_in": 3600,
                    "scope": oauth.DEFAULT_SCOPES,
                    "token_type": "Bearer",
                }

            self.idp.token_handler = _token_handler

            def _notify(msg: str) -> None:
                notices.append(msg)
                if "http://" in msg and "state=" in msg and not state_holder:
                    url = msg.split(": ", 1)[-1].strip()
                    q = {
                        k: v[0]
                        for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()
                    }
                    state_holder.update(q)

                    def _write_paste() -> None:
                        try:
                            # First paste invalid state (must be ignored), then valid callback URL.
                            os.write(w_fd, b"http://127.0.0.1:9999/auth/callback?state=bad&code=x\n")
                            cb = (
                                f"{q['redirect_uri']}?state={q['state']}"
                                "&code=pasted_code&client_id=app_pasted_1\n"
                            )
                            os.write(w_fd, cb.encode("utf-8"))
                        finally:
                            os.close(w_fd)

                    self._spawn_bg(_write_paste)

            res = oauth.login(
                self.auth_dir,
                no_browser=True,
                endpoints=self.idp.endpoints,
                notify_fn=_notify,
                stdin_stream=r_stream,
                allow_stdin_paste=True,
                now_fn=lambda: self.now,
            )
            self._join_bg_threads()
            self.assertEqual(res.account_sub, "user_alpha")
            self.assertTrue(any("Ignored pasted input" in n for n in notices))
        else:
            oauth._ensure_auth_dir(self.auth_dir)

        # Concurrent login lock conflict fails immediately (cross-platform).
        with _zk_file_lock.acquire(
            self.auth_dir / oauth.LOGIN_LOCK_FILENAME, blocking=False, mode=0o600
        ):
            with self.assertRaises(oauth.OAuthLoginError) as ctx:
                oauth.login(
                    self.auth_dir,
                    no_browser=True,
                    endpoints=self.idp.endpoints,
                    notify_fn=lambda _m: None,
                    allow_stdin_paste=False,
                )
            self.assertIn("already in progress", str(ctx.exception))

    def test_login_oauth_error_timeout_and_cancel(self) -> None:
        # OAuth error callback
        def _send_err(url: str) -> bool:
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
            cb = f"{q['redirect_uri']}?state={q['state']}&error=access_denied"
            self._spawn_bg(lambda: (_http_get(cb), None)[1])
            return True

        with self.assertRaises(oauth.OAuthLoginError) as ctx:
            oauth.login(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                open_browser_fn=_send_err,
                notify_fn=lambda _m: None,
                allow_stdin_paste=False,
            )
        self._join_bg_threads()
        self.assertIn("access_denied", str(ctx.exception))

        # Timeout
        with self.assertRaises(oauth.OAuthLoginError) as ctx:
            oauth.login(
                self.auth_dir,
                no_browser=True,
                timeout_sec=0.05,
                endpoints=self.idp.endpoints,
                notify_fn=lambda _m: None,
                allow_stdin_paste=False,
            )
        self.assertIn("timed out", str(ctx.exception))

        # Cancel check
        with self.assertRaises(oauth.OAuthCancelledError):
            oauth.login(
                self.auth_dir,
                no_browser=True,
                endpoints=self.idp.endpoints,
                notify_fn=lambda _m: None,
                allow_stdin_paste=False,
                cancel_check=lambda: True,
            )

    def test_double_checked_locking_prevents_concurrent_refresh_reuse(self) -> None:
        self._run_login(access_token="tok_v1", refresh_token="ref_v1")
        refresh_started = threading.Event()
        release_refresh = threading.Event()
        refresh_calls = 0

        def _refresh_handler(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            nonlocal refresh_calls
            refresh_calls += 1
            refresh_started.set()
            release_refresh.wait(timeout=5.0)
            if form["refresh_token"] != "ref_v1":
                return 400, {"error": "refresh_token_reused"}
            return 200, {
                "access_token": "tok_v2",
                "refresh_token": "ref_v2",
                "id_token": self._make_id_token(client_id=form["client_id"]),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _refresh_handler
        results: list[oauth.AccessTokenResult] = []
        errors: list[BaseException] = []
        t2_saw_old_snapshot = threading.Event()

        def _worker(wait_first: bool) -> None:
            try:
                if wait_first:
                    self.assertTrue(refresh_started.wait(timeout=5.0))

                def _clock() -> float:
                    if wait_first:
                        # Called immediately after reading old tok_v1 on the lockless fast path.
                        t2_saw_old_snapshot.set()
                    return self.now + 100

                res = oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=_clock,
                )
                results.append(res)
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_worker, args=(False,))
        t2 = threading.Thread(target=_worker, args=(True,))
        t1.start()
        t2.start()
        self.assertTrue(t2_saw_old_snapshot.wait(timeout=5.0))
        # Worker 2 has deterministically read old tok_v1 while worker 1 still holds chatgpt.lock.
        release_refresh.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(refresh_calls, 1)
        self.assertEqual(len(results), 2)
        self.assertEqual({r.access_token for r in results}, {"tok_v2"})
        self.assertEqual(sorted(r.refreshed for r in results), [False, True])

    def test_refresh_persist_first_jwks_outage_recovery_and_sub_mismatch(self) -> None:
        self._run_login(access_token="tok_v1", refresh_token="ref_v1")
        # Clear JWKS cache so refresh must contact JWKS.
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_status = 503

        observed_disk_during_jwks: list[tuple[str, str, bool]] = []

        def _assert_persisted_before_jwks() -> None:
            raw = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
            entry = raw["profiles"]["default"]
            observed_disk_during_jwks.append(
                (entry["access_token"], entry["refresh_token"], bool(entry["id_token_verify_pending"]))
            )

        self.idp.jwks_hook = _assert_persisted_before_jwks

        def _refresh_ok(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            return 200, {
                "access_token": "tok_v2",
                "refresh_token": "ref_v2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], sub="user_alpha", exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _refresh_ok

        # 1. Refresh succeeds while JWKS is down -> rotated tokens persisted BEFORE JWKS I/O + pending=True.
        r1 = oauth.get_access_token(
            self.auth_dir,
            force_refresh=True,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 10,
        )
        self.assertEqual(r1.access_token, "tok_v2")
        self.assertTrue(r1.refreshed)
        self.assertEqual(observed_disk_during_jwks, [("tok_v2", "ref_v2", True)])
        self.idp.jwks_hook = None
        raw_store = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw_store["profiles"]["default"]["refresh_token"], "ref_v2")
        self.assertTrue(raw_store["profiles"]["default"]["id_token_verify_pending"])

        token_calls_so_far = len(self.idp.token_requests)

        # 2. Next call while JWKS is still down -> verifies sub without re-refreshing.
        r2 = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 20,
        )
        self.assertEqual(r2.access_token, "tok_v2")
        self.assertFalse(r2.refreshed)
        self.assertEqual(len(self.idp.token_requests), token_calls_so_far)
        self.assertTrue(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

        # 3. JWKS recovers -> deferred verification clears pending flag without re-refreshing.
        self.idp.jwks_status = 200
        r3 = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 30,
        )
        self.assertEqual(r3.access_token, "tok_v2")
        self.assertFalse(r3.refreshed)
        self.assertEqual(len(self.idp.token_requests), token_calls_so_far)
        self.assertFalse(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

        # 4. Now simulate JWKS unreachable + mismatched sub in rotated id_token -> reauth_required!
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_status = 503

        def _refresh_wrong_sub(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            return 200, {
                "access_token": "tok_v3",
                "refresh_token": "ref_v3",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], sub="user_OTHER", exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _refresh_wrong_sub
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 40,
            )
        self.assertEqual(ctx.exception.code, "sub_mismatch")
        st = oauth.read_status(self.auth_dir)
        self.assertEqual(st["status"], "reauth_required")
        self.assertFalse(st["has_access_token"])
        self.assertFalse(st["has_refresh_token"])
        self.assertTrue(st["client_id_prefix"])  # client_id preserved

    def test_refresh_jwks_reachable_bad_sig_and_terminal_errors(self) -> None:
        # Case A: JWKS reachable but rotated id_token has bad signature -> clear + reauth_required.
        self._run_login(access_token="tok_1", refresh_token="ref_1")

        def _bad_sig_refresh(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            good_jwt = self._make_id_token(client_id=form["client_id"], exp=int(self.now) + 7200)
            h, p, s = good_jwt.split(".")
            sig = bytearray(oauth._b64url_decode(s))
            sig[0] ^= 0xFF
            return 200, {
                "access_token": "tok_2",
                "refresh_token": "ref_2",
                "id_token": f"{h}.{p}.{_b64u(bytes(sig))}",
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _bad_sig_refresh
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )
        self.assertEqual(ctx.exception.code, "id_token_bad_sig")
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

        # Case B: Terminal refresh errors -> clear tokens, preserve client_id, mark reauth_required.
        for err_payload, expected_code in (
            ({"error": "invalid_grant"}, "invalid_grant"),
            ({"error": "refresh_token_reused"}, "refresh_token_reused"),
            ({"error": {"code": "subscription_sharing_invalid_user"}}, "subscription_sharing_invalid_user"),
        ):
            self._run_login(access_token="tok_ok", refresh_token="ref_ok")
            self.idp.token_handler = lambda _form, p=err_payload: (400, p)
            with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
            self.assertEqual(ctx.exception.code, expected_code)
            raw = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
            entry = raw["profiles"]["default"]
            self.assertEqual(entry["status"], "reauth_required")
            self.assertEqual(entry["access_token"], "")
            self.assertEqual(entry["refresh_token"], "")
            self.assertEqual(entry["client_id"], "app_issued_001")

        # Case C: Missing required scope on refresh -> clear tokens + reauth_required.
        self._run_login(access_token="tok_ok2", refresh_token="ref_ok2")
        self.idp.token_handler = lambda _form: (
            200,
            {
                "access_token": "tok_noscope",
                "refresh_token": "ref_noscope",
                "expires_in": 3600,
                "scope": "openid profile",
                "token_type": "Bearer",
            },
        )
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )
        self.assertEqual(ctx.exception.code, "missing_scope")
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

        # Case D: Transient HTTP 503 leaves connected state untouched.
        self._run_login(access_token="tok_keep", refresh_token="ref_keep")
        self.idp.token_handler = lambda _form: (503, {"error": "server_error"})
        with self.assertRaises(oauth.OAuthTransientError):
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )
        st = oauth.read_status(self.auth_dir)
        self.assertEqual(st["status"], "connected")
        self.assertTrue(st["has_access_token"])

    def test_earliest_refresh_at_and_expiry_precedence_and_keepalive(self) -> None:
        # expires_at = now + 3600, earliest_refresh_at = now + 3700 (after expiry!)
        self._run_login(
            access_token="tok_ear",
            refresh_token="ref_ear",
            earliest_refresh_at=int(self.now) + 3700,
        )
        refresh_count = 0

        def _refresh_handler(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            nonlocal refresh_count
            refresh_count += 1
            return 200, {
                "access_token": f"tok_ref_{refresh_count}",
                "refresh_token": f"ref_{refresh_count}",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 20 * 86400
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _refresh_handler

        # Inside leeway window (now + 3200 >= expires_at - 600), but before earliest_refresh_at
        # AND not expired -> must NOT refresh.
        r1 = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 3200,
        )
        self.assertEqual(r1.access_token, "tok_ear")
        self.assertFalse(r1.refreshed)
        self.assertEqual(refresh_count, 0)

        # Past expiry (now + 3605 >= expires_at) even though still < earliest_refresh_at ->
        # expiry takes precedence -> MUST refresh!
        r2 = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 3605,
        )
        self.assertEqual(r2.access_token, "tok_ref_1")
        self.assertTrue(r2.refreshed)
        self.assertEqual(refresh_count, 1)

        # Keepalive < 14 days -> False (no refresh).
        self.assertFalse(
            oauth.maybe_keepalive_refresh(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 3605 + 10 * 86400,
            )
        )
        self.assertEqual(refresh_count, 1)

        # Keepalive >= 14 days -> refreshes and returns True.
        self.assertTrue(
            oauth.maybe_keepalive_refresh(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 3605 + 15 * 86400,
            )
        )
        self.assertEqual(refresh_count, 2)

        # Keepalive transient network error -> swallowed, returns False, state intact.
        self.idp.token_handler = lambda _form: (503, {"error": "unavailable"})
        self.assertFalse(
            oauth.maybe_keepalive_refresh(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 3605 + 30 * 86400,
            )
        )
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "connected")

    def test_local_first_logout_preserve_vs_forget_and_revoke_failure(self) -> None:
        self._run_login(access_token="tok_out", refresh_token="ref_out")
        lock_free_during_revoke = False
        already_cleared_during_revoke = False

        def _revoke_check(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            nonlocal lock_free_during_revoke, already_cleared_during_revoke
            # Verify local store is ALREADY cleared and lock is ALREADY released.
            raw = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
            entry = raw["profiles"]["default"]
            already_cleared_during_revoke = (
                entry["status"] == "logged_out"
                and entry["access_token"] == ""
                and entry["refresh_token"] == ""
                and entry["client_id"] == "app_issued_001"
            )
            with _zk_file_lock.acquire(
                self.auth_dir / oauth.STORE_LOCK_FILENAME, blocking=False, mode=0o600
            ):
                lock_free_during_revoke = True
            return 200, {"ok": True}

        self.idp.revoke_handler = _revoke_check
        out = oauth.logout(self.auth_dir, endpoints=self.idp.endpoints)
        self.assertTrue(out.had_tokens)
        self.assertTrue(out.revoked)
        self.assertFalse(out.forgot_client)
        self.assertTrue(already_cleared_during_revoke)
        self.assertTrue(lock_free_during_revoke)

        # Now login again and logout with forget_client=True + failing remote revoke.
        self._run_login(access_token="tok_out2", refresh_token="ref_out2")
        self.idp.revoke_handler = lambda _form: (500, {"error": "server_error"})
        out2 = oauth.logout(self.auth_dir, forget_client=True, endpoints=self.idp.endpoints)
        self.assertTrue(out2.had_tokens)
        self.assertTrue(out2.forgot_client)
        self.assertFalse(out2.revoked)
        self.assertEqual(out2.revoke_error, "server_error")
        raw2 = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw2["profiles"]["default"]["client_id"], "")
        self.assertEqual(raw2["profiles"]["default"]["ext_agent_host_id"], "")
        self.assertEqual(raw2["profiles"]["default"]["status"], "logged_out")

        # Logout when auth_dir missing returns clean no-op.
        missing_dir = Path(self._tmp.name) / "nonexistent-auth"
        noop = oauth.logout(missing_dir, endpoints=self.idp.endpoints)
        self.assertFalse(noop.had_tokens)
        self.assertFalse(missing_dir.exists())

    def test_multi_profile_status_redaction_and_single_logout(self) -> None:
        self.assertIsNone(oauth.stat_signature(self.auth_dir))
        self.assertFalse(oauth.read_status(self.auth_dir)["exists"])

        # Login profile "default" and profile "work".
        self._run_login(
            profile="default",
            issued_client_id="app_default_9999",
            sub="sub_default",
            email="default.user@example.com",
            access_token="SECRET_ACCESS_DEFAULT",
            refresh_token="SECRET_REFRESH_DEFAULT",
        )
        sig1 = oauth.stat_signature(self.auth_dir)
        self.assertIsNotNone(sig1)

        self._run_login(
            profile="work",
            issued_client_id="app_work_8888",
            sub="sub_work",
            email="work.user@corp.example",
            access_token="SECRET_ACCESS_WORK",
            refresh_token="SECRET_REFRESH_WORK",
        )
        sig2 = oauth.stat_signature(self.auth_dir)
        self.assertIsNotNone(sig2)
        self.assertNotEqual(sig1, sig2)

        # Active profile is now "work"; switching back works cleanly.
        st_active = oauth.read_status(self.auth_dir)
        self.assertEqual(st_active["active_profile"], "work")
        self.assertEqual(st_active["profiles"], ["default", "work"])
        self.assertEqual(st_active["account_sub"], "sub_work")

        # Strict secret redaction check across read_status JSON.
        raw_store = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        for prof in ("default", "work"):
            st_json = json.dumps(oauth.read_status(self.auth_dir, profile=prof))
            entry = raw_store["profiles"][prof]
            for forbidden in (
                entry["access_token"],
                entry["refresh_token"],
                entry["id_token"],
                entry["client_id"],
                entry["ext_agent_host_id"],
                entry["account_email"],
            ):
                self.assertTrue(forbidden)
                self.assertNotIn(forbidden, st_json)

        # Switch active profile and logout only "work".
        oauth.set_active_profile(self.auth_dir, "default")
        self.assertEqual(oauth.read_status(self.auth_dir)["active_profile"], "default")
        oauth.logout(self.auth_dir, profile="work", endpoints=self.idp.endpoints)
        self.assertEqual(oauth.read_status(self.auth_dir, profile="work")["status"], "logged_out")
        self.assertEqual(oauth.read_status(self.auth_dir, profile="default")["status"], "connected")
        tok = oauth.get_access_token(
            self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
        )
        self.assertEqual(tok.access_token, "SECRET_ACCESS_DEFAULT")

    @unittest.skipIf(os.name == "nt", "POSIX-only S_IMODE/symlink auth dir defense test")
    def test_posix_auth_dir_chmod_and_symlink_defenses(self) -> None:
        self._run_login(
            profile="default",
            issued_client_id="app_default_9999",
            sub="sub_default",
            email="default.user@example.com",
            access_token="SECRET_ACCESS_DEFAULT",
            refresh_token="SECRET_REFRESH_DEFAULT",
        )

        # Overly permissive auth_dir gets tightened to 0700 on next write/lock.
        os.chmod(self.auth_dir, 0o755)
        oauth.set_active_profile(self.auth_dir, "default")
        self.assertEqual(stat.S_IMODE(os.lstat(self.auth_dir).st_mode), 0o700)

        # Symlink defenses: auth_dir, chatgpt.json, chatgpt.lock.
        link_dir = Path(self._tmp.name) / "auth-symlink"
        os.symlink(self.auth_dir, link_dir)
        for fn in (
            lambda: oauth.read_status(link_dir),
            lambda: oauth.get_access_token(link_dir),
            lambda: oauth.logout(link_dir),
        ):
            with self.assertRaises(oauth.OAuthStorageError):
                fn()

        bad_store_dir = Path(self._tmp.name) / "bad-store"
        os.mkdir(bad_store_dir, 0o700)
        decoy = Path(self._tmp.name) / "decoy.json"
        decoy.write_text("{}", encoding="utf-8")
        os.symlink(decoy, bad_store_dir / oauth.STORE_FILENAME)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.read_status(bad_store_dir)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth._write_store(bad_store_dir, oauth._empty_store())

        bad_lock_dir = Path(self._tmp.name) / "bad-lock"
        os.mkdir(bad_lock_dir, 0o700)
        os.symlink(decoy, bad_lock_dir / oauth.STORE_LOCK_FILENAME)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth._acquire_lock(bad_lock_dir, oauth.STORE_LOCK_FILENAME, blocking=False)

    def test_storage_validation_and_error_edge_cases(self) -> None:
        # Missing auth_dir paths.
        missing = Path(self._tmp.name) / "absent"
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(missing)
        self.assertEqual(ctx.exception.code, "not_logged_in")
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.set_active_profile(missing, "default")
        self.assertFalse(oauth.maybe_keepalive_refresh(missing))

        # auth_dir is a regular file (not directory).
        file_path = Path(self._tmp.name) / "not-a-dir"
        file_path.write_text("x", encoding="utf-8")
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.read_status(file_path)

        # Existing empty auth_dir (no chatgpt.json yet).
        empty_dir = Path(self._tmp.name) / "empty-auth"
        oauth._ensure_auth_dir(empty_dir)
        self.assertFalse(oauth.read_status(empty_dir)["exists"])
        self.assertFalse(oauth.maybe_keepalive_refresh(empty_dir))
        self.assertFalse(oauth.logout(empty_dir, endpoints=self.idp.endpoints).had_tokens)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(empty_dir)
        self.assertEqual(ctx.exception.code, "not_logged_in")
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.set_active_profile(empty_dir, "default")

        # Corrupt JSON, wrong version, invalid active_profile, non-dict profiles, dynamic_agent_client write block.
        store_file = empty_dir / oauth.STORE_FILENAME
        for bad_text in (
            "{bad json",
            "[]",
            json.dumps({"version": 99, "active_profile": "default", "profiles": {}}),
            json.dumps({"version": 1, "active_profile": "../bad", "profiles": {}}),
            json.dumps({"version": 1, "active_profile": "default", "profiles": []}),
        ):
            store_file.write_text(bad_text, encoding="utf-8")
            if os.name == "nt":
                oauth._win32_harden_private_dacl(store_file, is_dir=False)
            with self.assertRaises(oauth.OAuthStorageError):
                oauth.read_status(empty_dir)

        store_with_dyn = oauth._empty_store()
        store_with_dyn["profiles"]["default"] = oauth._empty_profile_entry()
        store_with_dyn["profiles"]["default"]["client_id"] = oauth.DYNAMIC_CLIENT_ID
        with self.assertRaises(oauth.OAuthStorageError):
            oauth._write_store(empty_dir, store_with_dyn)

        # Status / scope / missing credentials checks in get_access_token.
        self._run_login(access_token="tok_a", refresh_token="ref_a")
        self.assertEqual(oauth.read_status(self.auth_dir, profile="missing")["status"], "not_configured")
        self.assertFalse(oauth.logout(self.auth_dir, profile="missing", endpoints=self.idp.endpoints).had_tokens)

        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(self.auth_dir, profile="missing")
        self.assertEqual(ctx.exception.code, "not_logged_in")

        # Missing required scope in persisted entry.
        store = oauth._read_store(self.auth_dir)
        assert store is not None
        store["profiles"]["default"]["scope"] = "openid profile"
        oauth._write_store(self.auth_dir, store)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(self.auth_dir)
        self.assertEqual(ctx.exception.code, "missing_scope")

        # Logged out & reauth_required states.
        store["profiles"]["default"]["scope"] = oauth.DEFAULT_SCOPES
        # Contradictory logged_out with residual tokens -> fail-closed OAuthStorageError.
        contradictory_store = json.loads(json.dumps(store))
        contradictory_store["profiles"]["default"]["status"] = "logged_out"
        oauth._write_private_json(self.auth_dir, oauth.STORE_FILENAME, contradictory_store)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.get_access_token(self.auth_dir)

        # Clean logged_out (tokens cleared) -> OAuthAuthRequiredError(code="logged_out").
        clean_logged_out = json.loads(json.dumps(store))
        oauth._clear_entry_tokens(clean_logged_out["profiles"]["default"], status="logged_out")
        oauth._write_store(self.auth_dir, clean_logged_out)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(self.auth_dir)
        self.assertEqual(ctx.exception.code, "logged_out")
        self.assertFalse(oauth.maybe_keepalive_refresh(self.auth_dir))

        store["profiles"]["default"]["status"] = "reauth_required"
        oauth._write_store(self.auth_dir, store)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(self.auth_dir)
        self.assertEqual(ctx.exception.code, "reauth_required")

        # Missing refresh_token when refresh is required -> marks reauth_required.
        store["profiles"]["default"]["status"] = "connected"
        store["profiles"]["default"]["refresh_token"] = ""
        oauth._write_store(self.auth_dir, store)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir, force_refresh=True, endpoints=self.idp.endpoints
            )
        self.assertEqual(ctx.exception.code, "reauth_required")

    def test_pending_verify_failure_and_http_error_shapes(self) -> None:
        self._run_login(access_token="tok_p", refresh_token="ref_p")

        # Pending flag with empty id_token clears cleanly.
        store = oauth._read_store(self.auth_dir)
        assert store is not None
        store["profiles"]["default"]["id_token"] = ""
        store["profiles"]["default"]["id_token_verify_pending"] = True
        oauth._write_store(self.auth_dir, store)
        res = oauth.get_access_token(
            self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
        )
        self.assertEqual(res.access_token, "tok_p")
        self.assertFalse(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

        # Pending flag with tampered id_token when JWKS is reachable -> reauth_required.
        bad_jwt = self._make_id_token(sub="user_wrong")
        store["profiles"]["default"]["id_token"] = bad_jwt
        store["profiles"]["default"]["id_token_verify_pending"] = True
        oauth._write_store(self.auth_dir, store)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
            )
        self.assertEqual(ctx.exception.code, "sub_mismatch")
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

        # Pending flag with malformed id_token while JWKS is down -> reauth_required.
        self._run_login(access_token="tok_p2", refresh_token="ref_p2")
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_status = 503
        store = oauth._read_store(self.auth_dir)
        assert store is not None
        store["profiles"]["default"]["id_token"] = "malformed.token"
        store["profiles"]["default"]["id_token_verify_pending"] = True
        oauth._write_store(self.auth_dir, store)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
            )
        self.assertEqual(ctx.exception.code, "id_token_malformed")

        # Refresh returning empty access_token -> transient error.
        self.idp.jwks_status = 200
        self._run_login(access_token="tok_p3", refresh_token="ref_p3")
        self.idp.token_handler = lambda _form: (200, {"access_token": ""})
        with self.assertRaises(oauth.OAuthTransientError):
            oauth.get_access_token(
                self.auth_dir, force_refresh=True, endpoints=self.idp.endpoints
            )

        # Network connection refused -> OAuthTransientError without leaking secrets.
        dead_endpoints = oauth.OAuthEndpoints(
            issuer=oauth.ISSUER,
            authorize_url="http://127.0.0.1:1/auth",
            token_url="http://127.0.0.1:1/token",
            revoke_url="http://127.0.0.1:1/revoke",
            jwks_url="http://127.0.0.1:1/jwks",
            resource=oauth.DEFAULT_RESOURCE,
        )
        with self.assertRaises(oauth.OAuthTransientError) as ctx:
            oauth.get_access_token(
                self.auth_dir, force_refresh=True, endpoints=dead_endpoints, timeout_sec=1.0
            )
        self.assertNotIn("ref_p3", str(ctx.exception))

        # OAuth error code parser edge cases.
        self.assertEqual(oauth._extract_oauth_error_code(500, b"plain text"), "http_500")
        self.assertEqual(oauth._extract_oauth_error_code(400, b"[]"), "http_400")
        self.assertEqual(
            oauth._extract_oauth_error_code(
                400,
                json.dumps(
                    {"error": "bad_request", "error_description": "refresh_token_expired now"}
                ).encode("utf-8"),
            ),
            "refresh_token_expired",
        )
        self.assertEqual(
            oauth._extract_oauth_error_code(400, json.dumps({"code": "token_expired"}).encode("utf-8")),
            "token_expired",
        )

        # Login argument validation & token exchange failures.
        with self.assertRaises(oauth.OAuthLoginError):
            oauth.login(self.auth_dir, port=-1, notify_fn=lambda _m: None)
        with self.assertRaises(oauth.OAuthLoginError):
            oauth.login(self.auth_dir, timeout_sec=0, notify_fn=lambda _m: None)

        # Token exchange returns HTTP 400.
        def _send_ok_cb(url: str) -> bool:
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
            cb = f"{q['redirect_uri']}?state={q['state']}&code=c1&client_id=app_new_1"
            self._spawn_bg(lambda: (_http_get(cb), None)[1])
            return True

        self.idp.token_handler = lambda _form: (400, {"error": "invalid_grant"})
        with self.assertRaises(oauth.OAuthLoginError):
            oauth.login(
                self.auth_dir,
                new_account=True,
                endpoints=self.idp.endpoints,
                open_browser_fn=_send_ok_cb,
                notify_fn=lambda _m: None,
                allow_stdin_paste=False,
            )
        self._join_bg_threads()

        # Token response missing id_token or returning dynamic_agent_client.
        for bad_tok_resp in (
            {"access_token": "a", "client_id": oauth.DYNAMIC_CLIENT_ID},
            {"access_token": "", "id_token": "x"},
            {"access_token": "a", "id_token": ""},
        ):
            self.idp.token_handler = lambda _form, r=bad_tok_resp: (200, r)
            with self.assertRaises(oauth.OAuthLoginError):
                oauth.login(
                    self.auth_dir,
                    new_account=True,
                    endpoints=self.idp.endpoints,
                    open_browser_fn=_send_ok_cb,
                    notify_fn=lambda _m: None,
                    allow_stdin_paste=False,
                )
            self._join_bg_threads()

        # JWKS malformed JSON, missing keys list, and HTTP 404 raise non-degradable protocol error.
        self.idp.jwks_raw_body = b"not-json"
        with self.assertRaises(oauth._JwksProtocolError) as ctx_proto:
            oauth._fetch_and_cache_jwks(
                self.auth_dir,
                jwks_url=self.idp.endpoints.jwks_url,
                timeout_sec=5.0,
                now=self.now,
            )
        self.assertNotIsInstance(ctx_proto.exception, oauth.OAuthTransientError)
        self.idp.jwks_raw_body = b'{"wrong": true}'
        with self.assertRaises(oauth._JwksProtocolError):
            oauth._fetch_and_cache_jwks(
                self.auth_dir,
                jwks_url=self.idp.endpoints.jwks_url,
                timeout_sec=5.0,
                now=self.now,
            )
        self.idp.jwks_raw_body = None
        self.idp.jwks_status = 404
        with self.assertRaises(oauth._JwksProtocolError):
            oauth._fetch_and_cache_jwks(
                self.auth_dir,
                jwks_url=self.idp.endpoints.jwks_url,
                timeout_sec=5.0,
                now=self.now,
            )
        self.idp.jwks_status = 429
        with self.assertRaises(oauth.OAuthTransientError):
            oauth._fetch_and_cache_jwks(
                self.auth_dir,
                jwks_url=self.idp.endpoints.jwks_url,
                timeout_sec=5.0,
                now=self.now,
            )
        self.idp.jwks_status = 200

        # Parse pasted callback URL edge cases & JWK parameter filtering.
        self.assertIsNone(oauth._parse_pasted_callback_url("", expected_state="s"))
        self.assertIsNone(oauth._parse_pasted_callback_url("ftp://x?state=s&code=1", expected_state="s"))
        self.assertIsNone(oauth._parse_pasted_callback_url("http://127.0.0.1/cb", expected_state="s"))
        parsed_q = oauth._parse_pasted_callback_url("?state=s&code=c1", expected_state="s")
        self.assertIsNotNone(parsed_q)
        assert parsed_q is not None
        self.assertEqual(parsed_q.code, "c1")

        self.assertIsNone(oauth._parse_rsa_jwk({"kty": "EC"}))
        self.assertIsNone(oauth._parse_rsa_jwk({"kty": "RSA", "use": "enc"}))
        self.assertIsNone(oauth._parse_rsa_jwk({"kty": "RSA", "alg": "RS512"}))
        self.assertIsNone(oauth._parse_rsa_jwk({"kty": "RSA", "n": "!", "e": "AQAB"}))
        # JWT without kid uses RSA fallback.
        no_kid_tok = _KEY_1.sign_jwt(
            {
                "iss": oauth.ISSUER,
                "aud": "app_1",
                "sub": "u1",
                "exp": int(self.now) + 3600,
            },
            header_overrides={"kid": None},
        )
        # Re-sign without kid key in header at all:
        h_b64 = _b64u(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8"))
        p_b64 = _b64u(
            json.dumps(
                {"iss": oauth.ISSUER, "aud": "app_1", "sub": "u1", "exp": int(self.now) + 3600}
            ).encode("utf-8")
        )
        sig_in = f"{h_b64}.{p_b64}".encode("ascii")
        d_info = oauth._SHA256_DIGEST_INFO_PREFIX + hashlib.sha256(sig_in).digest()
        em = b"\x00\x01" + (b"\xff" * (_KEY_1.k - len(d_info) - 3)) + b"\x00" + d_info
        sig_b64 = _b64u(pow(int.from_bytes(em, "big"), _KEY_1.d, _KEY_1.n).to_bytes(_KEY_1.k, "big"))
        claims_nokid = oauth._verify_rs256_jwt(
            f"{h_b64}.{p_b64}.{sig_b64}",
            [_KEY_1.to_jwk()],
            expected_issuer=oauth.ISSUER,
            expected_client_id="app_1",
            now=self.now,
        )
        self.assertEqual(claims_nokid["sub"], "u1")
        # no_kid_tok had kid=None which is treated as absent -> verify too.
        self.assertEqual(
            oauth._verify_rs256_jwt(
                no_kid_tok,
                [_KEY_1.to_jwk()],
                expected_issuer=oauth.ISSUER,
                expected_client_id="app_1",
                now=self.now,
            )["sub"],
            "u1",
        )

    def test_h1_refresh_malformed_times_and_refresh_without_access_token(self) -> None:
        self._run_login(access_token="tok_h1_1", refresh_token="ref_h1_1")

        # 1. Abnormal expires_in / earliest_refresh_at must never crash before persisting rotated refresh_token.
        def _weird_times_handler(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            return 200, {
                "access_token": "tok_h1_2",
                "refresh_token": "ref_h1_2",
                "id_token": self._make_id_token(client_id=form["client_id"], exp=int(self.now) + 7200),
                "expires_in": "inf",
                "earliest_refresh_at": "1e500",
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _weird_times_handler
        res = oauth.get_access_token(
            self.auth_dir,
            force_refresh=True,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 10,
        )
        self.assertEqual(res.access_token, "tok_h1_2")
        self.assertEqual(res.expires_at, int(self.now + 10) + 3600)
        raw = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw["profiles"]["default"]["refresh_token"], "ref_h1_2")
        self.assertEqual(raw["profiles"]["default"]["earliest_refresh_at"], 0)
        saved_host_id = raw["profiles"]["default"]["ext_agent_host_id"]
        saved_client_id = raw["profiles"]["default"]["client_id"]

        # 2. HTTP 200 returning a new refresh_token without a valid access_token -> clear tokens & reauth_required.
        self.idp.token_handler = lambda _form: (
            200,
            {"refresh_token": "ref_rotated_only", "access_token": ""},
        )
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 20,
            )
        self.assertEqual(ctx.exception.code, "invalid_refresh_response")
        raw2 = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        entry = raw2["profiles"]["default"]
        self.assertEqual(entry["status"], "reauth_required")
        self.assertEqual(entry["access_token"], "")
        self.assertEqual(entry["refresh_token"], "")
        self.assertEqual(entry["client_id"], saved_client_id)
        self.assertEqual(entry["ext_agent_host_id"], saved_host_id)

    def test_h4_pending_id_token_checked_before_refresh_and_invalid_id_token_field(self) -> None:
        # Case A: Bad pending id_token (wrong sub) + expired access_token + JWKS reachable ->
        # must fail BEFORE calling token refresh endpoint.
        self._run_login(access_token="tok_a1", refresh_token="ref_a1")
        store = oauth._read_store(self.auth_dir)
        assert store is not None
        store["profiles"]["default"]["id_token"] = self._make_id_token(sub="user_hijacked")
        store["profiles"]["default"]["id_token_verify_pending"] = True
        store["profiles"]["default"]["expires_at"] = int(self.now) - 10
        oauth._write_store(self.auth_dir, store)

        before_calls = len(self.idp.token_requests)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 100,
            )
        self.assertEqual(ctx.exception.code, "sub_mismatch")
        self.assertEqual(len(self.idp.token_requests), before_calls)
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

        # Case B: Bad pending id_token (wrong sub) + expired access_token + JWKS down (503) ->
        # must STILL catch sub mismatch BEFORE calling token refresh endpoint.
        self._run_login(access_token="tok_b1", refresh_token="ref_b1")
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_status = 503
        store = oauth._read_store(self.auth_dir)
        assert store is not None
        store["profiles"]["default"]["id_token"] = self._make_id_token(sub="user_hijacked")
        store["profiles"]["default"]["id_token_verify_pending"] = True
        store["profiles"]["default"]["expires_at"] = int(self.now) - 10
        oauth._write_store(self.auth_dir, store)

        before_calls = len(self.idp.token_requests)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 100,
            )
        self.assertEqual(ctx.exception.code, "sub_mismatch")
        self.assertEqual(len(self.idp.token_requests), before_calls)
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

        # Case C: Valid aged pending id_token (issued at refreshed_at) + JWKS recovers + token expired ->
        # reconciles pending against refreshed_at, then refreshes cleanly.
        self.idp.jwks_status = 200
        self._run_login(access_token="tok_c1", refresh_token="ref_c1")
        store = oauth._read_store(self.auth_dir)
        assert store is not None
        store["profiles"]["default"]["id_token_verify_pending"] = True
        oauth._write_store(self.auth_dir, store)
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_c2",
                "refresh_token": "ref_c2",
                "id_token": None,
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        res = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 7200,
        )
        self.assertTrue(res.refreshed)
        self.assertEqual(res.access_token, "tok_c2")
        self.assertFalse(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

        # Case D: Refresh response explicitly providing empty string or non-string id_token ->
        # deterministic failure, clears tokens, marks reauth_required.
        for bad_id_token in ("", "   ", 123, ["x"]):
            self._run_login(access_token="tok_d1", refresh_token="ref_d1")
            self.idp.token_handler = lambda _form, bad=bad_id_token: (
                200,
                {
                    "access_token": "tok_d2",
                    "refresh_token": "ref_d2",
                    "id_token": bad,
                    "expires_in": 3600,
                    "scope": oauth.DEFAULT_SCOPES,
                },
            )
            with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
            self.assertEqual(ctx.exception.code, "id_token_malformed")
            self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

    def test_m2_jwks_200_missing_keys_does_not_pass_through_and_recovers(self) -> None:
        self._run_login(access_token="tok_m2_1", refresh_token="ref_m2_1")
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_raw_body = b"{}"

        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_m2_2",
                "refresh_token": "ref_m2_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )

        # Must raise non-degradable OpenAIOAuthError (not OAuthTransientError, not OAuthAuthRequiredError)
        # and must NOT return the unverified access token, while preserving persisted ref_m2_2.
        with self.assertRaises(oauth.OpenAIOAuthError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )
        self.assertNotIsInstance(ctx.exception, oauth.OAuthTransientError)
        self.assertNotIsInstance(ctx.exception, oauth.OAuthAuthRequiredError)
        raw = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw["profiles"]["default"]["status"], "connected")
        self.assertEqual(raw["profiles"]["default"]["refresh_token"], "ref_m2_2")
        self.assertTrue(raw["profiles"]["default"]["id_token_verify_pending"])

        # Once JWKS returns valid keys, next call verifies pending token without re-refreshing.
        token_calls_before = len(self.idp.token_requests)
        self.idp.jwks_raw_body = None
        recovered = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 20,
        )
        self.assertEqual(recovered.access_token, "tok_m2_2")
        self.assertFalse(recovered.refreshed)
        self.assertEqual(len(self.idp.token_requests), token_calls_before)
        self.assertFalse(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

    def test_m3_incomplete_read_during_http_and_logout_never_crashes(self) -> None:
        self._run_login(access_token="tok_m3", refresh_token="ref_m3")

        class _BrokenBodyResponse:
            status = 200

            def __enter__(self) -> _BrokenBodyResponse:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, _n: int = -1) -> bytes:
                raise http.client.IncompleteRead(b"partial")

        with mock.patch.object(
            oauth.urllib.request, "urlopen", return_value=_BrokenBodyResponse()
        ):
            with self.assertRaises(oauth.OAuthTransientError):
                oauth._default_http_request("GET", "http://127.0.0.1:9/x", {}, None, 1.0)

            out = oauth.logout(self.auth_dir, endpoints=self.idp.endpoints)
            self.assertTrue(out.had_tokens)
            self.assertFalse(out.revoked)
            self.assertEqual(out.revoke_error, "revoke_network_error")
            self.assertNotIn("IncompleteRead", out.revoke_error)

        # Also test HTTPError whose error body read raises IncompleteRead.
        err = urllib.error.HTTPError(
            "http://127.0.0.1:9/x", 502, "Bad Gateway", {}, None  # type: ignore[arg-type]
        )
        try:
            with (
                mock.patch.object(err, "read", side_effect=http.client.IncompleteRead(b"")),
                mock.patch.object(oauth.urllib.request, "urlopen", side_effect=err),
            ):
                with self.assertRaises(oauth.OAuthTransientError):
                    oauth._default_http_request("POST", "http://127.0.0.1:9/x", {}, b"a=1", 1.0)
        finally:
            err.close()

    def test_m4_non_4xx_terminal_error_text_never_wipes_credentials(self) -> None:
        self._run_login(access_token="tok_m4", refresh_token="ref_m4")
        for status_code, body in (
            (503, {"error": "invalid_grant", "error_description": "refresh_token_reused"}),
            (500, {"error": "server_error", "error_description": "token_expired in backend"}),
            (429, {"error": "token_expired"}),
        ):
            self.idp.token_handler = lambda _form, sc=status_code, b=body: (sc, b)
            with self.assertRaises(oauth.OAuthTransientError):
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
            st = oauth.read_status(self.auth_dir)
            self.assertEqual(st["status"], "connected")
            self.assertTrue(st["has_access_token"])
            self.assertTrue(st["has_refresh_token"])

        # Structured error_code on HTTP 400 IS recognized as terminal.
        self.idp.token_handler = lambda _form: (
            400,
            {"error": "bad_request", "error_code": "refresh_token_reused"},
        )
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 20,
            )
        self.assertEqual(ctx.exception.code, "refresh_token_reused")
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

    def test_m5_late_401_rejected_access_token_and_keepalive_earliest_refresh(self) -> None:
        self._run_login(access_token="tok_v1", refresh_token="ref_v1")
        refresh_calls = 0

        def _refresh_handler(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            nonlocal refresh_calls
            refresh_calls += 1
            return 200, {
                "access_token": f"tok_v{refresh_calls + 1}",
                "refresh_token": f"ref_v{refresh_calls + 1}",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 30 * 86400
                ),
                "expires_in": 20 * 86400,
                "earliest_refresh_at": int(self.now) + 18 * 86400,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _refresh_handler

        # Process A refreshes tok_v1 -> tok_v2.
        r_a = oauth.get_access_token(
            self.auth_dir,
            force_refresh=True,
            rejected_access_token="tok_v1",
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 10,
        )
        self.assertTrue(r_a.refreshed)
        self.assertEqual(r_a.access_token, "tok_v2")
        self.assertEqual(refresh_calls, 1)

        # Late 401 from Process B carrying stale tok_v1 reuses tok_v2 without a second rotation!
        r_b = oauth.get_access_token(
            self.auth_dir,
            force_refresh=True,
            rejected_access_token="tok_v1",
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 15,
        )
        self.assertFalse(r_b.refreshed)
        self.assertEqual(r_b.access_token, "tok_v2")
        self.assertEqual(refresh_calls, 1)

        # If rejected_access_token matches disk tok_v2, it DOES refresh to tok_v3.
        r_c = oauth.get_access_token(
            self.auth_dir,
            force_refresh=True,
            rejected_access_token="tok_v2",
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 20,
        )
        self.assertTrue(r_c.refreshed)
        self.assertEqual(r_c.access_token, "tok_v3")
        self.assertEqual(refresh_calls, 2)

        # Keepalive at day 15 (>= 14d), but token NOT expired (20d) and < earliest_refresh_at (18d) ->
        # MUST respect earliest_refresh_at and return False without refreshing!
        self.assertFalse(
            oauth.maybe_keepalive_refresh(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 15 * 86400,
            )
        )
        self.assertEqual(refresh_calls, 2)

        # Past earliest_refresh_at (day 19) -> keepalive refreshes!
        self.assertTrue(
            oauth.maybe_keepalive_refresh(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 19 * 86400,
            )
        )
        self.assertEqual(refresh_calls, 3)

    def test_h2_idle_or_half_open_callback_socket_does_not_block_cancel_or_callback(self) -> None:
        # Case 1: Half-open TCP connection must NOT block cancel_check.
        cancel_flag = threading.Event()
        opened_sockets: list[socket.socket] = []

        def _open_half_socket(url: str) -> bool:
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
            parsed = urllib.parse.urlsplit(q["redirect_uri"])
            port = parsed.port
            assert port is not None

            def _stall() -> None:
                sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
                opened_sockets.append(sock)
                sock.sendall(b"GET /auth/callback")
                cancel_flag.set()

            self._spawn_bg(_stall)
            return True

        try:
            with self.assertRaises(oauth.OAuthCancelledError):
                oauth.login(
                    self.auth_dir,
                    timeout_sec=5.0,
                    endpoints=self.idp.endpoints,
                    open_browser_fn=_open_half_socket,
                    notify_fn=lambda _m: None,
                    allow_stdin_paste=False,
                    cancel_check=cancel_flag.is_set,
                )
        finally:
            self._join_bg_threads()
            for sock in opened_sockets:
                sock.close()
            opened_sockets.clear()

        # Case 2: Idle browser preconnect socket times out quickly and real callback succeeds.
        state_holder: dict[str, str] = {}
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_after_idle",
                "refresh_token": "ref_after_idle",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], nonce=state_holder["nonce"]
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )

        def _preconnect_then_callback(url: str) -> bool:
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
            state_holder.update(q)
            redirect_uri = q["redirect_uri"]
            parsed = urllib.parse.urlsplit(redirect_uri)
            port = parsed.port
            assert port is not None

            def _deliver() -> None:
                idle_sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
                opened_sockets.append(idle_sock)
                cb = f"{redirect_uri}?state={q['state']}&code=real_code&client_id=app_idle_1"
                code, _, _ = _http_get(cb)
                self.assertEqual(code, 200)

            self._spawn_bg(_deliver)
            return True

        try:
            with mock.patch.object(oauth, "_CALLBACK_CLIENT_TIMEOUT_SEC", 0.15):
                res = oauth.login(
                    self.auth_dir,
                    timeout_sec=5.0,
                    endpoints=self.idp.endpoints,
                    open_browser_fn=_preconnect_then_callback,
                    notify_fn=lambda _m: None,
                    allow_stdin_paste=False,
                    now_fn=lambda: self.now,
                )
        finally:
            self._join_bg_threads()
            for sock in opened_sockets:
                sock.close()
        self.assertEqual(res.account_sub, "user_alpha")

    def test_m6_manual_paste_url_hardening_and_stdin_buffer_limit(self) -> None:
        exp_uri = "http://127.0.0.1:43210/auth/callback"
        # Malformed URL causing urlsplit / port ValueError returns None.
        self.assertIsNone(
            oauth._parse_pasted_callback_url(
                "http://[::1/auth/callback?state=s&code=c",
                expected_state="s",
                expected_redirect_uri=exp_uri,
            )
        )
        self.assertIsNone(
            oauth._parse_pasted_callback_url(
                "http://127.0.0.1:99999/auth/callback?state=s&code=c",
                expected_state="s",
                expected_redirect_uri=exp_uri,
            )
        )
        # Wrong scheme / host / port / path / userinfo rejected when expected_redirect_uri is set.
        for bad_url in (
            "https://127.0.0.1:43210/auth/callback?state=s&code=c",
            "http://127.0.0.2:43210/auth/callback?state=s&code=c",
            "http://127.0.0.1:43211/auth/callback?state=s&code=c",
            "http://127.0.0.1:43210/other?state=s&code=c",
            "http://user@127.0.0.1:43210/auth/callback?state=s&code=c",
        ):
            self.assertIsNone(
                oauth._parse_pasted_callback_url(
                    bad_url, expected_state="s", expected_redirect_uri=exp_uri
                ),
                bad_url,
            )
        # Duplicate state / code / client_id / error params rejected.
        for dup_q in (
            "?state=s&state=s2&code=c",
            "?state=s&code=c1&code=c2",
            "?state=s&code=c1&client_id=a&client_id=b",
            "?state=s&error=access_denied&error=server_error",
            "?state=非ASCII状态&code=c1",
        ):
            self.assertIsNone(
                oauth._parse_pasted_callback_url(
                    dup_q, expected_state="s", expected_redirect_uri=exp_uri
                ),
                dup_q,
            )
        # Query-only paste and exact redirect_uri match succeed.
        ok_q = oauth._parse_pasted_callback_url(
            "?state=s&code=c1&client_id=app_1",
            expected_state="s",
            expected_redirect_uri=exp_uri,
        )
        self.assertIsNotNone(ok_q)
        ok_full = oauth._parse_pasted_callback_url(
            f"{exp_uri}?state=s&code=c2&client_id=app_2",
            expected_state="s",
            expected_redirect_uri=exp_uri,
        )
        self.assertIsNotNone(ok_full)

        # Oversized stdin line (> 16 KiB) is safely discarded and next valid line succeeds (POSIX select(stdin)).
        if os.name != "posix":
            return
        r_fd, w_fd = os.pipe()
        r_stream = os.fdopen(r_fd, "rb", buffering=0)
        self.addCleanup(r_stream.close)
        notices: list[str] = []
        state_holder: dict[str, str] = {}

        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_stdin_ok",
                "refresh_token": "ref_stdin_ok",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], nonce=state_holder["nonce"]
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )

        def _notify(msg: str) -> None:
            notices.append(msg)
            if "http://" in msg and "state=" in msg and not state_holder:
                url = msg.split(": ", 1)[-1].strip()
                q = {
                    k: v[0]
                    for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()
                }
                state_holder.update(q)

                def _write_flood_then_valid() -> None:
                    try:
                        # Flood > 24 KiB without newline so selector enters discarding mode
                        # and drops at least one subsequent chunk before CRLF terminates it.
                        os.write(w_fd, b"x" * (oauth._MAX_STDIN_BUFFER_BYTES + 12288))
                        os.write(w_fd, b"more_junk\r\n")
                        # Blank line is ignored cleanly.
                        os.write(w_fd, b"\n")
                        # Single line slightly over limit with newline hits raw_line length check.
                        os.write(w_fd, b"y" * (oauth._MAX_STDIN_BUFFER_BYTES + 16) + b"\n")
                        os.write(w_fd, b"http://[::1/bad\n")
                        os.write(
                            w_fd,
                            f"?state={q['state']}&code=after_flood&client_id=app_flood_1\n".encode(
                                "utf-8"
                            ),
                        )
                    finally:
                        os.close(w_fd)

                self._spawn_bg(_write_flood_then_valid)

        res = oauth.login(
            self.auth_dir,
            no_browser=True,
            endpoints=self.idp.endpoints,
            notify_fn=_notify,
            stdin_stream=r_stream,
            allow_stdin_paste=True,
            now_fn=lambda: self.now,
        )
        self._join_bg_threads()
        self.assertEqual(res.account_sub, "user_alpha")
        self.assertTrue(any("maximum length" in n for n in notices))

    def test_m7_size_limits(self) -> None:
        self._run_login(access_token="tok_m8", refresh_token="ref_m8")
        st_ok = oauth.read_status(self.auth_dir)
        self.assertTrue(st_ok["permissions_ok"])

        # M7: Oversized store write rejected BEFORE modifying target file.
        huge_store = oauth._empty_store()
        huge_store["profiles"]["default"] = oauth._empty_profile_entry()
        huge_store["profiles"]["default"]["scope"] = "x" * (oauth._MAX_STORE_BYTES + 1024)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth._write_private_json(self.auth_dir, oauth.STORE_FILENAME, huge_store)
        # Existing store remains readable and untouched.
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "connected")

        # M7: Oversized HTTP body raises OAuthTransientError instead of silently truncating.
        class _HugeBodyResponse:
            status = 200

            def __enter__(self) -> _HugeBodyResponse:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, n: int = -1) -> bytes:
                return b"a" * n

        with mock.patch.object(oauth.urllib.request, "urlopen", return_value=_HugeBodyResponse()):
            with self.assertRaises(oauth.OAuthTransientError):
                oauth._default_http_request("GET", "http://127.0.0.1:9/big", {}, None, 1.0)

    @unittest.skipIf(os.name == "nt", "POSIX-only chmod/S_IMODE privacy permission test")
    def test_m8_posix_privacy_permission_checks(self) -> None:
        self._run_login(access_token="tok_m8", refresh_token="ref_m8")
        self.assertTrue(oauth.read_status(self.auth_dir)["permissions_ok"])

        # M8: Overly open auth_dir (0755) -> read_status stays pure read-only with permissions_ok=False;
        # get_access_token and maybe_keepalive_refresh refuse with OAuthStorageError.
        os.chmod(self.auth_dir, 0o755)
        try:
            st_dir_open = oauth.read_status(self.auth_dir)
            self.assertFalse(st_dir_open["permissions_ok"])
            self.assertEqual(stat.S_IMODE(os.lstat(self.auth_dir).st_mode), 0o755)
            with self.assertRaises(oauth.OAuthStorageError):
                oauth.get_access_token(self.auth_dir, endpoints=self.idp.endpoints)
            with self.assertRaises(oauth.OAuthStorageError):
                oauth.maybe_keepalive_refresh(self.auth_dir, endpoints=self.idp.endpoints)
        finally:
            os.chmod(self.auth_dir, 0o700)

        # M8: Overly open chatgpt.json (0644) -> read_status reports permissions_ok=False without chmod;
        # get_access_token refuses with OAuthStorageError.
        store_path = self.auth_dir / oauth.STORE_FILENAME
        os.chmod(store_path, 0o644)
        try:
            st_file_open = oauth.read_status(self.auth_dir)
            self.assertFalse(st_file_open["permissions_ok"])
            self.assertEqual(stat.S_IMODE(os.lstat(store_path).st_mode), 0o644)
            with self.assertRaises(oauth.OAuthStorageError):
                oauth.get_access_token(self.auth_dir, endpoints=self.idp.endpoints)
        finally:
            os.chmod(store_path, 0o600)

        # Restored permissions -> succeeds cleanly.
        self.assertTrue(oauth.read_status(self.auth_dir)["permissions_ok"])
        tok = oauth.get_access_token(
            self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
        )
        self.assertEqual(tok.access_token, "tok_m8")

    @unittest.skipIf(os.name == "nt", "POSIX-only geteuid/S_IMODE directory defense test")
    def test_storage_and_directory_defense_edge_cases(self) -> None:
        # 1. Nested non-existent parent directories are created with 0700 auth_dir.
        nested_dir = Path(self._tmp.name) / "deep" / "parent" / "auth"
        oauth._ensure_auth_dir(nested_dir)
        self.assertEqual(stat.S_IMODE(os.lstat(nested_dir).st_mode), 0o700)

        # 2. Non-regular chatgpt.json (directory) and oversized chatgpt.json rejected.
        dir_store = Path(self._tmp.name) / "dir-as-store"
        os.mkdir(dir_store, 0o700)
        os.mkdir(dir_store / oauth.STORE_FILENAME, 0o700)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.read_status(dir_store)

        big_dir = Path(self._tmp.name) / "big-store"
        os.mkdir(big_dir, 0o700)
        big_file = big_dir / oauth.STORE_FILENAME
        big_file.write_bytes(b" " * (oauth._MAX_STORE_BYTES + 32))
        os.chmod(big_file, 0o600)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.read_status(big_dir)

        # File growing past limit between fstat and read (both strict and allow_corrupt).
        real_fstat = os.fstat

        def _small_fstat(fd: int) -> object:
            st = real_fstat(fd)
            return mock.Mock(
                st_mode=st.st_mode,
                st_uid=st.st_uid,
                st_size=10,
            )

        with mock.patch.object(oauth.os, "fstat", side_effect=_small_fstat):
            with self.assertRaises(oauth.OAuthStorageError):
                oauth._read_private_json(big_file, allow_corrupt=False)
            self.assertIsNone(oauth._read_private_json(big_file, allow_corrupt=True))

        # 3. _inspect_auth_dir / _ensure_auth_dir / _read_private_json OS & ownership defenses.
        with mock.patch.object(oauth.os, "lstat", side_effect=PermissionError("denied")):
            with self.assertRaises(oauth.OAuthStorageError):
                oauth.read_status(nested_dir)

        fake_uid = os.geteuid() + 1
        with mock.patch.object(oauth.os, "geteuid", return_value=fake_uid):
            with self.assertRaises(oauth.OAuthStorageError):
                oauth.read_status(nested_dir)
            with self.assertRaises(oauth.OAuthStorageError):
                oauth._read_private_json(big_file)

        # Foreign UID detected after os.open inside _ensure_auth_dir (TOCTOU defense).
        uid_calls = 0
        real_uid = os.geteuid()

        def _flip_uid() -> int:
            nonlocal uid_calls
            uid_calls += 1
            return real_uid if uid_calls <= 2 else fake_uid

        with mock.patch.object(oauth.os, "geteuid", side_effect=_flip_uid):
            with self.assertRaises(oauth.OAuthStorageError):
                oauth._ensure_auth_dir(nested_dir)

        # Non-directory mode detected via fstat inside _ensure_auth_dir.
        with mock.patch.object(
            oauth.os,
            "fstat",
            return_value=mock.Mock(st_mode=stat.S_IFREG | 0o600, st_uid=real_uid),
        ):
            with self.assertRaises(oauth.OAuthStorageError):
                oauth._ensure_auth_dir(nested_dir)

        # Concurrent os.mkdir FileExistsError race succeeds; PermissionError raises OAuthStorageError.
        race_dir = Path(self._tmp.name) / "race-auth"
        real_mkdir = os.mkdir

        def _mkdir_race(path: Path | str, mode: int = 0o700) -> None:
            real_mkdir(path, mode)
            raise FileExistsError("raced")

        with mock.patch.object(oauth.os, "mkdir", side_effect=_mkdir_race):
            oauth._ensure_auth_dir(race_dir)
        self.assertTrue(race_dir.is_dir())

        fail_dir = Path(self._tmp.name) / "fail-mkdir"
        with mock.patch.object(oauth.os, "mkdir", side_effect=PermissionError("no")):
            with self.assertRaises(oauth.OAuthStorageError):
                oauth._ensure_auth_dir(fail_dir)

        # os.open ELOOP and EACCES handling in _ensure_auth_dir and _read_private_json.
        with mock.patch.object(
            oauth.os, "open", side_effect=OSError(errno.ELOOP, "symlink loop")
        ):
            with self.assertRaises(oauth.OAuthStorageError):
                oauth._ensure_auth_dir(nested_dir)
        with mock.patch.object(
            oauth.os, "open", side_effect=OSError(errno.EACCES, "denied")
        ):
            with self.assertRaises(oauth.OAuthStorageError):
                oauth._ensure_auth_dir(nested_dir)
            with self.assertRaises(oauth.OAuthStorageError):
                oauth._read_private_json(big_file)

        # 4. Fail-closed validation for corrupt profile types/statuses and missing active_profile,
        #    plus valid field normalization (non-string access_token, blank token_type).
        norm_dir = Path(self._tmp.name) / "norm-auth"
        os.mkdir(norm_dir, 0o700)
        norm_store = norm_dir / oauth.STORE_FILENAME

        # 4a. Non-dict profile entry -> OAuthStorageError (never silently logged_out)
        norm_store.write_text(
            json.dumps(
                {
                    "version": 1,
                    "active_profile": "default",
                    "profiles": {
                        "bad_entry": "not-a-dict",
                        "default": {"status": "logged_out"},
                    },
                }
            ),
            encoding="utf-8",
        )
        os.chmod(norm_store, 0o600)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.read_status(norm_dir, profile="bad_entry")
        with self.assertRaises(oauth.OAuthStorageError):
            oauth._read_store(norm_dir)

        # 4b. Unhashable/non-str status (e.g. []) or unknown status -> OAuthStorageError (never TypeError)
        for bad_status in ([], {"k": "v"}, 123, "unknown_state"):
            norm_store.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "active_profile": "default",
                        "profiles": {"default": {"status": bad_status}},
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(norm_store, 0o600)
            with self.assertRaises(oauth.OAuthStorageError):
                oauth.read_status(norm_dir)

        # 4c. active_profile missing from profiles -> OAuthStorageError
        norm_store.write_text(
            json.dumps(
                {
                    "version": 1,
                    "active_profile": "ghost",
                    "profiles": {"default": {"status": "logged_out"}},
                }
            ),
            encoding="utf-8",
        )
        os.chmod(norm_store, 0o600)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.read_status(norm_dir)

        # 4d. Intact store normalizes non-string access_token & blank token_type
        norm_store.write_text(
            json.dumps(
                {
                    "version": 1,
                    "active_profile": "default",
                    "profiles": {
                        "default": {
                            "status": "connected",
                            "client_id": "app_norm_1",
                            "access_token": 12345,
                            "refresh_token": "ref_norm_1",
                            "token_type": "",
                            "scope": oauth.DEFAULT_SCOPES,
                            "expires_at": int(self.now) + 3600,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        os.chmod(norm_store, 0o600)
        parsed_store = oauth._read_store(norm_dir)
        assert parsed_store is not None
        self.assertEqual(parsed_store["profiles"]["default"]["token_type"], "Bearer")
        self.assertEqual(parsed_store["profiles"]["default"]["access_token"], "")
        self.assertTrue(
            oauth._needs_refresh(parsed_store["profiles"]["default"], self.now, 600)
        )

    def test_keepalive_concurrency_pending_reconcile_and_jwks_sub_guards(self) -> None:
        self._run_login(access_token="tok_ka_1", refresh_token="ref_ka_1")

        # 1. Refresh response with id_token omitting email preserves existing account_email.
        def _refresh_no_email(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            return 200, {
                "access_token": "tok_ka_2",
                "refresh_token": "ref_ka_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"],
                    sub="user_alpha",
                    email="",
                    exp=int(self.now) + 30 * 86400,
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _refresh_no_email
        r_no_email = oauth.get_access_token(
            self.auth_dir,
            force_refresh=True,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 10,
        )
        self.assertEqual(r_no_email.access_token, "tok_ka_2")
        self.assertEqual(
            oauth.read_status(self.auth_dir)["account_email_masked"], "a***@example.com"
        )

        # 2. Keepalive with valid pending id_token reconciles and refreshes cleanly.
        store = oauth._read_store(self.auth_dir)
        assert store is not None
        store["profiles"]["default"]["id_token_verify_pending"] = True
        oauth._write_store(self.auth_dir, store)
        self.assertTrue(
            oauth.maybe_keepalive_refresh(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 15 * 86400,
            )
        )
        self.assertFalse(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

        # 3. Keepalive with compromised pending id_token fails closed without refreshing.
        store = oauth._read_store(self.auth_dir)
        assert store is not None
        store["profiles"]["default"]["id_token"] = self._make_id_token(
            sub="user_hijacked", exp=int(self.now) + 40 * 86400
        )
        store["profiles"]["default"]["id_token_verify_pending"] = True
        oauth._write_store(self.auth_dir, store)
        calls_before = len(self.idp.token_requests)
        self.assertFalse(
            oauth.maybe_keepalive_refresh(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 35 * 86400,
            )
        )
        self.assertEqual(len(self.idp.token_requests), calls_before)
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

        # 4. Keepalive double-checked locking: peer refreshes while lock is held -> returns False.
        self._run_login(access_token="tok_ka_race", refresh_token="ref_ka_race")
        ka_started = threading.Event()
        ka_release = threading.Event()
        ka_calls = 0

        def _ka_refresh(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            nonlocal ka_calls
            ka_calls += 1
            ka_started.set()
            ka_release.wait(timeout=5.0)
            return 200, {
                "access_token": "tok_ka_race_2",
                "refresh_token": "ref_ka_race_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 20 * 86400
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _ka_refresh
        ka_results: list[bool] = []
        ka_errors: list[BaseException] = []
        t2_checked_fast = threading.Event()

        def _ka_worker(wait_first: bool) -> None:
            try:
                if wait_first:
                    self.assertTrue(ka_started.wait(timeout=5.0))

                def _clock() -> float:
                    if wait_first:
                        t2_checked_fast.set()
                    return self.now + 15 * 86400

                ka_results.append(
                    oauth.maybe_keepalive_refresh(
                        self.auth_dir, endpoints=self.idp.endpoints, now_fn=_clock
                    )
                )
            except BaseException as exc:
                ka_errors.append(exc)

        t1 = threading.Thread(target=_ka_worker, args=(False,))
        t2 = threading.Thread(target=_ka_worker, args=(True,))
        t1.start()
        t2.start()
        self.assertTrue(t2_checked_fast.wait(timeout=5.0))
        ka_release.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(ka_errors, [])
        self.assertEqual(ka_calls, 1)
        self.assertEqual(sorted(ka_results), [False, True])

        # 5. Keepalive when store is deleted between fast check and lock acquisition -> False.
        store_path = self.auth_dir / oauth.STORE_FILENAME
        real_acquire = oauth._acquire_lock

        def _unlink_before_lock(auth_dir: Path, filename: str, *, blocking: bool) -> oauth.FileLock:
            if store_path.exists():
                store_path.unlink()
            return real_acquire(auth_dir, filename, blocking=blocking)

        with mock.patch.object(oauth, "_acquire_lock", side_effect=_unlink_before_lock):
            self.assertFalse(
                oauth.maybe_keepalive_refresh(
                    self.auth_dir,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 40 * 86400,
                )
            )

        # 6. JWKS unreachable during refresh with id_token missing 'sub' -> id_token_sub.
        self._run_login(access_token="tok_nosub_1", refresh_token="ref_nosub_1")
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_status = 503
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_nosub_2",
                "refresh_token": "ref_nosub_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], sub="   ", exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )
        self.assertEqual(ctx.exception.code, "id_token_sub")
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

        # Direct malformed token defense in _handle_jwks_unreachable_sub_check.
        self.idp.jwks_status = 200
        self._run_login(access_token="tok_malf_1", refresh_token="ref_malf_1")
        st_obj = oauth._read_store(self.auth_dir)
        assert st_obj is not None
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth._handle_jwks_unreachable_sub_check(
                self.auth_dir, st_obj, "default", st_obj["profiles"]["default"], "bad.jwt"
            )
        self.assertEqual(ctx.exception.code, "id_token_malformed")

    def test_callback_server_stdin_and_login_edge_cases(self) -> None:
        # 1. Port bind conflict raises OAuthLoginError.
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy_port = blocker.getsockname()[1]
            with self.assertRaises(oauth.OAuthLoginError) as ctx:
                oauth.login(
                    self.auth_dir,
                    port=busy_port,
                    no_browser=True,
                    endpoints=self.idp.endpoints,
                    notify_fn=lambda _m: None,
                    allow_stdin_paste=False,
                )
            self.assertIn("Failed to bind", str(ctx.exception))
        finally:
            blocker.close()

        # 2. Default notify_fn=None writes to stderr; prompt_message="" omits prompt;
        #    malformed HTTP target returns 400 and real callback still succeeds.
        state_holder: dict[str, str] = {}
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_edge_1",
                "refresh_token": "ref_edge_1",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], nonce=state_holder["nonce"]
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        malformed_reply: list[bytes] = []

        def _send_malformed_then_valid(url: str) -> bool:
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
            state_holder.update(q)
            redirect_uri = q["redirect_uri"]
            cb_port = urllib.parse.urlsplit(redirect_uri).port
            assert cb_port is not None

            def _deliver() -> None:
                with socket.create_connection(("127.0.0.1", cb_port), timeout=5.0) as s:
                    s.sendall(b"GET http://[::1/auth/callback HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                    malformed_reply.append(s.recv(4096))
                cb = f"{redirect_uri}?state={q['state']}&code=ok_after_400&client_id=app_edge_1"
                code, _, _ = _http_get(cb)
                self.assertEqual(code, 200)

            self._spawn_bg(_deliver)
            return True

        stderr_buf = io.StringIO()
        with mock.patch.object(oauth.sys, "stderr", stderr_buf):
            res = oauth.login(
                self.auth_dir,
                prompt_message="",
                endpoints=self.idp.endpoints,
                open_browser_fn=_send_malformed_then_valid,
                notify_fn=None,
                allow_stdin_paste=False,
                now_fn=lambda: self.now,
            )
        self._join_bg_threads()
        self.assertEqual(res.account_sub, "user_alpha")
        self.assertIn("http://", stderr_buf.getvalue())
        self.assertTrue(malformed_reply and b"400" in malformed_reply[0])

        # 3. Direct callback server error-handling guards (handle_error & OSError in handle_one_request).
        cb_srv = oauth._LoopbackCallbackServer(0, "st_direct")
        try:
            cb_srv.handle_error(None, ("127.0.0.1", 0))
            dummy_handler = oauth._LoopbackCallbackHandler.__new__(oauth._LoopbackCallbackHandler)
            with mock.patch.object(
                BaseHTTPRequestHandler,
                "handle_one_request",
                side_effect=ConnectionResetError("reset"),
            ):
                dummy_handler.handle_one_request()
            self.assertTrue(dummy_handler.close_connection)
        finally:
            cb_srv.server_close()

        # 4. Login when JWKS returns protocol error (HTTP 404) -> revokes token and reports jwks_protocol_error.
        jwks_cache = self.auth_dir / oauth.JWKS_CACHE_FILENAME
        if jwks_cache.exists():
            jwks_cache.unlink()
        self.idp.jwks_status = 404
        revokes_before = len(self.idp.revoke_requests)
        with self.assertRaises(oauth.OAuthLoginError) as ctx:
            self._run_login(new_account=True, issued_client_id="app_proto_err")
        self.assertIn("jwks_protocol_error", str(ctx.exception))
        self.assertEqual(len(self.idp.revoke_requests), revokes_before + 1)
        self.idp.jwks_status = 200
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_edge_2",
                "refresh_token": "ref_edge_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], nonce=state_holder["nonce"]
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )

        # 5. Stdin auto-detection edge cases (isatty errors/False, bad fileno, EOF, and read OSError).
        class _FakeStdin:
            def __init__(self, *, tty: bool | Exception, fd: int | Exception) -> None:
                self._tty = tty
                self._fd = fd

            def isatty(self) -> bool:
                if isinstance(self._tty, Exception):
                    raise self._tty
                return self._tty

            def fileno(self) -> int:
                if isinstance(self._fd, Exception):
                    raise self._fd
                return self._fd

        for fake_in in (
            _FakeStdin(tty=OSError("not a tty"), fd=-1),
            _FakeStdin(tty=True, fd=-1),
            _FakeStdin(tty=True, fd=OSError("no fd")),
        ):
            state_holder.clear()
            res_auto = oauth.login(
                self.auth_dir,
                new_account=True,
                endpoints=self.idp.endpoints,
                open_browser_fn=_send_malformed_then_valid,
                notify_fn=lambda _m: None,
                stdin_stream=fake_in,
                allow_stdin_paste=None,
                now_fn=lambda: self.now,
            )
            self._join_bg_threads()
            self.assertEqual(res_auto.account_sub, "user_alpha")

        # Stdin EOF unregisters cleanly and login still completes via HTTP callback.
        r_eof, w_eof = os.pipe()
        os.close(w_eof)
        r_eof_stream = os.fdopen(r_eof, "rb", buffering=0)
        self.addCleanup(r_eof_stream.close)
        state_holder.clear()
        res_eof = oauth.login(
            self.auth_dir,
            new_account=True,
            endpoints=self.idp.endpoints,
            open_browser_fn=_send_malformed_then_valid,
            notify_fn=lambda _m: None,
            stdin_stream=r_eof_stream,
            allow_stdin_paste=True,
            now_fn=lambda: self.now,
        )
        self._join_bg_threads()
        self.assertEqual(res_eof.account_sub, "user_alpha")

        # Stdin os.read OSError unregisters cleanly and login still completes via HTTP callback.
        r_err, w_err = os.pipe()
        os.write(w_err, b"trigger\n")
        os.close(w_err)
        r_err_stream = os.fdopen(r_err, "rb", buffering=0)
        self.addCleanup(r_err_stream.close)
        state_holder.clear()
        with mock.patch.object(oauth.os, "read", side_effect=OSError("read err")):
            res_read_err = oauth.login(
                self.auth_dir,
                new_account=True,
                endpoints=self.idp.endpoints,
                open_browser_fn=_send_malformed_then_valid,
                notify_fn=lambda _m: None,
                stdin_stream=r_err_stream,
                allow_stdin_paste=True,
                now_fn=lambda: self.now,
            )
        self._join_bg_threads()
        self.assertEqual(res_read_err.account_sub, "user_alpha")

    def test_r1_1_refresh_oversized_or_unpersistable_200_clears_tokens_prevents_reuse(self) -> None:
        # Case A: Legitimate HTTP 200 whose serialized store exceeds 1 MiB (e.g. huge scope) ->
        # restores pre-write snapshot, clears tokens, marks reauth_required, preserves client_id
        # & ext_agent_host_id, raises OAuthAuthRequiredError, and never reuses old refresh_token.
        self._run_login(
            issued_client_id="app_r1_1",
            access_token="tok_r11_old",
            refresh_token="ref_r11_old",
        )
        raw_before = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        saved_host_id = raw_before["profiles"]["default"]["ext_agent_host_id"]
        saved_scope = raw_before["profiles"]["default"]["scope"]

        huge_scope = f"{oauth.DEFAULT_SCOPES} " + ("s" * (oauth._MAX_STORE_BYTES + 1024))
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_r11_new",
                "refresh_token": "ref_r11_new",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": huge_scope,
                "token_type": "Bearer",
            },
        )
        calls_before = len(self.idp.token_requests)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )
        self.assertEqual(ctx.exception.code, "store_write_failed")
        self.assertEqual(len(self.idp.token_requests), calls_before + 1)

        raw_after = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        entry_after = raw_after["profiles"]["default"]
        self.assertEqual(entry_after["status"], "reauth_required")
        self.assertEqual(entry_after["access_token"], "")
        self.assertEqual(entry_after["refresh_token"], "")
        self.assertEqual(entry_after["id_token"], "")
        self.assertIsNone(entry_after["id_token_received_at"])
        self.assertEqual(entry_after["client_id"], "app_r1_1")
        self.assertEqual(entry_after["ext_agent_host_id"], saved_host_id)
        self.assertEqual(entry_after["scope"], saved_scope)

        # Second call MUST NOT send another refresh request with the stale refresh_token.
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx2:
            oauth.get_access_token(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 20,
            )
        self.assertEqual(ctx2.exception.code, "reauth_required")
        self.assertEqual(len(self.idp.token_requests), calls_before + 1)

        # Case B: HTTP 200 with invalid non-string refresh_token field -> clears tokens & reauth_required.
        self._run_login(
            issued_client_id="app_r1_1b",
            access_token="tok_r11b_old",
            refresh_token="ref_r11b_old",
        )
        raw_b_before = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        saved_b_host_id = raw_b_before["profiles"]["default"]["ext_agent_host_id"]
        self.idp.token_handler = lambda _form: (
            200,
            {"access_token": "tok_r11b_new", "refresh_token": 12345},
        )
        calls_b_before = len(self.idp.token_requests)
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_b:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )
        self.assertEqual(ctx_b.exception.code, "invalid_refresh_response")
        raw_b_after = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw_b_after["profiles"]["default"]["status"], "reauth_required")
        self.assertEqual(raw_b_after["profiles"]["default"]["refresh_token"], "")
        self.assertEqual(raw_b_after["profiles"]["default"]["client_id"], "app_r1_1b")
        self.assertEqual(raw_b_after["profiles"]["default"]["ext_agent_host_id"], saved_b_host_id)
        with self.assertRaises(oauth.OAuthAuthRequiredError):
            oauth.get_access_token(self.auth_dir, endpoints=self.idp.endpoints)
        self.assertEqual(len(self.idp.token_requests), calls_b_before + 1)

        # Case C: _HttpBodyTooLargeError on HTTP 502 stays transient; on HTTP 200 clears tokens.
        self._run_login(
            issued_client_id="app_r1_1c",
            access_token="tok_r11c_old",
            refresh_token="ref_r11c_old",
        )

        def _huge_502(*_args: object) -> tuple[int, bytes]:
            raise oauth._HttpBodyTooLargeError("502 too large", status_code=502)

        with self.assertRaises(oauth.OAuthTransientError):
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
                http_request_fn=_huge_502,
            )
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "connected")

        def _huge_200(*_args: object) -> tuple[int, bytes]:
            raise oauth._HttpBodyTooLargeError("200 too large", status_code=200)

        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_c:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
                http_request_fn=_huge_200,
            )
        self.assertEqual(ctx_c.exception.code, "invalid_refresh_response")
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

    def test_r1_2_pending_id_token_received_at_survives_omitted_id_token_refresh(self) -> None:
        # Exact Astra scenario:
        # t=10000 refresh with valid id_token (exp=13600) while JWKS returns 503 ->
        # t=14000 token expired, JWKS still 503, refresh omits id_token ->
        # t=14001 JWKS recovers -> pending id_token verifies against 10000 and new creds survive.
        self.now = 9000.0
        self._run_login(
            issued_client_id="app_r1_2",
            access_token="tok_9000",
            refresh_token="ref_9000",
        )
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_status = 503

        id_tok_10000 = self._make_id_token(
            client_id="app_r1_2",
            sub="user_alpha",
            exp=13600,
        )
        self.idp.token_handler = lambda _form: (
            200,
            {
                "access_token": "tok_10000",
                "refresh_token": "ref_10000",
                "id_token": id_tok_10000,
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        r1 = oauth.get_access_token(
            self.auth_dir,
            force_refresh=True,
            endpoints=self.idp.endpoints,
            now_fn=lambda: 10000.0,
        )
        self.assertTrue(r1.refreshed)
        self.assertEqual(r1.access_token, "tok_10000")
        raw1 = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        e1 = raw1["profiles"]["default"]
        self.assertTrue(e1["id_token_verify_pending"])
        self.assertEqual(e1["id_token_received_at"], 10000.0)
        self.assertEqual(e1["refreshed_at"], 10000)

        # At t=14000 access_token is expired (13600 <= 14000), JWKS still 503,
        # and upstream refresh omits id_token.
        self.idp.token_handler = lambda _form: (
            200,
            {
                "access_token": "tok_14000",
                "refresh_token": "ref_14000",
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        r2 = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: 14000.0,
        )
        self.assertTrue(r2.refreshed)
        self.assertEqual(r2.access_token, "tok_14000")
        raw2 = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        e2 = raw2["profiles"]["default"]
        self.assertEqual(e2["refreshed_at"], 14000)
        self.assertEqual(e2["refresh_token"], "ref_14000")
        self.assertEqual(e2["id_token"], id_tok_10000)
        self.assertTrue(e2["id_token_verify_pending"])
        self.assertEqual(e2["id_token_received_at"], 10000.0)

        # At t=14001 JWKS recovers: reconciles id_tok_10000 at 10000.0 (not 14000 / 14001),
        # clears pending + id_token_received_at, and preserves ref_14000 / tok_14000.
        self.idp.jwks_status = 200
        calls_before = len(self.idp.token_requests)
        r3 = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: 14001.0,
        )
        self.assertFalse(r3.refreshed)
        self.assertEqual(r3.access_token, "tok_14000")
        self.assertEqual(len(self.idp.token_requests), calls_before)
        raw3 = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        e3 = raw3["profiles"]["default"]
        self.assertEqual(e3["status"], "connected")
        self.assertEqual(e3["refresh_token"], "ref_14000")
        self.assertFalse(e3["id_token_verify_pending"])
        self.assertIsNone(e3["id_token_received_at"])

        # Legacy record without id_token_received_at falls back to refreshed_at cleanly.
        legacy_store = oauth._read_store(self.auth_dir)
        assert legacy_store is not None
        legacy_entry = legacy_store["profiles"]["default"]
        legacy_entry["id_token_verify_pending"] = True
        legacy_entry["id_token_received_at"] = None
        legacy_entry["refreshed_at"] = 10000
        oauth._write_store(self.auth_dir, legacy_store)
        r_legacy = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: 14001.0,
        )
        self.assertEqual(r_legacy.access_token, "tok_14000")
        self.assertFalse(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

    def test_r1_3_oversized_jwks_200_is_non_degradable_protocol_error_and_preserves_tokens(self) -> None:
        self._run_login(access_token="tok_r13_1", refresh_token="ref_r13_1")
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_status = 200
        self.idp.jwks_raw_body = (
            b'{"keys":[' + (b" " * (oauth._MAX_HTTP_BODY_BYTES + 32)) + b"]}"
        )
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_r13_2",
                "refresh_token": "ref_r13_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        with self.assertRaises(oauth._JwksProtocolError) as ctx:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )
        self.assertNotIsInstance(ctx.exception, oauth.OAuthTransientError)
        self.assertNotIsInstance(ctx.exception, oauth.OAuthAuthRequiredError)
        raw = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw["profiles"]["default"]["status"], "connected")
        self.assertEqual(raw["profiles"]["default"]["refresh_token"], "ref_r13_2")
        self.assertTrue(raw["profiles"]["default"]["id_token_verify_pending"])

        # Once JWKS returns valid payload, pending token verifies and releases tok_r13_2.
        self.idp.jwks_raw_body = None
        recovered = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 20,
        )
        self.assertEqual(recovered.access_token, "tok_r13_2")
        self.assertFalse(recovered.refreshed)
        self.assertFalse(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

    def test_r1_4_callback_rechecks_deadline_and_cancel_after_handle_request(self) -> None:
        # Case A: Callback completes, but segmented clock advancement crosses total deadline ->
        # rejects callback with timeout error and tightened handler timeout.
        cb_server = oauth._LoopbackCallbackServer(0, "state_r14")
        self.addCleanup(cb_server.server_close)
        port = int(cb_server.server_address[1])
        cb_url = f"http://127.0.0.1:{port}{oauth.CALLBACK_PATH}?state=state_r14&code=late_code&client_id=app_r14"

        def _send_cb() -> None:
            _http_get(cb_url)

        self._spawn_bg(_send_cb)
        # 1: deadline=100+1=101, 2: loop rem=0.9, 3: pre-handle rem=0.2, 4: post-handle=101.5 >= 101.
        mono_values = iter([100.0, 100.1, 100.8, 101.5])
        with mock.patch.object(oauth.time, "monotonic", side_effect=lambda: next(mono_values)):
            with self.assertRaises(oauth.OAuthLoginError) as ctx:
                oauth._wait_for_callback(
                    cb_server,
                    expected_state="state_r14",
                    expected_redirect_uri=f"http://127.0.0.1:{port}{oauth.CALLBACK_PATH}",
                    timeout_sec=1.0,
                    notify=lambda _m: None,
                    stdin_stream=None,
                    allow_stdin_paste=False,
                    cancel_check=None,
                )
        self._join_bg_threads()
        self.assertIn("timed out", str(ctx.exception))
        self.assertIsNone(cb_server.callback_payload)
        self.assertAlmostEqual(cb_server.client_timeout_sec, 0.2, places=6)

        # Case B: Deadline already elapsed between select() wakeup and handle_request().
        cb_server_b = oauth._LoopbackCallbackServer(0, "state_r14b")
        self.addCleanup(cb_server_b.server_close)
        port_b = int(cb_server_b.server_address[1])
        sock_b = socket.create_connection(("127.0.0.1", port_b), timeout=5.0)
        self.addCleanup(sock_b.close)
        mono_b = iter([200.0, 200.1, 202.0])
        with mock.patch.object(oauth.time, "monotonic", side_effect=lambda: next(mono_b)):
            with self.assertRaises(oauth.OAuthLoginError):
                oauth._wait_for_callback(
                    cb_server_b,
                    expected_state="state_r14b",
                    timeout_sec=1.0,
                    notify=lambda _m: None,
                    stdin_stream=None,
                    allow_stdin_paste=False,
                    cancel_check=None,
                )

        # Case C: cancel_check flips True during handle_request() -> raises OAuthCancelledError.
        cb_server_c = oauth._LoopbackCallbackServer(0, "state_r14c")
        self.addCleanup(cb_server_c.server_close)
        port_c = int(cb_server_c.server_address[1])
        cb_url_c = f"http://127.0.0.1:{port_c}{oauth.CALLBACK_PATH}?state=state_r14c&code=c&client_id=app_c"
        cancelled = False
        orig_handle = cb_server_c.handle_request

        def _handle_then_cancel() -> None:
            nonlocal cancelled
            orig_handle()
            cancelled = True

        cb_server_c.handle_request = _handle_then_cancel  # type: ignore[method-assign]
        self._spawn_bg(lambda: (_http_get(cb_url_c), None)[1])
        with self.assertRaises(oauth.OAuthCancelledError):
            oauth._wait_for_callback(
                cb_server_c,
                expected_state="state_r14c",
                timeout_sec=5.0,
                notify=lambda _m: None,
                stdin_stream=None,
                allow_stdin_paste=False,
                cancel_check=lambda: cancelled,
            )
        self._join_bg_threads()

    def test_r1_5_external_json_huge_int_and_deep_nesting_never_escape(self) -> None:
        max_digits = (
            sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else 0
        )
        huge_digits = b"9" * (max_digits + 100) if max_digits > 0 else b"9" * 5000
        huge_marker = huge_digits.decode("ascii")
        deep_nested = (b"[" * 3000) + (b"]" * 3000)
        real_json_loads = oauth.json.loads

        def _loads_rejecting_huge(s: str, *args: object, **kwargs: object) -> object:
            if huge_marker in s:
                raise ValueError("Exceeds the limit for integer string conversion")
            return real_json_loads(s, *args, **kwargs)

        def _huge_int_ctx() -> contextlib.AbstractContextManager[object]:
            if max_digits > 0:
                return contextlib.nullcontext()
            return mock.patch.object(oauth.json, "loads", side_effect=_loads_rejecting_huge)

        # Direct helper catches int-digit ValueError and RecursionError -> ValueError.
        with _huge_int_ctx():
            with self.assertRaises(ValueError):
                oauth._loads_external_json('{"n":' + huge_marker + "}")
        with mock.patch.object(oauth.json, "loads", side_effect=RecursionError("max depth")):
            with self.assertRaises(ValueError):
                oauth._loads_external_json("[[[]]]")

        # 1. HTTP 200 refresh response with huge integer triggers R1-1 reauth_required (never raw ValueError).
        self._run_login(
            issued_client_id="app_r1_5",
            access_token="tok_r15_old",
            refresh_token="ref_r15_old",
        )
        raw_before = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        saved_host_id = raw_before["profiles"]["default"]["ext_agent_host_id"]
        self.idp.token_handler = lambda _form: (
            200,
            b'{"access_token":"tok_new","refresh_token":"ref_new","huge":' + huge_digits + b"}",
        )  # type: ignore[assignment,return-value]
        calls_before = len(self.idp.token_requests)
        with _huge_int_ctx():
            with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
        self.assertEqual(ctx.exception.code, "invalid_refresh_response")
        raw_after = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw_after["profiles"]["default"]["status"], "reauth_required")
        self.assertEqual(raw_after["profiles"]["default"]["refresh_token"], "")
        self.assertEqual(raw_after["profiles"]["default"]["client_id"], "app_r1_5")
        self.assertEqual(raw_after["profiles"]["default"]["ext_agent_host_id"], saved_host_id)
        with self.assertRaises(oauth.OAuthAuthRequiredError):
            oauth.get_access_token(self.auth_dir, endpoints=self.idp.endpoints)
        self.assertEqual(len(self.idp.token_requests), calls_before + 1)

        # 2. _best_effort_revoke with huge-int and RecursionError JSON returns revoked=False cleanly.
        self.idp.revoke_handler = lambda _form: (
            500,
            b'{"error":"server_error","huge":' + huge_digits + b"}",
        )  # type: ignore[assignment,return-value]
        with _huge_int_ctx():
            revoked, err = oauth._best_effort_revoke(
                revoke_url=self.idp.endpoints.revoke_url,
                client_id="app_r1_5",
                token="ref_x",
                token_type_hint="refresh_token",
                timeout_sec=5.0,
            )
        self.assertEqual((revoked, err), (False, "http_500"))

        self.idp.revoke_handler = lambda _form: (500, deep_nested)  # type: ignore[assignment,return-value]
        with mock.patch.object(oauth.json, "loads", side_effect=RecursionError("max depth")):
            revoked_rec, err_rec = oauth._best_effort_revoke(
                revoke_url=self.idp.endpoints.revoke_url,
                client_id="app_r1_5",
                token="ref_x",
                token_type_hint="refresh_token",
                timeout_sec=5.0,
            )
        self.assertEqual((revoked_rec, err_rec), (False, "http_500"))

        # 3. JWKS returning huge-int JSON raises _JwksProtocolError cleanly.
        self.idp.jwks_raw_body = b'{"keys":[],"huge":' + huge_digits + b"}"
        with _huge_int_ctx():
            with self.assertRaises(oauth._JwksProtocolError):
                oauth._fetch_and_cache_jwks(
                    self.auth_dir,
                    jwks_url=self.idp.endpoints.jwks_url,
                    timeout_sec=5.0,
                    now=self.now,
                )
        self.idp.jwks_raw_body = None

    def test_r1_6_refreshed_access_token_expired_before_use_never_returned(self) -> None:
        # Case A: expires_in=0 -> persists rotated refresh_token, raises OAuthTransientError.
        self._run_login(access_token="tok_e0_1", refresh_token="ref_e0_1")
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_e0_2",
                "refresh_token": "ref_e0_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 7200
                ),
                "expires_in": 0,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        with self.assertRaises(oauth.OAuthTransientError) as ctx_a:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )
        self.assertIn("expired before use", str(ctx_a.exception))
        raw_a = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw_a["profiles"]["default"]["status"], "connected")
        self.assertEqual(raw_a["profiles"]["default"]["refresh_token"], "ref_e0_2")
        self.assertFalse(raw_a["profiles"]["default"]["id_token_verify_pending"])

        # Case B: Slow JWKS fetch consumes short expires_in (10s) -> raises OAuthTransientError
        # while preserving rotated refresh_token on disk; subsequent refresh succeeds with new token.
        self._run_login(access_token="tok_slow_1", refresh_token="ref_slow_1")
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        cur_now = [self.now + 10.0]

        def _slow_jwks_hook() -> None:
            cur_now[0] += 15.0

        self.idp.jwks_hook = _slow_jwks_hook
        try:
            self.idp.token_handler = lambda form: (
                200,
                {
                    "access_token": "tok_slow_2",
                    "refresh_token": "ref_slow_2",
                    "id_token": self._make_id_token(
                        client_id=form["client_id"], exp=int(self.now) + 7200
                    ),
                    "expires_in": 10,
                    "scope": oauth.DEFAULT_SCOPES,
                    "token_type": "Bearer",
                },
            )
            with self.assertRaises(oauth.OAuthTransientError) as ctx_b:
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: cur_now[0],
                )
            self.assertIn("expired before use", str(ctx_b.exception))
        finally:
            self.idp.jwks_hook = None

        raw_b = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw_b["profiles"]["default"]["status"], "connected")
        self.assertEqual(raw_b["profiles"]["default"]["refresh_token"], "ref_slow_2")
        self.assertFalse(raw_b["profiles"]["default"]["id_token_verify_pending"])

        # Recover cleanly using the persisted ref_slow_2.
        seen_ref: list[str] = []

        def _recover_handler(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            seen_ref.append(form["refresh_token"])
            return 200, {
                "access_token": "tok_slow_3",
                "refresh_token": "ref_slow_3",
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _recover_handler
        res_rec = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: cur_now[0],
        )
        self.assertEqual(seen_ref, ["ref_slow_2"])
        self.assertEqual(res_rec.access_token, "tok_slow_3")
        self.assertTrue(res_rec.refreshed)

    def test_r1_7_rejected_access_token_pins_profile_across_active_profile_switch(self) -> None:
        self.assertIn("AccessTokenResult.profile", oauth.get_access_token.__doc__ or "")
        self._run_login(
            profile="default",
            issued_client_id="app_def_1",
            sub="sub_def",
            email="def@example.com",
            access_token="tok_def_1",
            refresh_token="ref_def_1",
        )
        self._run_login(
            profile="work",
            issued_client_id="app_work_1",
            sub="sub_work",
            email="work@example.com",
            access_token="tok_work_1",
            refresh_token="ref_work_1",
        )
        oauth.set_active_profile(self.auth_dir, "default")

        seen_forms: list[dict[str, str]] = []

        def _def_refresh(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            seen_forms.append(form)
            return 200, {
                "access_token": "tok_def_2",
                "refresh_token": "ref_def_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], sub="sub_def", exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.token_handler = _def_refresh
        real_acquire = oauth._acquire_lock
        switched = False

        def _switch_active_while_waiting(
            auth_dir: Path, filename: str, *, blocking: bool
        ) -> oauth.FileLock:
            nonlocal switched
            if not switched and filename == oauth.STORE_LOCK_FILENAME:
                switched = True
                # Simulate another caller switching active_profile to "work" while we wait for lock.
                with real_acquire(auth_dir, filename, blocking=True):
                    st = oauth._read_store(auth_dir)
                    assert st is not None
                    st["active_profile"] = "work"
                    oauth._write_store(auth_dir, st)
            return real_acquire(auth_dir, filename, blocking=blocking)

        with mock.patch.object(oauth, "_acquire_lock", side_effect=_switch_active_while_waiting):
            res = oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                rejected_access_token="tok_def_1",
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 10,
            )

        self.assertTrue(switched)
        self.assertEqual(res.profile, "default")
        self.assertEqual(res.account_sub, "sub_def")
        self.assertEqual(res.access_token, "tok_def_2")
        self.assertTrue(res.refreshed)
        self.assertEqual(len(seen_forms), 1)
        self.assertEqual(seen_forms[0]["refresh_token"], "ref_def_1")
        # Confirm active_profile on disk really was switched to "work" and wasn't clobbered.
        self.assertEqual(oauth.read_status(self.auth_dir)["active_profile"], "work")

    def test_r2_1_http_200_body_read_failure_clears_tokens_and_prevents_reuse(self) -> None:
        # Reading body after HTTP 200 fails with IncompleteRead / TimeoutError / ConnectionResetError ->
        # _default_http_request attaches status_code=200, _perform_refresh_locked clears tokens and
        # marks reauth_required so old refresh_token is never resubmitted.
        body_errors: list[tuple[str, BaseException]] = [
            ("incomplete_read", http.client.IncompleteRead(b'{"access_token":"par')),
            ("timeout", TimeoutError("timed out reading body")),
            ("conn_reset", ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")),
        ]
        for idx, (label, err_obj) in enumerate(body_errors):
            with self.subTest(case=label):
                cid = f"app_r2_1_{idx}"
                self._run_login(
                    issued_client_id=cid,
                    access_token=f"tok_r21_old_{idx}",
                    refresh_token=f"ref_r21_old_{idx}",
                )
                raw_before = json.loads(
                    (self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8")
                )
                saved_host_id = raw_before["profiles"]["default"]["ext_agent_host_id"]

                class _Broken200Response:
                    status = 200

                    def __enter__(self) -> _Broken200Response:
                        return self

                    def __exit__(self, *args: object) -> None:
                        return None

                    def read(self, _n: int = -1) -> bytes:
                        raise err_obj

                urlopen_calls = 0

                def _fake_urlopen(*_args: object, **_kwargs: object) -> _Broken200Response:
                    nonlocal urlopen_calls
                    urlopen_calls += 1
                    return _Broken200Response()

                with mock.patch.object(oauth.urllib.request, "urlopen", side_effect=_fake_urlopen):
                    with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx:
                        oauth.get_access_token(
                            self.auth_dir,
                            force_refresh=True,
                            endpoints=self.idp.endpoints,
                            now_fn=lambda: self.now + 10,
                        )
                    self.assertEqual(ctx.exception.code, "invalid_refresh_response")
                    self.assertIsInstance(ctx.exception.__cause__, oauth.OAuthTransientError)
                    assert isinstance(ctx.exception.__cause__, oauth.OAuthTransientError)
                    self.assertEqual(ctx.exception.__cause__.status_code, 200)
                    self.assertEqual(urlopen_calls, 1)

                    raw_after = json.loads(
                        (self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8")
                    )
                    entry_after = raw_after["profiles"]["default"]
                    self.assertEqual(entry_after["status"], "reauth_required")
                    self.assertEqual(entry_after["access_token"], "")
                    self.assertEqual(entry_after["refresh_token"], "")
                    self.assertEqual(entry_after["id_token"], "")
                    self.assertEqual(entry_after["client_id"], cid)
                    self.assertEqual(entry_after["ext_agent_host_id"], saved_host_id)

                    # Second call must fail locally with reauth_required and NEVER resubmit old refresh_token.
                    with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx2:
                        oauth.get_access_token(
                            self.auth_dir,
                            endpoints=self.idp.endpoints,
                            now_fn=lambda: self.now + 20,
                        )
                    self.assertEqual(ctx2.exception.code, "reauth_required")
                    self.assertEqual(urlopen_calls, 1)

        # Pre-status network error (status_code=None) and non-200 body read failure (status_code=502)
        # remain transient and preserve local credentials.
        self._run_login(
            issued_client_id="app_r2_1_net",
            access_token="tok_r21_net",
            refresh_token="ref_r21_net",
        )
        with mock.patch.object(
            oauth.urllib.request, "urlopen", side_effect=TimeoutError("connect timeout")
        ):
            with self.assertRaises(oauth.OAuthTransientError) as ctx_pre:
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
        self.assertIsNone(ctx_pre.exception.status_code)
        raw_net = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw_net["profiles"]["default"]["status"], "connected")
        self.assertEqual(raw_net["profiles"]["default"]["refresh_token"], "ref_r21_net")

        http_502 = urllib.error.HTTPError(
            self.idp.endpoints.token_url, 502, "Bad Gateway", {}, None  # type: ignore[arg-type]
        )
        try:
            with (
                mock.patch.object(http_502, "read", side_effect=TimeoutError("502 body timeout")),
                mock.patch.object(oauth.urllib.request, "urlopen", side_effect=http_502),
            ):
                with self.assertRaises(oauth.OAuthTransientError) as ctx_502:
                    oauth.get_access_token(
                        self.auth_dir,
                        force_refresh=True,
                        endpoints=self.idp.endpoints,
                        now_fn=lambda: self.now + 10,
                    )
        finally:
            http_502.close()
        self.assertEqual(ctx_502.exception.status_code, 502)
        raw_502 = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw_502["profiles"]["default"]["status"], "connected")
        self.assertEqual(raw_502["profiles"]["default"]["refresh_token"], "ref_r21_net")

    def test_r2_2_directory_sync_error_preserves_newly_replaced_credentials(self) -> None:
        self._run_login(
            issued_client_id="app_r2_2",
            access_token="tok_r22_old",
            refresh_token="ref_r22_old",
        )
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_r22_new",
                "refresh_token": "ref_r22_new",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        real_atomic_write = _zk_atomic_io.atomic_write_text
        write_calls = 0

        def _replace_then_dir_sync_fail(
            path: Path | str, text: str, *, encoding: str = "utf-8", mode: int = 0o600
        ) -> None:
            nonlocal write_calls
            write_calls += 1
            real_atomic_write(path, text, encoding=encoding, mode=mode)
            raise _zk_atomic_io.DirectorySyncError(
                errno.EIO, "os.replace() succeeded, but parent dir fsync failed", str(self.auth_dir)
            )

        calls_before = len(self.idp.token_requests)
        with mock.patch.object(oauth, "atomic_write_text", side_effect=_replace_then_dir_sync_fail):
            with self.assertRaises(oauth.OAuthStorageError) as ctx:
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
        self.assertNotIsInstance(ctx.exception, oauth.OAuthAuthRequiredError)
        # Only the single credential write ran; _invalidate_for_reauth was NOT invoked.
        self.assertEqual(write_calls, 1)

        raw_after = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        entry_after = raw_after["profiles"]["default"]
        self.assertEqual(entry_after["status"], "connected")
        self.assertEqual(entry_after["refresh_token"], "ref_r22_new")
        self.assertEqual(entry_after["access_token"], "tok_r22_new")
        self.assertTrue(entry_after["id_token_verify_pending"])

        # Subsequent call recovers cleanly from the preserved rotated credentials without re-refreshing.
        res = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 20,
        )
        self.assertFalse(res.refreshed)
        self.assertEqual(res.access_token, "tok_r22_new")
        self.assertEqual(len(self.idp.token_requests), calls_before + 1)
        self.assertFalse(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

    def test_r2_3_pending_reconcile_rechecks_expiry_and_refreshes_instead_of_returning_expired(
        self,
    ) -> None:
        # Exact Astra table scenario:
        # t=10000 refreshes tok_10000 (expires_at=13600, earliest_refresh_at=13600) while JWKS=503 ->
        # t=13598 enters slow path (need_refresh=False due to earliest_refresh_at=13600) ->
        # JWKS reconcile finishes at t=13602 -> rechecks expiry -> refreshes instead of returning expired tok_10000.
        self.now = 9000.0
        self._run_login(
            issued_client_id="app_r2_3",
            access_token="tok_9000",
            refresh_token="ref_9000",
        )
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_status = 503
        id_tok_10000 = self._make_id_token(
            client_id="app_r2_3",
            sub="user_alpha",
            exp=13600,
        )
        self.idp.token_handler = lambda _form: (
            200,
            {
                "access_token": "tok_10000",
                "refresh_token": "ref_10000",
                "id_token": id_tok_10000,
                "expires_in": 3600,
                "earliest_refresh_at": 13600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        r1 = oauth.get_access_token(
            self.auth_dir,
            force_refresh=True,
            endpoints=self.idp.endpoints,
            now_fn=lambda: 10000.0,
        )
        self.assertEqual(r1.access_token, "tok_10000")
        self.assertEqual(r1.expires_at, 13600)
        self.assertTrue(oauth.read_status(self.auth_dir)["id_token_verify_pending"])

        cur_now = [13598.0]
        seen_refresh_tokens: list[str] = []

        def _advance_past_expiry() -> None:
            cur_now[0] = 13602.0

        def _refresh_after_reconcile(form: dict[str, str]) -> tuple[int, dict[str, object]]:
            seen_refresh_tokens.append(form["refresh_token"])
            return 200, {
                "access_token": "tok_13602",
                "refresh_token": "ref_13602",
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            }

        self.idp.jwks_status = 200
        self.idp.jwks_hook = _advance_past_expiry
        self.idp.token_handler = _refresh_after_reconcile
        try:
            r2 = oauth.get_access_token(
                self.auth_dir,
                endpoints=self.idp.endpoints,
                now_fn=lambda: cur_now[0],
            )
        finally:
            self.idp.jwks_hook = None

        self.assertTrue(r2.refreshed)
        self.assertEqual(r2.access_token, "tok_13602")
        self.assertEqual(r2.expires_at, 13602 + 3600)
        self.assertEqual(seen_refresh_tokens, ["ref_10000"])
        raw_after = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw_after["profiles"]["default"]["status"], "connected")
        self.assertEqual(raw_after["profiles"]["default"]["refresh_token"], "ref_13602")
        self.assertFalse(raw_after["profiles"]["default"]["id_token_verify_pending"])

    def test_r2_4_legacy_pending_without_received_at_survives_omitted_id_token_refresh(
        self,
    ) -> None:
        # Legacy pending record missing id_token_received_at -> normalized fallback pins original
        # timestamp in memory so an omitted-id_token refresh during ongoing JWKS outage preserves it.
        self.now = 9000.0
        self._run_login(
            issued_client_id="app_r2_4",
            access_token="tok_9000",
            refresh_token="ref_9000",
        )
        (self.auth_dir / oauth.JWKS_CACHE_FILENAME).unlink()
        self.idp.jwks_status = 503

        id_tok_10000 = self._make_id_token(
            client_id="app_r2_4",
            sub="user_alpha",
            exp=13600,
        )
        raw_store = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        legacy = raw_store["profiles"]["default"]
        legacy["access_token"] = "tok_10000"
        legacy["refresh_token"] = "ref_10000"
        legacy["id_token"] = id_tok_10000
        legacy["expires_at"] = 13600
        legacy["obtained_at"] = 9000
        legacy["refreshed_at"] = 10000
        legacy["id_token_verify_pending"] = True
        legacy.pop("id_token_received_at", None)
        _zk_atomic_io.atomic_write_text(
            self.auth_dir / oauth.STORE_FILENAME,
            json.dumps(raw_store, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )

        # At t=14000 (expired, JWKS still 503), upstream refresh omits id_token.
        self.idp.token_handler = lambda _form: (
            200,
            {
                "access_token": "tok_14000",
                "refresh_token": "ref_14000",
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        r1 = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: 14000.0,
        )
        self.assertTrue(r1.refreshed)
        self.assertEqual(r1.access_token, "tok_14000")
        raw_mid = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        e_mid = raw_mid["profiles"]["default"]
        self.assertEqual(e_mid["refreshed_at"], 14000)
        self.assertTrue(e_mid["id_token_verify_pending"])
        self.assertEqual(e_mid["id_token_received_at"], 10000.0)

        # At t=14001 JWKS recovers: reconciles id_tok_10000 against pinned 10000.0 and keeps creds.
        self.idp.jwks_status = 200
        r2 = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: 14001.0,
        )
        self.assertFalse(r2.refreshed)
        self.assertEqual(r2.access_token, "tok_14000")
        raw_end = json.loads((self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(raw_end["profiles"]["default"]["status"], "connected")
        self.assertEqual(raw_end["profiles"]["default"]["refresh_token"], "ref_14000")
        self.assertFalse(raw_end["profiles"]["default"]["id_token_verify_pending"])
        self.assertIsNone(raw_end["profiles"]["default"]["id_token_received_at"])

        # Direct normalization checks: obtained_at fallback when refreshed_at absent; None when both 0.
        norm_obt = oauth._normalize_profile_entry(
            {
                "status": "connected",
                "access_token": "tok_norm",
                "id_token_verify_pending": True,
                "obtained_at": 9500,
            }
        )
        self.assertEqual(norm_obt["id_token_received_at"], 9500.0)
        norm_none = oauth._normalize_profile_entry(
            {"status": "connected", "access_token": "tok_norm", "id_token_verify_pending": True}
        )
        self.assertIsNone(norm_none["id_token_received_at"])

    @unittest.skipIf(os.name == "nt", "POSIX-only select(stdin) callback paste deadline/cancel test")
    def test_r2_5_stdin_paste_rechecks_deadline_and_cancel_at_unified_exit(self) -> None:
        # Case A: stdin paste finishes after total deadline -> rejected with OAuthLoginError timeout.
        cb_server_a = oauth._LoopbackCallbackServer(0, "state_r25a")
        self.addCleanup(cb_server_a.server_close)
        port_a = int(cb_server_a.server_address[1])
        redir_a = f"http://127.0.0.1:{port_a}{oauth.CALLBACK_PATH}"
        r_fd_a, w_fd_a = os.pipe()
        r_stream_a = os.fdopen(r_fd_a, "rb", closefd=True)
        self.addCleanup(r_stream_a.close)
        try:
            os.write(w_fd_a, f"{redir_a}?state=state_r25a&code=late_stdin&client_id=app_r25\n".encode("utf-8"))
        finally:
            os.close(w_fd_a)

        # 1: deadline=100+1=101, 2: loop rem=0.9, 3: unified exit check=101.5 >= 101.
        mono_a = iter([100.0, 100.1, 101.5])
        with mock.patch.object(oauth.time, "monotonic", side_effect=lambda: next(mono_a)):
            with self.assertRaises(oauth.OAuthLoginError) as ctx_a:
                oauth._wait_for_callback(
                    cb_server_a,
                    expected_state="state_r25a",
                    expected_redirect_uri=redir_a,
                    timeout_sec=1.0,
                    notify=lambda _m: None,
                    stdin_stream=r_stream_a,
                    allow_stdin_paste=True,
                    cancel_check=None,
                )
        self.assertIn("timed out", str(ctx_a.exception))
        self.assertIsNone(cb_server_a.callback_payload)

        # Case B: cancel_check flips True during stdin read -> rejected with OAuthCancelledError.
        cb_server_b = oauth._LoopbackCallbackServer(0, "state_r25b")
        self.addCleanup(cb_server_b.server_close)
        port_b = int(cb_server_b.server_address[1])
        redir_b = f"http://127.0.0.1:{port_b}{oauth.CALLBACK_PATH}"
        r_fd_b, w_fd_b = os.pipe()
        r_stream_b = os.fdopen(r_fd_b, "rb", closefd=True)
        self.addCleanup(r_stream_b.close)
        try:
            os.write(w_fd_b, f"{redir_b}?state=state_r25b&code=cancel_stdin&client_id=app_r25\n".encode("utf-8"))
        finally:
            os.close(w_fd_b)

        cancelled = False
        real_os_read = oauth.os.read

        def _read_then_cancel(fd: int, n: int) -> bytes:
            nonlocal cancelled
            data = real_os_read(fd, n)
            cancelled = True
            return data

        with mock.patch.object(oauth.os, "read", side_effect=_read_then_cancel):
            with self.assertRaises(oauth.OAuthCancelledError):
                oauth._wait_for_callback(
                    cb_server_b,
                    expected_state="state_r25b",
                    expected_redirect_uri=redir_b,
                    timeout_sec=5.0,
                    notify=lambda _m: None,
                    stdin_stream=r_stream_b,
                    allow_stdin_paste=True,
                    cancel_check=lambda: cancelled,
                )

    def test_r1_expected_account_sub_stat_sig_chmod_and_bounded_lock(self) -> None:
        import time

        self._run_login(access_token="tok_sub_a", refresh_token="ref_sub_a")
        store_path = self.auth_dir / oauth.STORE_FILENAME

        # 1. stat_signature reflects chmod on both auth_dir and chatgpt.json (POSIX mode bits)
        sig_0 = oauth.stat_signature(self.auth_dir)
        self.assertIsNotNone(sig_0)
        if os.name == "posix":
            os.chmod(store_path, 0o644)
            sig_file_open = oauth.stat_signature(self.auth_dir)
            self.assertNotEqual(sig_0, sig_file_open)
            os.chmod(store_path, 0o600)
            self.assertEqual(oauth.stat_signature(self.auth_dir), sig_0)
            os.chmod(self.auth_dir, 0o755)
            sig_dir_open = oauth.stat_signature(self.auth_dir)
            self.assertNotEqual(sig_0, sig_dir_open)
            os.chmod(self.auth_dir, 0o700)
            self.assertEqual(oauth.stat_signature(self.auth_dir), sig_0)

        # 2. expected_account_sub mismatch rejects fast-path AND force-refresh cross-account return
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_fast:
            oauth.get_access_token(
                self.auth_dir,
                expected_account_sub="sub_different",
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now,
            )
        self.assertEqual(ctx_fast.exception.code, "account_switched")

        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_force:
            oauth.get_access_token(
                self.auth_dir,
                force_refresh=True,
                expected_account_sub="sub_different",
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now,
            )
        self.assertEqual(ctx_force.exception.code, "account_switched")

        # 3. Bounded lock wait respects short timeout_sec and cancel_check
        with oauth._acquire_lock(self.auth_dir, oauth.STORE_LOCK_FILENAME, blocking=True):
            t0 = time.monotonic()
            with self.assertRaises(oauth.OAuthTransientError):
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    timeout_sec=0.06,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now,
                )
            self.assertLess(time.monotonic() - t0, 1.0)

            with self.assertRaises(oauth.OAuthCancelledError):
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    timeout_sec=5.0,
                    cancel_check=lambda: True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now,
                )

    def test_r1_make_oauth_http_request_fn_mappings_and_deadline(self) -> None:
        import time
        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.http_transport import HttpResponse, HttpTransportError
        from agent_voice_input.refiner_core import make_oauth_http_request_fn

        # 1. Body too large -> _HttpBodyTooLargeError with status_code
        fn_big = make_oauth_http_request_fn(
            {},
            transport=lambda _r: (_ for _ in ()).throw(
                HttpTransportError("too large", retry_kind="never", status_code=200, body_too_large=True)
            ),
        )
        with self.assertRaises(oauth._HttpBodyTooLargeError) as ctx_big:
            fn_big("POST", "https://auth.openai.com/oauth/token", {}, b"x=1", 5.0)
        self.assertEqual(ctx_big.exception.status_code, 200)

        # 2. HTTP 200 read-body failure -> OAuthTransientError preserving status_code=200
        fn_200 = make_oauth_http_request_fn(
            {},
            transport=lambda _r: (_ for _ in ()).throw(
                HttpTransportError("read reset", retry_kind="transient", status_code=200)
            ),
        )
        with self.assertRaises(oauth.OAuthTransientError) as ctx_200:
            fn_200("POST", "https://auth.openai.com/oauth/token", {}, b"x=1", 5.0)
        self.assertEqual(ctx_200.exception.status_code, 200)

        # 3. CancelToken -> OAuthCancelledError
        tok = CancelToken()
        tok.cancel("shutdown")
        fn_cancel = make_oauth_http_request_fn(
            {},
            cancel_token=tok,
            transport=lambda _r: HttpResponse(200, {}, b"{}"),
        )
        with self.assertRaises(oauth.OAuthCancelledError):
            fn_cancel("GET", "https://auth.openai.com/jwks", {}, None, 5.0)

        # 4. Deadline clips per-request timeout_sec and enforces max_response_bytes=2MiB
        captured_reqs = []
        dl = time.monotonic() + 0.4
        fn_dl = make_oauth_http_request_fn(
            {},
            deadline=dl,
            transport=lambda r: (captured_reqs.append(r) or HttpResponse(200, {}, b'{"ok":true}')),
        )
        st, body = fn_dl("POST", "https://auth.openai.com/oauth/token", {}, b"a=1", 30.0)
        self.assertEqual(st, 200)
        self.assertEqual(body, b'{"ok":true}')
        self.assertLessEqual(captured_reqs[0].timeout_sec, 0.5)
        self.assertEqual(captured_reqs[0].max_response_bytes, oauth._MAX_HTTP_BODY_BYTES)

    def test_connected_entry_missing_both_tokens_rejected_as_corrupted(self) -> None:
        from agent_voice_input.config import (
            Config,
            RefinerConfig,
            explain_pipeline_selection,
            inspect_chatgpt_oauth_status,
            resolve_credentials,
            select_refiner_provider,
        )

        self._run_login(access_token="tok_valid", refresh_token="ref_valid")
        store_path = self.auth_dir / oauth.STORE_FILENAME
        raw_store = json.loads(store_path.read_text(encoding="utf-8"))

        for bad_at, bad_rt in (("", ""), ("   ", "\t")):
            raw_store["profiles"]["default"]["status"] = "connected"
            raw_store["profiles"]["default"]["access_token"] = bad_at
            raw_store["profiles"]["default"]["refresh_token"] = bad_rt
            oauth._write_private_json(self.auth_dir, oauth.STORE_FILENAME, raw_store)

            with self.assertRaises(oauth.OAuthStorageError):
                oauth.read_status(self.auth_dir)
            with self.assertRaises(oauth.OAuthStorageError):
                oauth.get_access_token(self.auth_dir, endpoints=self.idp.endpoints)

            env = {
                "AGENT_VOICE_INPUT_HOME": str(self.auth_dir.parent),
                "DASHSCOPE_API_KEY": "sk-paid-dashscope-1234",
            }
            inspected = inspect_chatgpt_oauth_status(env)
            self.assertTrue(inspected["corrupted"])
            self.assertFalse(inspected["connected"])
            self.assertEqual(inspected["status"], "corrupted")

            cfg_auto = Config(refiner=RefinerConfig(provider="auto"))
            creds = resolve_credentials(cfg_auto, env)
            self.assertEqual(select_refiner_provider(cfg_auto, creds, env), "chatgpt")
            pipe = explain_pipeline_selection(cfg_auto, creds, env)
            self.assertEqual(pipe["refiner"]["provider"], "chatgpt")
            self.assertFalse(pipe["refiner"]["ready"])
            self.assertEqual(pipe["refiner"]["status_category"], "corrupted")

    def test_login_rejects_whitespace_access_token_and_preserves_existing_valid_credentials(self) -> None:
        store_path = self.auth_dir / oauth.STORE_FILENAME

        # 1. Fresh login with whitespace-only access_token and no refresh_token fails without writing a corrupt store
        with self.assertRaises(oauth.OAuthLoginError) as ctx_ws:
            self._run_login(access_token="   \t\n ", refresh_token="")
        self.assertIn("access_token", str(ctx_ws.exception))
        self.assertFalse(store_path.exists())

        # 2. Normal login succeeds and immediately round-trips cleanly via read_status & get_access_token
        login_res = self._run_login(access_token="tok_clean_valid", refresh_token="ref_clean_valid")
        self.assertEqual(login_res.profile, "default")
        st_ok = oauth.read_status(self.auth_dir)
        self.assertTrue(st_ok["connected"])
        self.assertTrue(st_ok["has_access_token"])
        self.assertTrue(st_ok["has_refresh_token"])
        tok_ok = oauth.get_access_token(
            self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now
        )
        self.assertEqual(tok_ok.access_token, "tok_clean_valid")

        # 3. Subsequent failed login returning whitespace-only access_token preserves existing valid credentials
        with self.assertRaises(oauth.OAuthLoginError):
            self._run_login(access_token="   ", refresh_token="")
        tok_after = oauth.get_access_token(
            self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now
        )
        self.assertEqual(tok_after.access_token, "tok_clean_valid")

        # 4. Defense-in-depth: _write_store itself refuses to persist unreadable connected whitespace-only entry
        bad_store = {
            "version": oauth.STORE_VERSION,
            "active_profile": "default",
            "profiles": {
                "default": {
                    **oauth._empty_profile_entry(),
                    "status": "connected",
                    "access_token": "   ",
                    "refresh_token": "",
                }
            },
        }
        with self.assertRaises(oauth.OAuthStorageError):
            oauth._write_store(self.auth_dir, bad_store)
        self.assertEqual(
            oauth.get_access_token(
                self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now
            ).access_token,
            "tok_clean_valid",
        )

    def test_corrupt_token_chars_zero_leak_and_management_self_healing(self) -> None:
        # 1. Helper & AccessTokenResult invariants: reject CR/LF, CTL, space, DEL, non-ASCII.
        self.assertTrue(oauth._is_valid_token_value("tok_ok.123-abc_~/+"))
        bad_samples = (
            ("crlf", "tok_leak_crlf\r\nX-Evil: 1", "tok_leak_crlf"),
            ("lf", "tok_leak_lf\nInjected", "tok_leak_lf"),
            ("ctl_nul", "tok_leak_nul\x00tail", "tok_leak_nul"),
            ("ctl_esc", "tok_leak_esc\x1b[31m", "tok_leak_esc"),
            ("ctl_del", "tok_leak_del\x7ftail", "tok_leak_del"),
            ("space", "tok_leak_sp tail", "tok_leak_sp"),
            ("non_ascii", "tok_leak_uni_中文", "tok_leak_uni"),
        )
        for label, bad_tok, leak_marker in bad_samples:
            with self.subTest(kind="access_token_result", case=label):
                self.assertFalse(oauth._is_valid_token_value(bad_tok))
                with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_res:
                    oauth.AccessTokenResult(
                        access_token=bad_tok,
                        profile="default",
                        account_sub="user_alpha",
                        expires_at=int(self.now) + 3600,
                    )
                self.assertEqual(ctx_res.exception.code, "invalid_token")
                self.assertNotIn(leak_marker, str(ctx_res.exception))
                self.assertNotIn(bad_tok, str(ctx_res.exception))

        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_tt:
            oauth.AccessTokenResult(
                access_token="tok_valid_tt",
                profile="default",
                account_sub="user_alpha",
                expires_at=int(self.now) + 3600,
                token_type="Bearer\r\nBad",
            )
        self.assertEqual(ctx_tt.exception.code, "invalid_token")
        self.assertNotIn("Bearer", str(ctx_tt.exception))

        # 2. HTTP request construction rejects invalid header names/values BEFORE putheader/urlopen
        #    and never leaks Authorization token values into exception diagnostics.
        for label, bad_tok, leak_marker in bad_samples:
            if label == "space":
                continue  # Spaces are legal in generic HTTP header values; rejected at token layer.
            with self.subTest(kind="http_header_guard", case=label):
                with mock.patch.object(
                    oauth.urllib.request,
                    "urlopen",
                    side_effect=AssertionError("urlopen must not be called for invalid header"),
                ):
                    with self.assertRaises(oauth.OpenAIOAuthError) as ctx_hdr:
                        oauth._default_http_request(
                            "GET",
                            "http://127.0.0.1:9/test",
                            {"Authorization": f"Bearer {bad_tok}"},
                            None,
                            1.0,
                        )
                self.assertNotIn(leak_marker, str(ctx_hdr.exception))
                self.assertNotIn(bad_tok, str(ctx_hdr.exception))
                self.assertNotIn("Bearer", str(ctx_hdr.exception))

        with self.assertRaises(oauth.OpenAIOAuthError):
            oauth._default_http_request(
                "GET",
                "http://127.0.0.1:9/test",
                {"Bad:Header": "ok"},
                None,
                1.0,
            )

        # 3. Stored polluted access_token / refresh_token / token_type:
        #    - Runtime reads (get_access_token, maybe_keepalive_refresh) strictly reject / refuse
        #      without leaking the raw token.
        #    - Management read_status reports reauth_required + invalid_token without leaking raw token.
        #    - Management logout cleans up locally without sending polluted tokens to revoke.
        #    - Management login cleanly overwrites and self-heals the corrupted profile.
        store_path = self.auth_dir / oauth.STORE_FILENAME
        corrupt_disk_cases = (
            ("bad_access_crlf", "tok_disk_crlf\r\nX: 1", "ref_disk_ok_1", "Bearer", False, True, "tok_disk_crlf"),
            ("bad_access_ctl", "tok_disk_ctl\x07x", "ref_disk_ok_2", "Bearer", False, True, "tok_disk_ctl"),
            ("bad_access_space", "tok_disk_sp tail", "ref_disk_ok_sp", "Bearer", False, True, "tok_disk_sp"),
            ("bad_access_nonascii", "tok_disk_中文", "ref_disk_ok_3", "Bearer", False, True, "tok_disk_中文"),
            ("bad_refresh_crlf", "tok_disk_ok_4", "ref_disk_crlf\r\nX: 1", "Bearer", True, False, "ref_disk_crlf"),
            ("bad_refresh_nonascii", "tok_disk_ok_5", "ref_disk_中文", "Bearer", True, False, "ref_disk_中文"),
            ("bad_both_ctl", "tok_both_ctl\x00a", "ref_both_ctl\n", "Bearer", False, False, "tok_both_ctl"),
            ("bad_token_type", "tok_disk_ok_7", "ref_disk_ok_7", "Bearer\r\nBad", True, True, "Bearer\r\nBad"),
        )
        for label, disk_at, disk_rt, disk_tt, exp_has_at, exp_has_rt, leak_marker in corrupt_disk_cases:
            with self.subTest(kind="disk_corrupt_recovery", case=label):
                self._run_login(access_token="tok_seed", refresh_token="ref_seed")
                raw = json.loads(store_path.read_text(encoding="utf-8"))
                raw["profiles"]["default"]["access_token"] = disk_at
                raw["profiles"]["default"]["refresh_token"] = disk_rt
                raw["profiles"]["default"]["token_type"] = disk_tt
                raw["profiles"]["default"]["obtained_at"] = int(self.now) - 30 * 86400
                raw["profiles"]["default"]["refreshed_at"] = int(self.now) - 30 * 86400
                oauth._write_private_json(self.auth_dir, oauth.STORE_FILENAME, raw)

                # _write_store refuses to persist polluted tokens directly.
                with self.assertRaises(oauth.OAuthStorageError) as ctx_ws:
                    oauth._write_store(self.auth_dir, raw)
                self.assertNotIn(leak_marker, str(ctx_ws.exception))

                # Runtime get_access_token strictly rejects with OAuthAuthRequiredError (zero leak).
                token_calls_before = len(self.idp.token_requests)
                with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_get:
                    oauth.get_access_token(
                        self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
                    )
                self.assertEqual(ctx_get.exception.code, "invalid_token")
                self.assertNotIn(leak_marker, str(ctx_get.exception))
                self.assertNotIn(disk_at, str(ctx_get.exception))
                self.assertNotIn(disk_rt, str(ctx_get.exception))
                self.assertEqual(len(self.idp.token_requests), token_calls_before)

                # Keepalive refuses to refresh corrupted profile.
                self.assertFalse(
                    oauth.maybe_keepalive_refresh(
                        self.auth_dir,
                        endpoints=self.idp.endpoints,
                        now_fn=lambda: self.now + 5,
                    )
                )
                self.assertEqual(len(self.idp.token_requests), token_calls_before)

                # Management read_status safely reports reauth_required without leaking raw token.
                st = oauth.read_status(self.auth_dir)
                self.assertTrue(st["exists"])
                self.assertTrue(st["permissions_ok"])
                self.assertEqual(st["status"], "reauth_required")
                self.assertFalse(st["connected"])
                self.assertEqual(st["has_access_token"], exp_has_at)
                self.assertEqual(st["has_refresh_token"], exp_has_rt)
                self.assertEqual(st["last_error"], "invalid_token")
                st_serialized = json.dumps(st)
                self.assertNotIn(leak_marker, st_serialized)
                self.assertNotIn(disk_at, st_serialized)
                self.assertNotIn(disk_rt, st_serialized)

                # Management login overwrites and self-heals the corrupted profile.
                healed = self._run_login(
                    access_token="tok_healed_login",
                    refresh_token="ref_healed_login",
                )
                self.assertEqual(healed.profile, "default")
                self.assertTrue(oauth.read_status(self.auth_dir)["connected"])
                self.assertEqual(
                    oauth.get_access_token(
                        self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
                    ).access_token,
                    "tok_healed_login",
                )

                # Re-corrupt and verify management logout clears cleanly and never revokes polluted tokens.
                raw_out = json.loads(store_path.read_text(encoding="utf-8"))
                raw_out["profiles"]["default"]["access_token"] = disk_at
                raw_out["profiles"]["default"]["refresh_token"] = disk_rt
                raw_out["profiles"]["default"]["token_type"] = disk_tt
                oauth._write_private_json(self.auth_dir, oauth.STORE_FILENAME, raw_out)

                revokes_before = len(self.idp.revoke_requests)
                out = oauth.logout(self.auth_dir, endpoints=self.idp.endpoints)
                self.assertTrue(out.had_tokens)
                self.assertNotIn(leak_marker, out.revoke_error)
                if exp_has_rt or exp_has_at:
                    self.assertEqual(len(self.idp.revoke_requests), revokes_before + 1)
                    sent_tok = self.idp.revoke_requests[-1]["token"]
                    self.assertTrue(oauth._is_valid_token_value(sent_tok))
                else:
                    self.assertEqual(len(self.idp.revoke_requests), revokes_before)
                    self.assertFalse(out.revoked)
                    self.assertEqual(out.revoke_error, "")
                st_logged_out = oauth.read_status(self.auth_dir)
                self.assertEqual(st_logged_out["status"], "logged_out")
                self.assertFalse(st_logged_out["has_access_token"])
                self.assertFalse(st_logged_out["has_refresh_token"])

        # 4. Upstream login & refresh responses returning polluted tokens are rejected without leakage.
        self._run_login(access_token="tok_keep_ok", refresh_token="ref_keep_ok")
        with self.assertRaises(oauth.OAuthLoginError) as ctx_login_at:
            self._run_login(access_token="tok_up_crlf\r\nX: 1", refresh_token="ref_up_ok")
        self.assertNotIn("tok_up_crlf", str(ctx_login_at.exception))

        with self.assertRaises(oauth.OAuthLoginError) as ctx_login_rt:
            self._run_login(access_token="tok_up_ok", refresh_token="ref_up_ctl\x00bad")
        self.assertNotIn("ref_up_ctl", str(ctx_login_rt.exception))
        # Existing valid credentials remain untouched after failed login.
        self.assertEqual(
            oauth.get_access_token(
                self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
            ).access_token,
            "tok_keep_ok",
        )

        # Upstream refresh returning polluted access_token (with or without refresh_token) or polluted
        # refresh_token invalidates for reauth without leaking raw token values.
        for bad_payload, leak_marker in (
            ({"access_token": "tok_ref_crlf\r\nX: 1"}, "tok_ref_crlf"),
            ({"access_token": "tok_ref_ok", "refresh_token": "ref_ref_中文"}, "ref_ref_中文"),
        ):
            self._run_login(access_token="tok_pre_ref", refresh_token="ref_pre_ref")
            self.idp.token_handler = lambda _form, p=bad_payload: (200, p)
            with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_ref:
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
            self.assertEqual(ctx_ref.exception.code, "invalid_refresh_response")
            self.assertNotIn(leak_marker, str(ctx_ref.exception))
            self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

        # Login with empty refresh_token & invalid token_type normalizes cleanly to "" / "Bearer".
        self._run_login(
            access_token="tok_no_ref_ok",
            refresh_token="",
            token_type="Bearer\r\nBad",
        )
        tok_no_ref = oauth.get_access_token(
            self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
        )
        self.assertEqual(tok_no_ref.access_token, "tok_no_ref_ok")
        self.assertEqual(tok_no_ref.token_type, "Bearer")
        self.assertFalse(oauth.read_status(self.auth_dir)["has_refresh_token"])

        # Refresh returning invalid token_type falls back cleanly to existing valid token_type.
        self._run_login(access_token="tok_tt_ref_1", refresh_token="ref_tt_ref_1")
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_tt_ref_2",
                "refresh_token": "ref_tt_ref_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer\r\nBad",
            },
        )
        tok_tt_ref = oauth.get_access_token(
            self.auth_dir,
            force_refresh=True,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 10,
        )
        self.assertEqual(tok_tt_ref.access_token, "tok_tt_ref_2")
        self.assertEqual(tok_tt_ref.token_type, "Bearer")

    @unittest.skipIf(os.name == "nt", "POSIX-only mkfifo nonblocking rejection test")
    def test_fifo_nonblocking_rejection_and_post_replace_error_preservation(self) -> None:
        # 1. FIFO standing in for chatgpt.json or jwks_cache.json must fail immediately (O_NONBLOCK)
        #    without blocking for a writer.
        fifo_dir = Path(self._tmp.name) / "fifo-auth"
        os.mkdir(fifo_dir, 0o700)
        fifo_store = fifo_dir / oauth.STORE_FILENAME
        os.mkfifo(fifo_store, 0o600)

        t0 = time.monotonic()
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.read_status(fifo_dir)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.get_access_token(fifo_dir, endpoints=self.idp.endpoints)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth.logout(fifo_dir, endpoints=self.idp.endpoints)
        with self.assertRaises(oauth.OAuthStorageError):
            oauth._read_private_json(fifo_store)
        self.assertLess(time.monotonic() - t0, 1.0)

        fifo_jwks_dir = Path(self._tmp.name) / "fifo-jwks"
        os.mkdir(fifo_jwks_dir, 0o700)
        os.mkfifo(fifo_jwks_dir / oauth.JWKS_CACHE_FILENAME, 0o600)
        t1 = time.monotonic()
        with self.assertRaises(oauth.OAuthStorageError):
            oauth._read_jwks_cache(fifo_jwks_dir)
        self.assertLess(time.monotonic() - t1, 1.0)

        # 2. Post-replace DirectorySyncError (parent dir fsync failure after os.replace())
        #    must map to _PostReplaceSyncError and NEVER trigger _invalidate_for_reauth().
        self._run_login(
            issued_client_id="app_post_dir_sync",
            access_token="tok_old_dir_sync",
            refresh_token="ref_old_dir_sync",
        )
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_new_dir_sync",
                "refresh_token": "ref_new_dir_sync",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        real_atomic_write = _zk_atomic_io.atomic_write_text
        write_calls = 0

        def _replace_then_dir_sync_fail(
            path: Path | str,
            text: str,
            *,
            encoding: str = "utf-8",
            mode: int = 0o600,
        ) -> None:
            nonlocal write_calls
            write_calls += 1
            real_atomic_write(path, text, encoding=encoding, mode=mode)
            raise _zk_atomic_io.DirectorySyncError(
                errno.EIO, "parent dir fsync failed after replace", str(self.auth_dir)
            )

        calls_before = len(self.idp.token_requests)
        with mock.patch.object(
            oauth, "atomic_write_text", side_effect=_replace_then_dir_sync_fail
        ):
            with self.assertRaises(oauth._PostReplaceSyncError) as ctx_post:
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
        self.assertNotIsInstance(ctx_post.exception, oauth.OAuthAuthRequiredError)
        self.assertEqual(write_calls, 1)

        raw_after = json.loads(
            (self.auth_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8")
        )
        entry_after = raw_after["profiles"]["default"]
        self.assertEqual(entry_after["status"], "connected")
        self.assertEqual(entry_after["access_token"], "tok_new_dir_sync")
        self.assertEqual(entry_after["refresh_token"], "ref_new_dir_sync")
        self.assertTrue(entry_after["id_token_verify_pending"])

        # Next call reconciles and returns the preserved rotated token without re-refreshing.
        rec = oauth.get_access_token(
            self.auth_dir,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 20,
        )
        self.assertFalse(rec.refreshed)
        self.assertEqual(rec.access_token, "tok_new_dir_sync")
        self.assertEqual(len(self.idp.token_requests), calls_before + 1)

        # 3. Negative control: pre-replace OSError maps to plain OAuthStorageError (NOT
        #    _PostReplaceSyncError) and triggers _invalidate_for_reauth() so stale
        #    refresh_token is never reused after HTTP 200.
        self._run_login(
            issued_client_id="app_pre_fail",
            access_token="tok_pre_fail",
            refresh_token="ref_pre_fail",
        )
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_never_written",
                "refresh_token": "ref_never_written",
                "id_token": self._make_id_token(
                    client_id=form["client_id"], exp=int(self.now) + 7200
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        real_atomic_write = _zk_atomic_io.atomic_write_text
        fail_first = True

        def _fail_first_pre_replace(
            path: Path | str, text: str, *, encoding: str = "utf-8", mode: int = 0o600
        ) -> None:
            nonlocal fail_first
            if fail_first:
                fail_first = False
                raise OSError(errno.ENOSPC, "No space left on device")
            real_atomic_write(path, text, encoding=encoding, mode=mode)

        with mock.patch.object(oauth, "atomic_write_text", side_effect=_fail_first_pre_replace):
            with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_pre:
                oauth.get_access_token(
                    self.auth_dir,
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
        self.assertEqual(ctx_pre.exception.code, "store_write_failed")
        self.assertEqual(oauth.read_status(self.auth_dir)["status"], "reauth_required")

    def test_corrupted_other_profile_does_not_block_refresh_reauth_or_logout(self) -> None:
        store_path = self.auth_dir / oauth.STORE_FILENAME
        self._run_login(
            profile="default",
            issued_client_id="app_default_iso",
            sub="user_default",
            email="default@example.com",
            access_token="tok_default_1",
            refresh_token="ref_default_1",
        )
        self._run_login(
            profile="work",
            issued_client_id="app_work_iso",
            sub="user_work",
            email="work@example.com",
            access_token="tok_work_seed",
            refresh_token="ref_work_seed",
        )

        # Corrupt 'work' profile on disk with CRLF-polluted tokens.
        bad_work_at = "tok_work_crlf\r\nX-Inject: 1"
        bad_work_rt = "ref_work_crlf\r\nY-Inject: 2"
        raw = json.loads(store_path.read_text(encoding="utf-8"))
        raw["profiles"]["work"]["access_token"] = bad_work_at
        raw["profiles"]["work"]["refresh_token"] = bad_work_rt
        raw["active_profile"] = "default"
        oauth._write_private_json(self.auth_dir, oauth.STORE_FILENAME, raw)

        # 1. Refresh rotation & persistence for 'default' succeeds despite corrupted 'work'.
        self.idp.token_handler = lambda form: (
            200,
            {
                "access_token": "tok_default_2",
                "refresh_token": "ref_default_2",
                "id_token": self._make_id_token(
                    client_id=form["client_id"],
                    sub="user_default",
                    email="default@example.com",
                    exp=int(self.now) + 7200,
                ),
                "expires_in": 3600,
                "scope": oauth.DEFAULT_SCOPES,
                "token_type": "Bearer",
            },
        )
        refreshed = oauth.get_access_token(
            self.auth_dir,
            profile="default",
            force_refresh=True,
            endpoints=self.idp.endpoints,
            now_fn=lambda: self.now + 10,
        )
        self.assertTrue(refreshed.refreshed)
        self.assertEqual(refreshed.access_token, "tok_default_2")
        saved = json.loads(store_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["profiles"]["default"]["access_token"], "tok_default_2")
        self.assertEqual(saved["profiles"]["default"]["refresh_token"], "ref_default_2")
        self.assertFalse(saved["profiles"]["default"]["id_token_verify_pending"])

        # Accessing corrupted 'work' itself is still rejected without echoing raw bad tokens.
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_work:
            oauth.get_access_token(
                self.auth_dir,
                profile="work",
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 15,
            )
        self.assertEqual(ctx_work.exception.code, "invalid_token")
        self.assertNotIn("tok_work_crlf", str(ctx_work.exception))
        self.assertNotIn("ref_work_crlf", str(ctx_work.exception))

        # 2. _invalidate_for_reauth() on 'default' succeeds despite corrupted 'work'.
        self.idp.token_handler = lambda _form: (400, {"error": "invalid_grant"})
        with self.assertRaises(oauth.OAuthAuthRequiredError) as ctx_reauth:
            oauth.get_access_token(
                self.auth_dir,
                profile="default",
                force_refresh=True,
                endpoints=self.idp.endpoints,
                now_fn=lambda: self.now + 20,
            )
        self.assertEqual(ctx_reauth.exception.code, "invalid_grant")
        self.assertNotIn("tok_work_crlf", str(ctx_reauth.exception))
        self.assertNotIn("ref_work_crlf", str(ctx_reauth.exception))
        st_default_reauth = oauth.read_status(self.auth_dir, profile="default")
        self.assertEqual(st_default_reauth["status"], "reauth_required")
        self.assertFalse(st_default_reauth["has_access_token"])
        self.assertFalse(st_default_reauth["has_refresh_token"])

        # 3. Login + logout on 'default' (and active-profile switch) succeed despite corrupted 'work'.
        self._run_login(
            profile="default",
            issued_client_id="app_default_iso",
            sub="user_default",
            email="default@example.com",
            access_token="tok_default_3",
            refresh_token="ref_default_3",
        )
        self.assertEqual(oauth.set_active_profile(self.auth_dir, "default"), "default")
        revokes_before = len(self.idp.revoke_requests)
        out = oauth.logout(
            self.auth_dir,
            profile="default",
            endpoints=self.idp.endpoints,
        )
        self.assertTrue(out.had_tokens)
        self.assertTrue(out.revoked)
        self.assertNotIn("tok_work_crlf", out.revoke_error)
        self.assertNotIn("ref_work_crlf", out.revoke_error)
        self.assertEqual(len(self.idp.revoke_requests), revokes_before + 1)
        self.assertEqual(self.idp.revoke_requests[-1]["token"], "ref_default_3")
        st_default_out = oauth.read_status(self.auth_dir, profile="default")
        self.assertEqual(st_default_out["status"], "logged_out")
        self.assertFalse(st_default_out["has_access_token"])
        self.assertFalse(st_default_out["has_refresh_token"])

    def test_whitespace_only_connected_profile_self_heals_via_login_and_logout(self) -> None:
        store_path = self.auth_dir / oauth.STORE_FILENAME
        self._run_login(
            profile="default",
            issued_client_id="app_ws_heal",
            access_token="tok_ws_seed",
            refresh_token="ref_ws_seed",
        )

        def _write_blank_connected(at_val: str, rt_val: str) -> None:
            raw = json.loads(store_path.read_text(encoding="utf-8"))
            raw["profiles"]["default"]["status"] = "connected"
            raw["profiles"]["default"]["access_token"] = at_val
            raw["profiles"]["default"]["refresh_token"] = rt_val
            raw["profiles"]["default"]["id_token"] = ""
            oauth._write_private_json(self.auth_dir, oauth.STORE_FILENAME, raw)

        for at_val, rt_val in (("   \t ", ""), ("   ", "\t  ")):
            with self.subTest(access_token=repr(at_val), refresh_token=repr(rt_val)):
                # 1. read_status() and get_access_token() still reject blank connected tokens.
                _write_blank_connected(at_val, rt_val)
                with self.assertRaises(oauth.OAuthStorageError):
                    oauth.read_status(self.auth_dir)
                with self.assertRaises(oauth.OAuthStorageError):
                    oauth.get_access_token(self.auth_dir, endpoints=self.idp.endpoints)

                # 2. Management login atomically overwrites and self-heals the corrupted profile.
                healed = self._run_login(
                    profile="default",
                    issued_client_id="app_ws_heal",
                    access_token="tok_ws_healed",
                    refresh_token="ref_ws_healed",
                )
                self.assertEqual(healed.profile, "default")
                st_ok = oauth.read_status(self.auth_dir)
                self.assertTrue(st_ok["connected"])
                self.assertEqual(
                    oauth.get_access_token(
                        self.auth_dir, endpoints=self.idp.endpoints, now_fn=lambda: self.now + 5
                    ).access_token,
                    "tok_ws_healed",
                )

                # 3. Management logout cleanly clears blank connected tokens without sending revoke.
                _write_blank_connected(at_val, rt_val)
                revokes_before = len(self.idp.revoke_requests)
                out = oauth.logout(self.auth_dir, endpoints=self.idp.endpoints)
                self.assertEqual(len(self.idp.revoke_requests), revokes_before)
                self.assertFalse(out.revoked)
                self.assertEqual(out.revoke_error, "")
                st_out = oauth.read_status(self.auth_dir)
                self.assertEqual(st_out["status"], "logged_out")
                self.assertFalse(st_out["connected"])
                self.assertFalse(st_out["has_access_token"])
                self.assertFalse(st_out["has_refresh_token"])

    def test_write_private_json_pre_replace_vs_directory_sync_error(self) -> None:
        fresh_dir = Path(self._tmp.name) / "fresh-write-contract-auth"
        oauth._ensure_auth_dir(fresh_dir)
        real_atomic_write = _zk_atomic_io.atomic_write_text

        # Pre-replace OSError and UnsafeTargetError map to plain OAuthStorageError (never _PostReplaceSyncError).
        for exc in (
            OSError(errno.ENOSPC, "no space"),
            _zk_atomic_io.UnsafeTargetError(errno.ELOOP, "symlink target"),
        ):
            with self.subTest(pre_exc=type(exc).__name__):
                with mock.patch.object(oauth, "atomic_write_text", side_effect=exc):
                    with self.assertRaises(oauth.OAuthStorageError) as ctx_pre:
                        oauth._write_private_json(fresh_dir, oauth.STORE_FILENAME, {"k": 1})
                self.assertNotIsInstance(ctx_pre.exception, oauth._PostReplaceSyncError)

        # Post-replace DirectorySyncError maps unambiguously to _PostReplaceSyncError on fresh & existing targets.
        def _replace_then_dir_sync_err(
            path: Path | str, text: str, *, encoding: str = "utf-8", mode: int = 0o600
        ) -> None:
            real_atomic_write(path, text, encoding=encoding, mode=mode)
            raise _zk_atomic_io.DirectorySyncError(
                errno.EIO, "parent dir fsync failed", str(fresh_dir)
            )

        with mock.patch.object(
            oauth, "atomic_write_text", side_effect=_replace_then_dir_sync_err
        ):
            with self.assertRaises(oauth._PostReplaceSyncError):
                oauth._write_private_json(fresh_dir, oauth.STORE_FILENAME, {"k": 2})
            with self.assertRaises(oauth._PostReplaceSyncError):
                oauth._write_private_json(fresh_dir, oauth.STORE_FILENAME, {"k": 3})
        self.assertEqual(
            json.loads((fresh_dir / oauth.STORE_FILENAME).read_text(encoding="utf-8")),
            {"k": 3},
        )

    def test_blank_connected_other_profile_does_not_block_target_profile(self) -> None:
        store_path = self.auth_dir / oauth.STORE_FILENAME
        self._run_login(
            profile="work",
            issued_client_id="app_work_blank",
            sub="user_work",
            email="work@example.com",
            access_token="tok_work_seed",
            refresh_token="ref_work_seed",
        )

        for blank_at, blank_rt in (("   ", "\t"), ("", "")):
            with self.subTest(work_at=repr(blank_at), work_rt=repr(blank_rt)):
                # Corrupt 'work' with blank connected tokens while 'default' is logged in / used.
                raw = json.loads(store_path.read_text(encoding="utf-8"))
                raw["profiles"]["work"]["status"] = "connected"
                raw["profiles"]["work"]["access_token"] = blank_at
                raw["profiles"]["work"]["refresh_token"] = blank_rt
                raw["profiles"]["work"]["id_token"] = ""
                oauth._write_private_json(self.auth_dir, oauth.STORE_FILENAME, raw)

                # 1. Login on 'default' succeeds despite blank-connected 'work'.
                self._run_login(
                    profile="default",
                    issued_client_id="app_default_blank_iso",
                    sub="user_default",
                    email="default@example.com",
                    access_token="tok_default_ok_1",
                    refresh_token="ref_default_ok_1",
                )

                # 2. read_status & get_access_token for 'default' succeed; 'work' still fails as corrupted.
                st_default = oauth.read_status(self.auth_dir, profile="default")
                self.assertTrue(st_default["connected"])
                self.assertEqual(st_default["profile"], "default")
                self.assertTrue(oauth.read_status(self.auth_dir)["connected"])

                tok_default = oauth.get_access_token(
                    self.auth_dir,
                    profile="default",
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 5,
                )
                self.assertEqual(tok_default.access_token, "tok_default_ok_1")

                with self.assertRaises(oauth.OAuthStorageError):
                    oauth.read_status(self.auth_dir, profile="work")
                with self.assertRaises(oauth.OAuthStorageError):
                    oauth.get_access_token(
                        self.auth_dir,
                        profile="work",
                        endpoints=self.idp.endpoints,
                        now_fn=lambda: self.now + 5,
                    )

                # 3. Refresh & keepalive on 'default' succeed despite blank-connected 'work'.
                refresh_seq = iter(["2", "3"])
                self.idp.token_handler = lambda form, seq=refresh_seq: (
                    200,
                    {
                        "access_token": f"tok_default_ok_{next(seq)}",
                        "refresh_token": "ref_default_ok_rotated",
                        "id_token": self._make_id_token(
                            client_id=form["client_id"],
                            sub="user_default",
                            email="default@example.com",
                            exp=int(self.now) + 14 * 86400,
                        ),
                        "expires_in": 3600,
                        "scope": oauth.DEFAULT_SCOPES,
                        "token_type": "Bearer",
                    },
                )
                refreshed = oauth.get_access_token(
                    self.auth_dir,
                    profile="default",
                    force_refresh=True,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 10,
                )
                self.assertTrue(refreshed.refreshed)
                self.assertEqual(refreshed.access_token, "tok_default_ok_2")

                did_keepalive = oauth.maybe_keepalive_refresh(
                    self.auth_dir,
                    max_age_sec=60,
                    endpoints=self.idp.endpoints,
                    now_fn=lambda: self.now + 120,
                )
                self.assertTrue(did_keepalive)

                # 4. Logout on 'default' succeeds despite blank-connected 'work'.
                out = oauth.logout(
                    self.auth_dir,
                    profile="default",
                    endpoints=self.idp.endpoints,
                )
                self.assertTrue(out.had_tokens)
                self.assertEqual(
                    oauth.read_status(self.auth_dir, profile="default")["status"],
                    "logged_out",
                )

                # 5. When active_profile is 'work', maybe_keepalive_refresh rejects it as corrupted,
                #    while explicit read_status(profile="default") remains unaffected.
                self.assertEqual(oauth.set_active_profile(self.auth_dir, "work"), "work")
                with self.assertRaises(oauth.OAuthStorageError):
                    oauth.maybe_keepalive_refresh(
                        self.auth_dir,
                        max_age_sec=0,
                        endpoints=self.idp.endpoints,
                        now_fn=lambda: self.now + 200,
                    )
                self.assertEqual(
                    oauth.read_status(self.auth_dir, profile="default")["status"],
                    "logged_out",
                )


class TestOpenAIOAuthWindowsCompat(unittest.TestCase):
    """Cross-platform unit tests for Windows OAuth storage, owner/ACL guards, reparse checks, and browser launch."""

    @staticmethod
    def _make_fake_win32_sec_api(
        *,
        user_sid: str = "S-1-5-21-1000",
        token_owner_sid: str | None = "S-1-5-21-1000",
        path_owners: dict[str, str] | None = None,
        default_owner_sid: str = "S-1-5-21-1000",
        default_dacl_aces: list[tuple[int, str]] | None | object = ...,
        path_dacl_aces: dict[str, list[tuple[int, str]] | None] | None = None,
        open_token_ok: bool = True,
        get_info_rc: int = 0,
        convert_sd_ok: bool = True,
        get_dacl_ok: bool = True,
        set_info_rc: int = 0,
        create_wk_sid_ok: bool = True,
        get_acl_info_ok: bool = True,
        get_ace_ok: bool = True,
    ) -> tuple[types.SimpleNamespace, dict[str, object]]:
        import ctypes

        class _FakeAclSizeInfo(ctypes.Structure):
            _fields_ = [
                ("AceCount", ctypes.c_uint32),
                ("AclBytesInUse", ctypes.c_uint32),
                ("AclBytesFree", ctypes.c_uint32),
            ]

        if default_dacl_aces is ...:
            eff_default_aces: list[tuple[int, str]] | None = [
                (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-18"),
                (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-32-544"),
                (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, user_sid),
            ]
        else:
            eff_default_aces = default_dacl_aces  # type: ignore[assignment]

        state: dict[str, object] = {
            "last_error": 0,
            "sddls": [],
            "set_calls": [],
            "get_info_sec_masks": [],
            "closed_handles": [],
            "freed_ptrs": [],
        }
        sid_by_ptr: dict[int, str] = {}
        str_by_ptr: dict[int, str] = {}
        dacl_aces_by_ptr: dict[int, list[tuple[int, str]]] = {}
        ace_hdr_by_ptr: dict[int, bytes] = {}
        next_ptr = [0x1000]

        def _alloc(mapping: dict[int, str], val: str) -> int:
            p = next_ptr[0]
            next_ptr[0] += 0x40
            mapping[p] = val
            return p

        def _set_last_error(v: int) -> None:
            state["last_error"] = v

        def _get_last_error() -> int:
            return int(state["last_error"])  # type: ignore[arg-type]

        def _open_process_token(_proc: object, _access: int, out_h: object) -> int:
            if not open_token_ok:
                state["last_error"] = 5
                return 0
            out_h._obj.value = 0x777  # type: ignore[attr-defined]
            return 1

        def _get_token_information(
            _tok: int, info_class: int, buf: object, buf_len: int, out_needed: object
        ) -> int:
            ptr_size = ctypes.sizeof(ctypes.c_void_p)
            sid_val = user_sid if info_class == oauth._WIN32_TOKEN_USER else token_owner_sid
            if sid_val is None:
                state["last_error"] = 1
                return 0
            if buf is None or buf_len < ptr_size:
                out_needed._obj.value = ptr_size  # type: ignore[attr-defined]
                state["last_error"] = oauth._WIN32_ERROR_INSUFFICIENT_BUFFER
                return 0
            sid_ptr = _alloc(sid_by_ptr, sid_val)
            ctypes.c_void_p.from_buffer(buf).value = sid_ptr  # type: ignore[arg-type]
            out_needed._obj.value = ptr_size  # type: ignore[attr-defined]
            return 1

        def _convert_sid_to_string_sid(sid_ptr: int, out_str_ptr: object) -> int:
            if sid_ptr not in sid_by_ptr:
                state["last_error"] = 87
                return 0
            str_ptr = _alloc(str_by_ptr, sid_by_ptr[sid_ptr])
            out_str_ptr._obj.value = str_ptr  # type: ignore[attr-defined]
            return 1

        def _convert_string_sd_to_sd(sddl: str, _rev: int, out_sd: object, _out_sz: object) -> int:
            state["sddls"].append(sddl)  # type: ignore[attr-defined]
            if not convert_sd_ok:
                state["last_error"] = 87
                return 0
            out_sd._obj.value = 0x9001  # type: ignore[attr-defined]
            return 1

        def _get_sd_dacl(_sd: int, out_present: object, out_dacl: object, out_defaulted: object) -> int:
            if not get_dacl_ok:
                return 0
            out_present._obj.value = 1  # type: ignore[attr-defined]
            out_dacl._obj.value = 0x9002  # type: ignore[attr-defined]
            out_defaulted._obj.value = 0  # type: ignore[attr-defined]
            return 1

        def _get_named_security_info(
            path_str: str,
            _obj_type: int,
            sec_info: int,
            out_owner: object,
            _g: object,
            out_dacl: object,
            _s: object,
            out_sd: object,
        ) -> int:
            state["get_info_sec_masks"].append(sec_info)  # type: ignore[attr-defined]
            if get_info_rc != 0:
                return get_info_rc
            if out_owner is not None:
                owner = (path_owners or {}).get(path_str, default_owner_sid)
                out_owner._obj.value = _alloc(sid_by_ptr, owner)  # type: ignore[attr-defined]
            if out_dacl is not None:
                if path_dacl_aces is not None and path_str in path_dacl_aces:
                    aces = path_dacl_aces[path_str]
                else:
                    aces = eff_default_aces
                if aces is None:
                    out_dacl._obj.value = 0  # type: ignore[attr-defined]
                else:
                    dacl_p = next_ptr[0]
                    next_ptr[0] += 0x40
                    dacl_aces_by_ptr[dacl_p] = list(aces)
                    out_dacl._obj.value = dacl_p  # type: ignore[attr-defined]
            out_sd._obj.value = 0x8001  # type: ignore[attr-defined]
            return 0

        def _set_named_security_info(
            path_str: str,
            obj_type: int,
            sec_info: int,
            _o: object,
            _g: object,
            dacl_ptr: int,
            _s: object,
        ) -> int:
            state["set_calls"].append((path_str, obj_type, sec_info, dacl_ptr))  # type: ignore[attr-defined]
            return set_info_rc

        def _create_well_known_sid(wk_type: int, _dom: object, buf: object, _cb: object) -> int:
            if not create_wk_sid_ok:
                state["last_error"] = 87
                return 0
            wk_map = {
                oauth._WIN32_WELL_KNOWN_LOCAL_SYSTEM_SID: "S-1-5-18",
                oauth._WIN32_WELL_KNOWN_BUILTIN_ADMIN_SID: "S-1-5-32-544",
            }
            if wk_type not in wk_map:
                state["last_error"] = 87
                return 0
            sid_by_ptr[ctypes.addressof(buf)] = wk_map[wk_type]  # type: ignore[arg-type]
            return 1

        def _get_acl_information(dacl_p: int, out_info: object, _sz: int, info_class: int) -> int:
            if not get_acl_info_ok or info_class != oauth._WIN32_ACL_SIZE_INFORMATION:
                return 0
            aces = dacl_aces_by_ptr.get(dacl_p)
            if aces is None:
                return 0
            out_info._obj.AceCount = len(aces)  # type: ignore[attr-defined]
            return 1

        def _get_ace(dacl_p: int, idx: int, out_ace: object) -> int:
            if not get_ace_ok:
                return 0
            aces = dacl_aces_by_ptr.get(dacl_p)
            if aces is None or idx < 0 or idx >= len(aces):
                return 0
            ace_type, sid_str = aces[idx]
            ace_p = next_ptr[0]
            next_ptr[0] += 0x40
            ace_hdr_by_ptr[ace_p] = struct.pack("<BBH", ace_type, 0, 20)
            sid_by_ptr[ace_p + oauth._WIN32_ACCESS_ALLOWED_ACE_SID_OFFSET] = sid_str
            out_ace._obj.value = ace_p  # type: ignore[attr-defined]
            return 1

        def _equal_sid(p1: int, p2: int) -> int:
            s1 = sid_by_ptr.get(p1, "")
            s2 = sid_by_ptr.get(p2, "")
            return 1 if (s1 and s2 and s1.upper() == s2.upper()) else 0

        def _close_handle(h: int) -> int:
            state["closed_handles"].append(h)  # type: ignore[attr-defined]
            return 1

        def _local_free(p: int) -> int:
            state["freed_ptrs"].append(p)  # type: ignore[attr-defined]
            return 0

        api = types.SimpleNamespace(
            get_current_process=lambda: 0x1,
            open_process_token=_open_process_token,
            get_token_information=_get_token_information,
            convert_sid_to_string_sid=_convert_sid_to_string_sid,
            convert_string_sd_to_sd=_convert_string_sd_to_sd,
            get_sd_dacl=_get_sd_dacl,
            get_named_security_info=_get_named_security_info,
            set_named_security_info=_set_named_security_info,
            get_acl_information=_get_acl_information,
            get_ace=_get_ace,
            equal_sid=_equal_sid,
            create_well_known_sid=_create_well_known_sid,
            close_handle=_close_handle,
            local_free=_local_free,
            get_last_error=_get_last_error,
            set_last_error=_set_last_error,
            c_int=ctypes.c_int,
            c_uint32=ctypes.c_uint32,
            c_void_p=ctypes.c_void_p,
            acl_size_info_cls=_FakeAclSizeInfo,
            create_string_buffer=ctypes.create_string_buffer,
            sizeof=ctypes.sizeof,
            byref=ctypes.byref,
            addressof=ctypes.addressof,
            string_at=lambda ptr, n: ace_hdr_by_ptr[ptr][:n],
            wstring_at=lambda ptr: str_by_ptr[ptr],
        )
        return api, state

    def test_windows_ensure_auth_dir_and_read_write_hardens_acl_and_checks_owner(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-oauth-win-") as td:
            auth_dir = Path(td) / "nested" / "auth"
            real_open = os.open
            captured_flags: list[int] = []
            fake_api, sec_state = self._make_fake_win32_sec_api(
                user_sid="S-1-5-21-1000",
                token_owner_sid="S-1-5-21-1001",
                default_owner_sid="S-1-5-21-1000",
            )

            def _spy_open(path_str: str, flags: int, *args: object, **kwargs: object) -> int:
                captured_flags.append(flags)
                clean_flags = flags if sys.platform == "win32" else (flags & ~0x8000)
                return real_open(path_str, clean_flags, *args, **kwargs)  # type: ignore[arg-type]

            with (
                mock.patch.object(oauth.os, "name", "nt"),
                mock.patch.object(os, "geteuid", None, create=True),
                mock.patch.object(os, "fchmod", None, create=True),
                mock.patch.object(os, "O_BINARY", 0x8000, create=True),
                mock.patch.object(oauth.os, "open", side_effect=_spy_open),
                mock.patch.object(oauth, "_load_win32_sec_api", return_value=fake_api),
            ):
                # _is_mode_private never blindly returns True without a path on Windows.
                self.assertFalse(oauth._is_mode_private(0o600))
                self.assertFalse(oauth._is_mode_private(0o600, auth_dir / "nonexistent.json"))

                # _ensure_auth_dir creates dir and applies protected OICI DACL without os.open(dir).
                created = oauth._ensure_auth_dir(auth_dir)
                self.assertEqual(created, auth_dir)
                self.assertTrue(auth_dir.is_dir())
                self.assertEqual(captured_flags, [])
                self.assertIn(
                    "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;S-1-5-21-1000)",
                    sec_state["sddls"],  # type: ignore[arg-type]
                )

                # Missing JSON file returns (None, True).
                missing, priv = oauth._read_private_json_with_privacy(auth_dir / "missing.json")
                self.assertIsNone(missing)
                self.assertTrue(priv)

                # Write and read back via _write_private_json / _read_private_json_with_privacy.
                payload = {"version": 1, "active_profile": "default", "profiles": {}}
                oauth._write_private_json(auth_dir, oauth.STORE_FILENAME, payload)
                self.assertIn(
                    "D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;S-1-5-21-1000)",
                    sec_state["sddls"],  # type: ignore[arg-type]
                )
                expected_flags = (
                    oauth._WIN32_DACL_SECURITY_INFORMATION
                    | oauth._WIN32_PROTECTED_DACL_SECURITY_INFORMATION
                )
                self.assertTrue(
                    any(
                        p == str(auth_dir / oauth.STORE_FILENAME) and si == expected_flags
                        for p, _ot, si, _dp in sec_state["set_calls"]  # type: ignore[attr-defined]
                    )
                )

                loaded, is_priv = oauth._read_private_json_with_privacy(
                    auth_dir / oauth.STORE_FILENAME, require_private=True
                )
                self.assertEqual(loaded, payload)
                self.assertTrue(is_priv)
                self.assertTrue(any(f & 0x8000 for f in captured_flags))
                self.assertTrue(len(sec_state["closed_handles"]) > 0)  # type: ignore[arg-type]
                self.assertTrue(len(sec_state["freed_ptrs"]) > 0)  # type: ignore[arg-type]

    def test_windows_rejects_foreign_owner_reparse_and_acl_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-oauth-reparse-") as td:
            base = Path(td)
            auth_dir = base / "auth"
            auth_dir.mkdir()
            store = auth_dir / oauth.STORE_FILENAME
            store.write_text('{"version": 1}\n', encoding="utf-8")

            junction_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
            symlink_tag = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)

            fake_junction_dir = types.SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o777,
                st_uid=0,
                st_reparse_tag=junction_tag,
            )
            fake_symlink_file = types.SimpleNamespace(
                st_mode=stat.S_IFREG | 0o666,
                st_uid=0,
                st_reparse_tag=symlink_tag,
            )
            fake_dir_as_file = types.SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o777,
                st_uid=0,
                st_reparse_tag=0,
            )

            foreign_api, _ = self._make_fake_win32_sec_api(
                user_sid="S-1-5-21-1000",
                token_owner_sid=None,
                default_owner_sid="S-1-5-21-9999",
            )

            with (
                mock.patch.object(oauth.os, "name", "nt"),
                mock.patch.object(os, "geteuid", None, create=True),
                mock.patch.object(oauth, "_load_win32_sec_api", return_value=foreign_api),
            ):
                # Foreign owner rejected for auth_dir, file read, _is_mode_private, and ACL harden.
                self.assertFalse(oauth._is_mode_private(0o600, store))
                with self.assertRaisesRegex(oauth.OAuthStorageError, "another user"):
                    oauth._ensure_auth_dir(auth_dir)
                with self.assertRaisesRegex(oauth.OAuthStorageError, "another user"):
                    oauth._read_private_json_with_privacy(store, require_private=True)
                with self.assertRaisesRegex(oauth.OAuthStorageError, "another user"):
                    oauth._win32_harden_private_dacl(store, is_dir=False)

                # Reparse points and non-regular files rejected.
                with mock.patch.object(oauth.os, "lstat", return_value=fake_junction_dir):
                    self.assertFalse(oauth._is_mode_private(0o700, auth_dir))
                    with self.assertRaisesRegex(oauth.OAuthStorageError, "symlink"):
                        oauth._ensure_auth_dir(auth_dir)
                    with self.assertRaisesRegex(oauth.OAuthStorageError, "symlink"):
                        oauth._win32_harden_private_dacl(auth_dir, is_dir=True)

                with mock.patch.object(oauth.os, "lstat", return_value=fake_symlink_file):
                    with self.assertRaisesRegex(oauth.OAuthStorageError, "symlink"):
                        oauth._read_private_json_with_privacy(store)

                with mock.patch.object(oauth.os, "lstat", return_value=fake_dir_as_file):
                    with self.assertRaisesRegex(oauth.OAuthStorageError, "non-regular"):
                        oauth._read_private_json_with_privacy(store)

                with mock.patch.object(
                    oauth.os, "lstat", side_effect=PermissionError(errno.EACCES, "denied")
                ):
                    with self.assertRaisesRegex(oauth.OAuthStorageError, "Failed to open"):
                        oauth._read_private_json_with_privacy(store)
                    with self.assertRaisesRegex(oauth.OAuthStorageError, "Cannot inspect"):
                        oauth._win32_harden_private_dacl(store, is_dir=False)

            # Win32 API failure paths fail closed with OAuthStorageError / False.
            for kwargs in (
                {"open_token_ok": False},
                {"get_info_rc": 5},
                {"convert_sd_ok": False},
                {"get_dacl_ok": False},
                {"set_info_rc": 5},
            ):
                err_api, _ = self._make_fake_win32_sec_api(**kwargs)  # type: ignore[arg-type]
                with (
                    mock.patch.object(oauth.os, "name", "nt"),
                    mock.patch.object(oauth, "_load_win32_sec_api", return_value=err_api),
                ):
                    with self.assertRaises(oauth.OAuthStorageError):
                        oauth._win32_harden_private_dacl(store, is_dir=False)
                    if kwargs.get("open_token_ok") is False or kwargs.get("get_info_rc") == 5:
                        self.assertFalse(oauth._win32_is_owned_by_current_user(store))

    def test_windows_read_status_and_require_private_verify_binary_dacl_read_only(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-oauth-dacl-") as td:
            auth_dir = Path(td) / "auth"
            auth_dir.mkdir()
            store_path = auth_dir / oauth.STORE_FILENAME
            store_payload = oauth._empty_store()
            entry = oauth._empty_profile_entry()
            entry.update(
                {
                    "status": "connected",
                    "access_token": "tok_existing_win",
                    "refresh_token": "ref_existing_win",
                    "client_id": "app_win_1234",
                    "scope": oauth.REQUIRED_SCOPE,
                    "expires_at": 4_000_000_000,
                    "account_sub": "sub_win",
                }
            )
            store_payload["profiles"]["default"] = entry
            store_path.write_text(json.dumps(store_payload), encoding="utf-8")

            real_open = os.open

            def _open_no_bin(p: str, flags: int, *a: object, **kw: object) -> int:
                clean = flags if sys.platform == "win32" else (flags & ~0x8000)
                return real_open(p, clean, *a, **kw)  # type: ignore[arg-type]

            # 1. Wide DACLs (Users, Everyone, NULL DACL, unknown ACE type) -> read_status stays pure read-only
            # with permissions_ok=False, and require_private=True refuses with OAuthStorageError.
            bad_cases: list[tuple[str, list[tuple[int, str]] | None]] = [
                (
                    "users_group",
                    [
                        (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-18"),
                        (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-32-544"),
                        (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-21-1000"),
                        (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-32-545"),  # BUILTIN\Users
                    ],
                ),
                (
                    "everyone",
                    [
                        (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-21-1000"),
                        (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-1-0"),  # Everyone
                    ],
                ),
                ("null_dacl", None),
                (
                    "unknown_ace_type",
                    [
                        (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-21-1000"),
                        (5, "S-1-5-21-1000"),  # ACCESS_ALLOWED_OBJECT_ACE_TYPE -> fail-closed
                    ],
                ),
            ]
            real_path_cls = type(auth_dir)
            for label, bad_aces in bad_cases:
                bad_api, bad_state = self._make_fake_win32_sec_api(
                    user_sid="S-1-5-21-1000",
                    default_owner_sid="S-1-5-21-1000",
                    path_dacl_aces={str(store_path): bad_aces},
                )
                with (
                    mock.patch.object(oauth, "Path", real_path_cls),
                    mock.patch.object(oauth.os, "name", "nt"),
                    mock.patch.object(os, "geteuid", None, create=True),
                    mock.patch.object(os, "O_BINARY", 0x8000, create=True),
                    mock.patch.object(oauth.os, "open", side_effect=_open_no_bin),
                    mock.patch.object(oauth, "_load_win32_sec_api", return_value=bad_api),
                ):
                    st = oauth.read_status(auth_dir)
                    self.assertTrue(st["exists"], msg=f"store must exist for {label}")
                    self.assertFalse(st["permissions_ok"], msg=f"expected permissions_ok=False for {label}")
                    self.assertEqual(bad_state["set_calls"], [], msg=f"read_status must be read-only ({label})")
                    self.assertIn(
                        oauth._WIN32_OWNER_SECURITY_INFORMATION | oauth._WIN32_DACL_SECURITY_INFORMATION,
                        bad_state["get_info_sec_masks"],  # type: ignore[arg-type]
                    )
                    with self.assertRaises(oauth.OAuthStorageError) as ctx_file_err:
                        oauth._read_private_json_with_privacy(store_path, require_private=True)
                    self.assertIn("NTFS permissions", str(ctx_file_err.exception))
                    self.assertNotIn("chmod", str(ctx_file_err.exception))
                    with self.assertRaisesRegex(oauth.OAuthStorageError, "NTFS permissions", msg=label):
                        oauth.get_access_token(auth_dir, now_fn=lambda: 1_700_000_000.0)

            # Open auth_dir ACL error on Windows also gives NTFS ACL guidance (never chmod 700).
            bad_dir_api, _bad_dir_state = self._make_fake_win32_sec_api(
                user_sid="S-1-5-21-1000",
                default_owner_sid="S-1-5-21-1000",
                path_dacl_aces={str(auth_dir): None},
            )
            with (
                mock.patch.object(oauth, "Path", real_path_cls),
                mock.patch.object(oauth.os, "name", "nt"),
                mock.patch.object(os, "geteuid", None, create=True),
                mock.patch.object(oauth, "_load_win32_sec_api", return_value=bad_dir_api),
            ):
                with self.assertRaises(oauth.OAuthStorageError) as ctx_dir_err:
                    oauth._inspect_auth_dir(auth_dir, require_private=True)
                self.assertIn("NTFS permissions", str(ctx_dir_err.exception))
                self.assertNotIn("chmod", str(ctx_dir_err.exception))

            # 2. Private DACL (SYSTEM + Administrators + current user + optional DENY ACE) -> permissions_ok=True.
            priv_aces = [
                (oauth._WIN32_ACCESS_DENIED_ACE_TYPE, "S-1-1-0"),
                (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-18"),
                (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-32-544"),
                (oauth._WIN32_ACCESS_ALLOWED_ACE_TYPE, "S-1-5-21-1000"),
            ]
            priv_api, priv_state = self._make_fake_win32_sec_api(
                user_sid="S-1-5-21-1000",
                default_owner_sid="S-1-5-21-1000",
                default_dacl_aces=priv_aces,
            )
            with (
                mock.patch.object(oauth, "Path", real_path_cls),
                mock.patch.object(oauth.os, "name", "nt"),
                mock.patch.object(os, "geteuid", None, create=True),
                mock.patch.object(os, "O_BINARY", 0x8000, create=True),
                mock.patch.object(oauth.os, "open", side_effect=_open_no_bin),
                mock.patch.object(oauth, "_load_win32_sec_api", return_value=priv_api),
            ):
                st_ok = oauth.read_status(auth_dir)
                self.assertTrue(st_ok["exists"])
                self.assertTrue(st_ok["permissions_ok"])
                self.assertEqual(priv_state["set_calls"], [])
                loaded, is_priv = oauth._read_private_json_with_privacy(store_path, require_private=True)
                self.assertTrue(is_priv)
                self.assertIsNotNone(loaded)
                tok = oauth.get_access_token(auth_dir, now_fn=lambda: 1_700_000_000.0)
                self.assertEqual(tok.access_token, "tok_existing_win")

            # 3. Win32 binary ACL API failure branches fail closed to False.
            for err_kw in (
                {"create_wk_sid_ok": False},
                {"get_acl_info_ok": False},
                {"get_ace_ok": False},
            ):
                fail_api, _ = self._make_fake_win32_sec_api(**err_kw)  # type: ignore[arg-type]
                with (
                    mock.patch.object(oauth.os, "name", "nt"),
                    mock.patch.object(oauth, "_load_win32_sec_api", return_value=fail_api),
                ):
                    self.assertFalse(oauth._is_mode_private(0o600, store_path))

    def test_windows_post_replace_acl_failure_preserves_rotated_refresh_token(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-oauth-postacl-") as td:
            auth_dir = Path(td) / "auth"
            auth_dir.mkdir()
            store_path = auth_dir / oauth.STORE_FILENAME
            initial_store = oauth._empty_store()
            entry = oauth._empty_profile_entry()
            entry.update(
                {
                    "status": "connected",
                    "access_token": "tok_old",
                    "refresh_token": "ref_old",
                    "client_id": "app_win_rot",
                    "scope": oauth.REQUIRED_SCOPE,
                    "expires_at": 1_700_000_000,
                    "account_sub": "sub_rot",
                }
            )
            initial_store["profiles"]["default"] = entry
            store_path.write_text(json.dumps(initial_store), encoding="utf-8")

            # Allow auth_dir hardening (is_dir=True), fail file hardening (is_dir=False) AFTER os.replace.
            fake_api, _ = self._make_fake_win32_sec_api(user_sid="S-1-5-21-1000")
            orig_set = fake_api.set_named_security_info

            def _fail_file_acl(
                path_str: str, obj_type: int, sec_info: int, o: object, g: object, dacl_ptr: int, s: object
            ) -> int:
                if path_str == str(store_path):
                    return 5  # ERROR_ACCESS_DENIED after atomic_write_text committed
                return orig_set(path_str, obj_type, sec_info, o, g, dacl_ptr, s)

            fake_api.set_named_security_info = _fail_file_acl

            writes: list[dict[str, object]] = []
            real_write_store = oauth._write_store

            def _spy_write_store(
                ad: Path, st_obj: dict[str, object], *, strict_profiles: tuple[str, ...] = ()
            ) -> None:
                writes.append(json.loads(json.dumps(st_obj)))
                real_write_store(ad, st_obj, strict_profiles=strict_profiles)

            def _fake_http(
                method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
            ) -> tuple[int, bytes]:
                del method, url, headers, body, timeout
                resp = {
                    "access_token": "tok_rotated_new",
                    "refresh_token": "ref_rotated_new",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": oauth.REQUIRED_SCOPE,
                }
                return 200, json.dumps(resp).encode("utf-8")

            real_open = os.open

            def _open_no_bin(p: str, flags: int, *a: object, **kw: object) -> int:
                clean = flags if sys.platform == "win32" else (flags & ~0x8000)
                return real_open(p, clean, *a, **kw)  # type: ignore[arg-type]

            with (
                mock.patch.object(oauth, "Path", type(auth_dir)),
                mock.patch.object(oauth.os, "name", "nt"),
                mock.patch.object(os, "geteuid", None, create=True),
                mock.patch.object(os, "O_BINARY", 0x8000, create=True),
                mock.patch.object(oauth.os, "open", side_effect=_open_no_bin),
                mock.patch.object(oauth, "_load_win32_sec_api", return_value=fake_api),
                mock.patch.object(oauth, "_write_store", side_effect=_spy_write_store),
            ):
                # Must raise _PostReplaceSyncError (subclass of OAuthStorageError), NOT OAuthAuthRequiredError,
                # and must NOT perform a second write clearing the rotated refresh token.
                with self.assertRaises(oauth._PostReplaceSyncError):
                    oauth._perform_refresh_locked(
                        auth_dir,
                        json.loads(store_path.read_text(encoding="utf-8")),
                        "default",
                        dict(entry),
                        endpoints=oauth.OAuthEndpoints(),
                        timeout_sec=5.0,
                        cancel_check=None,
                        clock=lambda: 1_700_000_100.0,
                        http_request_fn=_fake_http,
                    )

            self.assertEqual(len(writes), 1, "must NOT overwrite rotated token via _invalidate_for_reauth")
            persisted = json.loads(store_path.read_text(encoding="utf-8"))
            prof = persisted["profiles"]["default"]
            self.assertEqual(prof["status"], "connected")
            self.assertEqual(prof["access_token"], "tok_rotated_new")
            self.assertEqual(prof["refresh_token"], "ref_rotated_new")


if __name__ == "__main__":
    unittest.main()
