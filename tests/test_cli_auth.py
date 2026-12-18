"""Offline unit tests for CLI auth subcommands (cli_auth.py & cli.py auth parser)."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from agent_voice_input import cli, cli_auth, openai_oauth
from agent_voice_input.config import ConfigError
from agent_voice_input.openai_oauth import (
    DEFAULT_PROMPT_MESSAGE,
    REQUIRED_SCOPE,
    STORE_FILENAME,
    STORE_VERSION,
    LoginResult,
    LogoutResult,
    OAuthAuthRequiredError,
    OAuthCancelledError,
    OAuthLoginError,
    OAuthStorageError,
)


def _write_private_store(auth_dir: Path, payload: dict) -> Path:
    openai_oauth._write_private_json(auth_dir, STORE_FILENAME, payload)
    return auth_dir / STORE_FILENAME


def _sample_store(
    *,
    access_token: str = "eyJhbGciOiJSUzI1NiJ9.secret-access-token-plaintext.sig",
    refresh_token: str = "rt_secret_refresh_token_plaintext_987654321",
    id_token: str = "eyJhbGciOiJSUzI1NiJ9.secret-id-token-plaintext.sig",
    email: str = "alice.secret@example.com",
    client_id: str = "oaiapp_1234567890abcdef",
    scope: str = f"openid profile email offline_access {REQUIRED_SCOPE}",
    status: str = "connected",
    verify_pending: bool = False,
    last_error: str = "",
) -> dict:
    return {
        "version": STORE_VERSION,
        "active_profile": "default",
        "profiles": {
            "default": {
                "client_id": client_id,
                "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                "status": status,
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "token_type": "Bearer",
                "scope": scope,
                "expires_at": 1_800_003_600,
                "earliest_refresh_at": 1_800_001_800,
                "obtained_at": 1_800_000_000,
                "refreshed_at": 1_800_000_500,
                "account_sub": "user-sub-123456",
                "account_email": email,
                "id_token_verify_pending": verify_pending,
                "id_token_received_at": 1_800_000_500.0 if verify_pending else None,
                "last_error": last_error,
            },
            "work": {
                "client_id": "oaiapp_work9876543210",
                "ext_agent_host_id": "66666666-7777-8888-9999-000000000000",
                "status": "reauth_required",
                "access_token": "",
                "refresh_token": "",
                "id_token": "",
                "token_type": "Bearer",
                "scope": "",
                "expires_at": 0,
                "earliest_refresh_at": 0,
                "obtained_at": 1_799_000_000,
                "refreshed_at": 0,
                "account_sub": "user-work-999",
                "account_email": "bob@work.example.org",
                "id_token_verify_pending": False,
                "id_token_received_at": None,
                "last_error": "refresh_token_reused",
            },
        },
    }


def _run_captured(fn, *args, **kwargs) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        rc = fn(*args, **kwargs)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class TestProviderAndAuthDirHelpers(unittest.TestCase):
    def test_normalize_auth_provider(self) -> None:
        self.assertEqual(cli_auth.normalize_auth_provider(None), "chatgpt")
        self.assertEqual(cli_auth.normalize_auth_provider(""), "chatgpt")
        self.assertEqual(cli_auth.normalize_auth_provider("  "), "chatgpt")
        self.assertEqual(cli_auth.normalize_auth_provider("chatgpt"), "chatgpt")
        self.assertEqual(cli_auth.normalize_auth_provider("ChatGPT"), "chatgpt")
        self.assertEqual(cli_auth.normalize_auth_provider("codex"), "chatgpt")
        self.assertEqual(cli_auth.normalize_auth_provider(" CODEX "), "chatgpt")
        with self.assertRaises(ValueError) as ctx:
            cli_auth.normalize_auth_provider("gemini")
        self.assertIn("chatgpt", str(ctx.exception))
        self.assertIn("codex", str(ctx.exception))

    def test_resolve_auth_dir_uses_app_home_and_ignores_external_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home_dir = base / "home"
            custom_home = base / "custom_home"
            ext_cfg = base / "external" / "config.toml"

            self.assertEqual(
                cli_auth.resolve_auth_dir({"HOME": str(home_dir)}),
                home_dir / ".agent-voice-input" / "auth",
            )
            self.assertEqual(
                cli_auth.resolve_auth_dir(
                    {"HOME": str(home_dir), "AGENT_VOICE_INPUT_HOME": str(custom_home)},
                    config_path=ext_cfg,
                ),
                custom_home / "auth",
            )
            # External --config does not redirect auth storage into ext_cfg.parent.
            self.assertEqual(
                cli_auth.resolve_auth_dir({"HOME": str(home_dir)}, config_path=ext_cfg),
                home_dir / ".agent-voice-input" / "auth",
            )
            with self.assertRaises(ConfigError):
                cli_auth.resolve_auth_dir({})
            with self.assertRaises(ConfigError):
                cli_auth.resolve_auth_dir({"AGENT_VOICE_INPUT_HOME": "relative/path"})

    def test_format_utc_ts_and_stdin_tty_edge_cases(self) -> None:
        self.assertEqual(cli_auth._format_utc_ts(None), "")
        self.assertEqual(cli_auth._format_utc_ts(0), "")
        self.assertEqual(cli_auth._format_utc_ts(True), "")
        self.assertEqual(cli_auth._format_utc_ts(1_800_000_000), "2027-01-15T08:00:00Z")
        self.assertEqual(cli_auth._format_utc_ts(10**20), "")

        class _BrokenStream:
            def isatty(self) -> bool:
                raise OSError("closed")

        class _TtyStream:
            def isatty(self) -> bool:
                return True

        self.assertFalse(cli_auth._stdin_is_tty(_BrokenStream()))
        self.assertTrue(cli_auth._stdin_is_tty(_TtyStream()))
        with mock.patch.object(cli_auth.sys, "stdin", None):
            self.assertFalse(cli_auth._stdin_is_tty(None))


class TestWslBrowserOpen(unittest.TestCase):
    def test_open_browser_wsl_uses_env_var_and_merges_wslenv(self) -> None:
        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0)

        tricky_url = "https://auth.openai.com/api/accounts/authorize?a=1&b=2;$(calc)"
        ok = cli_auth.open_browser_wsl(
            tricky_url,
            env={"PATH": "/usr/bin", "WSLENV": "FOO/p"},
            run_fn=_fake_run,
            resolve_ps_fn=lambda _env: "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        )
        self.assertTrue(ok)
        cmd = captured["cmd"]
        kwargs = captured["kwargs"]
        self.assertEqual(
            cmd,
            [
                "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$u = $env:AVI_AUTH_URL; Remove-Item Env:AVI_AUTH_URL -ErrorAction SilentlyContinue; Start-Process -FilePath $u",
            ],
        )
        # URL never appears in command argv (zero shell injection surface).
        self.assertNotIn(tricky_url, " ".join(cmd))
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["AVI_AUTH_URL"], tricky_url)
        self.assertEqual(kwargs["env"]["WSLENV"], "FOO/p:AVI_AUTH_URL/w")

    def test_merge_wslenv_handles_empty_and_existing(self) -> None:
        self.assertEqual(cli_auth._merge_wslenv("", "AVI_AUTH_URL"), "AVI_AUTH_URL/w")
        self.assertEqual(
            cli_auth._merge_wslenv("AVI_AUTH_URL:OTHER", "AVI_AUTH_URL"),
            "OTHER:AVI_AUTH_URL/w",
        )
        self.assertEqual(
            cli_auth._merge_wslenv("avi_auth_url/u:OTHER:AVI_AUTH_URL/p", "AVI_AUTH_URL"),
            "OTHER:AVI_AUTH_URL/w",
        )
        self.assertEqual(
            cli_auth._merge_wslenv("FOO/l:AVI_AUTH_URL/w:BAR", "AVI_AUTH_URL"),
            "FOO/l:BAR:AVI_AUTH_URL/w",
        )

    def test_open_browser_wsl_missing_powershell_returns_false(self) -> None:
        called = False

        def _fake_run(*_args, **_kwargs):
            nonlocal called
            called = True
            return subprocess.CompletedProcess([], 0)

        ok = cli_auth.open_browser_wsl(
            "https://auth.openai.com/authorize",
            env={},
            run_fn=_fake_run,
            resolve_ps_fn=lambda _env: None,
        )
        self.assertFalse(ok)
        self.assertFalse(called)

    def test_open_browser_wsl_nonzero_and_exception_return_false(self) -> None:
        ok_nz = cli_auth.open_browser_wsl(
            "https://auth.openai.com/authorize",
            env={},
            run_fn=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1),
            resolve_ps_fn=lambda _env: "/mnt/c/powershell.exe",
        )
        self.assertFalse(ok_nz)

        def _raise_timeout(*_args, **_kwargs):
            raise subprocess.TimeoutExpired("powershell.exe", 10.0)

        ok_exc = cli_auth.open_browser_wsl(
            "https://auth.openai.com/authorize",
            env={},
            run_fn=_raise_timeout,
            resolve_ps_fn=lambda _env: "/mnt/c/powershell.exe",
        )
        self.assertFalse(ok_exc)

    def test_open_browser_wsl_rejects_unsafe_urls(self) -> None:
        for bad_url in (
            "",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://auth.openai.com/\nStart-Process calc",
            "https://auth.openai.com/\x00foo",
            "http://[::1",
        ):
            self.assertFalse(
                cli_auth.open_browser_wsl(
                    bad_url,
                    env={},
                    resolve_ps_fn=lambda _env: "/mnt/c/powershell.exe",
                ),
                msg=f"Expected unsafe URL to be rejected: {bad_url!r}",
            )


class TestCliAuthLogin(unittest.TestCase):
    def test_login_parses_options_and_forwards_to_oauth_login(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            calls: list[dict] = []

            def _fake_login(auth_dir, **kwargs):
                calls.append({"auth_dir": Path(auth_dir), **kwargs})
                kwargs["notify_fn"](kwargs["prompt_message"])
                kwargs["notify_fn"](
                    "Open this URL in your browser to sign in: https://auth.openai.com/authorize?state=abc"
                )
                return LoginResult(
                    profile=kwargs["profile"],
                    account_sub="sub-123",
                    account_email_masked="a***@example.com",
                    client_id_prefix="oaiapp_1...",
                    expires_at=1_800_003_600,
                    scopes=(REQUIRED_SCOPE,),
                    reused_client=False,
                )

            with (
                mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True),
                mock.patch.object(cli_auth, "oauth_login", side_effect=_fake_login),
                mock.patch.object(cli_auth, "is_wsl", return_value=False),
            ):
                rc, out, err = _run_captured(
                    cli.main,
                    [
                        "auth",
                        "login",
                        "codex",
                        "--profile",
                        "work",
                        "--new-account",
                        "--no-browser",
                        "--port",
                        "1455",
                        "--timeout",
                        "120",
                    ],
                )

            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            c = calls[0]
            self.assertEqual(c["auth_dir"], home / ".agent-voice-input" / "auth")
            self.assertEqual(c["profile"], "work")
            self.assertTrue(c["new_account"])
            self.assertTrue(c["no_browser"])
            self.assertEqual(c["port"], 1455)
            self.assertEqual(c["timeout_sec"], 120.0)
            self.assertEqual(c["prompt_message"], DEFAULT_PROMPT_MESSAGE)
            self.assertIsNone(c["open_browser_fn"])

            self.assertIn(DEFAULT_PROMPT_MESSAGE, err)
            self.assertIn("https://auth.openai.com/authorize?state=abc", err)
            if cli_auth.supports_stdin_callback_paste():
                self.assertIn("paste the full callback URL", err)
            else:
                self.assertNotIn("paste the full callback URL", err)
                self.assertIn("browser on this machine", err)
            self.assertIn("signed in (chatgpt, profile=work)", out)
            self.assertIn("a***@example.com", out)
            self.assertIn("oaiapp_1... (registered)", out)
            self.assertIn("no restart needed", out)

    def test_login_reused_client_and_wsl_opener_and_ssh_no_browser(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "app"
            notices: list[str] = []
            seen_openers: list[object] = []
            seen_no_browser: list[bool] = []

            def _fake_login(_auth_dir, **kwargs):
                seen_openers.append(kwargs["open_browser_fn"])
                seen_no_browser.append(kwargs["no_browser"])
                kwargs["notify_fn"]("Open this URL if your browser did not open: https://auth.openai.com/a")
                if kwargs["open_browser_fn"] is not None:
                    kwargs["open_browser_fn"]("https://auth.openai.com/a")
                return LoginResult(
                    profile="default",
                    account_sub="sub-1",
                    account_email_masked="",
                    client_id_prefix="oaiapp_9...",
                    expires_at=0,
                    scopes=(REQUIRED_SCOPE,),
                    reused_client=True,
                )

            with (
                mock.patch.object(cli_auth, "oauth_login", side_effect=_fake_login),
                mock.patch.object(cli_auth, "open_browser_wsl", return_value=True) as wsl_open_mock,
                mock.patch.object(cli_auth, "supports_stdin_callback_paste", return_value=True),
            ):
                rc, out, _err = _run_captured(
                    cli_auth._cmd_auth_login,
                    env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
                    is_wsl_fn=lambda _env: True,
                    notify_fn=notices.append,
                )
            self.assertEqual(rc, 0)
            self.assertTrue(callable(seen_openers[0]))
            self.assertFalse(seen_no_browser[0])
            wsl_open_mock.assert_called_once()
            self.assertIn("oaiapp_9... (reused)", out)
            self.assertTrue(any("paste the full callback URL" in m for m in notices))

            # SSH session automatically disables browser launch even without --no-browser.
            seen_openers.clear()
            seen_no_browser.clear()
            with mock.patch.object(cli_auth, "oauth_login", side_effect=_fake_login):
                rc2, _out2, _err2 = _run_captured(
                    cli_auth._cmd_auth_login,
                    env={
                        "AGENT_VOICE_INPUT_HOME": str(app_home),
                        "SSH_CONNECTION": "10.0.0.1 55555 10.0.0.2 22",
                    },
                    is_wsl_fn=lambda _env: True,
                )
            self.assertEqual(rc2, 0)
            self.assertTrue(seen_no_browser[0])
            self.assertIsNone(seen_openers[0])

    def test_login_validation_and_error_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {"AGENT_VOICE_INPUT_HOME": str(Path(td) / "app")}

            # Unknown provider -> 2
            rc, _out, err = _run_captured(cli_auth._cmd_auth_login, provider="openai", env=env)
            self.assertEqual(rc, 2)
            self.assertIn("Supported providers: chatgpt (alias: codex)", err)

            # Invalid ports -> 2
            for bad_port in (-1, 80, 1023, 65536, True):
                rc, _out, err = _run_captured(cli_auth._cmd_auth_login, port=bad_port, env=env)
                self.assertEqual(rc, 2, msg=f"bad_port={bad_port!r}")
                self.assertIn("Invalid --port", err)

            # Invalid timeouts -> 2
            for bad_to in (0, -5, 3601, float("nan"), float("inf"), True):
                rc, _out, err = _run_captured(cli_auth._cmd_auth_login, timeout=bad_to, env=env)
                self.assertEqual(rc, 2, msg=f"bad_to={bad_to!r}")
                self.assertIn("Invalid --timeout", err)

            # ConfigError -> 2
            rc, _out, err = _run_captured(
                cli_auth._cmd_auth_login,
                env={"AGENT_VOICE_INPUT_HOME": "relative/home"},
            )
            self.assertEqual(rc, 2)
            self.assertIn("config error:", err)

            # KeyboardInterrupt & OAuthCancelledError -> 130
            for exc in (KeyboardInterrupt(), OAuthCancelledError("cancelled")):
                with mock.patch.object(cli_auth, "oauth_login", side_effect=exc):
                    rc, _out, err = _run_captured(cli_auth._cmd_auth_login, env=env)
                self.assertEqual(rc, 130)
                self.assertIn("Sign-in cancelled.", err)

            # OAuth errors -> 1 (clean error, no traceback)
            for exc in (
                OAuthLoginError("Token exchange failed (invalid_grant)."),
                OAuthAuthRequiredError("Account did not grant required scope."),
                OAuthStorageError("Auth directory permissions are too open."),
            ):
                with mock.patch.object(cli_auth, "oauth_login", side_effect=exc):
                    rc, _out, err = _run_captured(cli_auth._cmd_auth_login, env=env)
                self.assertEqual(rc, 1)
                self.assertIn("auth error:", err)
                self.assertNotIn("Traceback", err)


class TestCliAuthStatus(unittest.TestCase):
    def test_status_unconfigured_is_pure_offline_and_creates_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "app"
            auth_dir = app_home / "auth"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}

            rc, out, err = _run_captured(cli_auth._cmd_auth_status, as_json=True, env=env)
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertFalse(auth_dir.exists())
            data = json.loads(out)
            self.assertEqual(data["provider"], "chatgpt")
            self.assertEqual(data["status"], "not_configured")
            self.assertFalse(data["connected"])
            self.assertFalse(data["has_direct_scope"])
            self.assertTrue(data["permissions_ok"])
            self.assertEqual(data["active_profile"], "default")
            self.assertEqual(data["profiles"], [])

            rc_txt, out_txt, _err_txt = _run_captured(
                cli_auth._cmd_auth_status, provider="codex", as_json=False, env=env
            )
            self.assertEqual(rc_txt, 0)
            self.assertIn("not_configured", out_txt)
            self.assertIn("agent-voice-input auth login", out_txt)
            self.assertFalse(auth_dir.exists())

    def test_status_connected_strictly_redacts_tokens_and_full_email(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "app"
            auth_dir = app_home / "auth"
            store = _sample_store(verify_pending=True, last_error="jwks_transient_warning")
            _write_private_store(auth_dir, store)

            secrets_never_exposed = (
                store["profiles"]["default"]["access_token"],
                store["profiles"]["default"]["refresh_token"],
                store["profiles"]["default"]["id_token"],
                store["profiles"]["default"]["account_email"],
                store["profiles"]["default"]["client_id"],
            )

            # JSON via cli.main with custom --config (auth_dir still anchored to app_home).
            ext_cfg = Path(td) / "other" / "custom.toml"
            with mock.patch.dict(
                os.environ, {"AGENT_VOICE_INPUT_HOME": str(app_home)}, clear=True
            ):
                rc_j, out_j, err_j = _run_captured(
                    cli.main,
                    ["auth", "status", "codex", "--config", str(ext_cfg), "--json"],
                )
                rc_t, out_t, err_t = _run_captured(
                    cli.main,
                    ["--config", str(ext_cfg), "auth", "status", "--profile", "work"],
                )
                rc_t_def, out_t_def, _err_t_def = _run_captured(
                    cli.main,
                    ["auth", "--config", str(ext_cfg), "status"],
                )

            self.assertEqual(rc_j, 0)
            self.assertEqual(err_j, "")
            payload = json.loads(out_j)
            self.assertEqual(payload["provider"], "chatgpt")
            self.assertEqual(payload["status"], "connected")
            self.assertTrue(payload["connected"])
            self.assertEqual(payload["active_profile"], "default")
            self.assertEqual(payload["profiles"], ["default", "work"])
            self.assertTrue(payload["has_direct_scope"])
            self.assertTrue(payload["has_required_scope"])
            self.assertTrue(payload["permissions_ok"])
            self.assertEqual(payload["expires_at"], 1_800_003_600)
            self.assertEqual(payload["refreshed_at"], 1_800_000_500)
            self.assertTrue(payload["id_token_verify_pending"])
            self.assertEqual(payload["last_error"], "jwks_transient_warning")
            self.assertEqual(payload["account_email_masked"], "a***@example.com")
            self.assertEqual(payload["client_id_prefix"], "oaiapp_1...")

            for forbidden in secrets_never_exposed:
                self.assertNotIn(forbidden, out_j)
                self.assertNotIn(forbidden, out_t_def)
            self.assertFalse((ext_cfg.parent / "auth").exists())

            self.assertEqual(rc_t_def, 0)
            self.assertIn("connected", out_t_def)
            self.assertIn("default (active)", out_t_def)
            self.assertIn("default, work", out_t_def)
            self.assertIn("chatgpt.tokens.use.direct (granted)", out_t_def)
            self.assertIn("pending", out_t_def)
            self.assertIn("jwks_transient_warning", out_t_def)

            self.assertEqual(rc_t, 0)
            self.assertEqual(err_t, "")
            self.assertIn("work (active: default)", out_t)
            self.assertIn("reauth_required", out_t)
            self.assertIn("chatgpt.tokens.use.direct (missing)", out_t)
            self.assertIn("refresh_token_reused", out_t)

    @unittest.skipIf(os.name == "nt", "POSIX-only chmod/S_IMODE permission warning test")
    def test_status_open_permissions_warns_without_modifying_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "app"
            auth_dir = app_home / "auth"
            store_path = _write_private_store(auth_dir, _sample_store())
            os.chmod(store_path, 0o644)
            before_mode = stat.S_IMODE(os.lstat(store_path).st_mode)

            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
            rc_j, out_j, _ = _run_captured(cli_auth._cmd_auth_status, as_json=True, env=env)
            rc_t, out_t, _ = _run_captured(cli_auth._cmd_auth_status, as_json=False, env=env)

            after_mode = stat.S_IMODE(os.lstat(store_path).st_mode)
            self.assertEqual(before_mode, after_mode)
            self.assertEqual(rc_j, 0)
            self.assertFalse(json.loads(out_j)["permissions_ok"])
            self.assertEqual(rc_t, 0)
            self.assertIn("WARN", out_t)

    def test_status_errors_on_corrupt_store_unknown_provider_and_bad_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "app"
            auth_dir = app_home / "auth"
            openai_oauth._ensure_auth_dir(auth_dir)
            store_path = auth_dir / STORE_FILENAME
            store_path.write_text("{not-json", encoding="utf-8")
            if os.name == "nt":
                openai_oauth._win32_harden_private_dacl(store_path, is_dir=False)
            else:
                os.chmod(store_path, 0o600)

            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
            rc, _out, err = _run_captured(cli_auth._cmd_auth_status, env=env)
            self.assertEqual(rc, 1)
            self.assertIn("auth error:", err)

            rc_p, _out_p, err_p = _run_captured(
                cli_auth._cmd_auth_status, provider="unknown", env=env
            )
            self.assertEqual(rc_p, 2)
            self.assertIn("Unsupported auth provider", err_p)

            rc_c, _out_c, err_c = _run_captured(
                cli_auth._cmd_auth_status, env={"AGENT_VOICE_INPUT_HOME": "rel/path"}
            )
            self.assertEqual(rc_c, 2)
            self.assertIn("config error:", err_c)


class TestCliAuthLogout(unittest.TestCase):
    def test_logout_local_first_and_remote_failure_still_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "app"
            auth_dir = app_home / "auth"
            _write_private_store(auth_dir, _sample_store())

            with (
                mock.patch.dict(
                    os.environ, {"AGENT_VOICE_INPUT_HOME": str(app_home)}, clear=True
                ),
                mock.patch.object(
                    cli_auth,
                    "oauth_logout",
                    return_value=LogoutResult(
                        profile="default",
                        had_tokens=True,
                        forgot_client=False,
                        revoked=False,
                        revoke_error="http_503",
                    ),
                ) as logout_mock,
            ):
                rc, out, err = _run_captured(cli.main, ["auth", "logout", "codex"])

            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            logout_mock.assert_called_once()
            self.assertEqual(logout_mock.call_args.args, (auth_dir,))
            self.assertEqual(logout_mock.call_args.kwargs["profile"], None)
            self.assertEqual(logout_mock.call_args.kwargs["forget_client"], False)
            self.assertTrue(callable(logout_mock.call_args.kwargs["http_request_fn"]))
            self.assertIn("signed out locally (chatgpt, profile=default)", out)
            self.assertIn("not confirmed (http_503)", out)

    def test_logout_json_forget_client_and_revoked_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "app"
            auth_dir = app_home / "auth"

            # Revoked + forget_client JSON
            with (
                mock.patch.dict(
                    os.environ, {"AGENT_VOICE_INPUT_HOME": str(app_home)}, clear=True
                ),
                mock.patch.object(
                    cli_auth,
                    "oauth_logout",
                    return_value=LogoutResult(
                        profile="work",
                        had_tokens=True,
                        forgot_client=True,
                        revoked=True,
                        revoke_error="",
                    ),
                ) as logout_mock,
            ):
                rc, out, _ = _run_captured(
                    cli.main,
                    ["auth", "logout", "--profile", "work", "--forget-client", "--json"],
                )
            self.assertEqual(rc, 0)
            logout_mock.assert_called_once()
            self.assertEqual(logout_mock.call_args.args, (auth_dir,))
            self.assertEqual(logout_mock.call_args.kwargs["profile"], "work")
            self.assertEqual(logout_mock.call_args.kwargs["forget_client"], True)
            self.assertTrue(callable(logout_mock.call_args.kwargs["http_request_fn"]))
            data = json.loads(out)
            self.assertTrue(data["ok"])
            self.assertEqual(data["provider"], "chatgpt")
            self.assertEqual(data["profile"], "work")
            self.assertTrue(data["had_tokens"])
            self.assertTrue(data["forgot_client"])
            self.assertTrue(data["revoked"])
            self.assertEqual(data["revoke_error"], "")

            # Human output for revoked + forget_client
            with mock.patch.object(
                cli_auth,
                "oauth_logout",
                return_value=LogoutResult(
                    profile="work",
                    had_tokens=True,
                    forgot_client=True,
                    revoked=True,
                    revoke_error="",
                ),
            ):
                rc_h, out_h, _ = _run_captured(
                    cli_auth._cmd_auth_logout,
                    profile="work",
                    forget_client=True,
                    env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
                )
            self.assertEqual(rc_h, 0)
            self.assertIn("revoked", out_h)
            self.assertIn("removed local client registration", out_h)

            # Human output for not confirmed without error detail
            with mock.patch.object(
                cli_auth,
                "oauth_logout",
                return_value=LogoutResult(
                    profile="default",
                    had_tokens=True,
                    forgot_client=False,
                    revoked=False,
                    revoke_error="",
                ),
            ):
                rc_nc, out_nc, _ = _run_captured(
                    cli_auth._cmd_auth_logout,
                    env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
                )
            self.assertEqual(rc_nc, 0)
            self.assertIn("not confirmed", out_nc)

            # Idempotent real logout when auth_dir does not exist
            rc_empty, out_empty, _ = _run_captured(
                cli_auth._cmd_auth_logout,
                env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
            )
            self.assertEqual(rc_empty, 0)
            self.assertIn("already signed out", out_empty)

    def test_logout_error_handling_and_unknown_action(self) -> None:
        env = {"AGENT_VOICE_INPUT_HOME": str(Path(tempfile.gettempdir()) / "avi-nonexistent-test-home")}
        rc_p, _out_p, err_p = _run_captured(
            cli_auth._cmd_auth_logout, provider="invalid", env=env
        )
        self.assertEqual(rc_p, 2)
        self.assertIn("Unsupported auth provider", err_p)

        rc_c, _out_c, err_c = _run_captured(
            cli_auth._cmd_auth_logout, env={"AGENT_VOICE_INPUT_HOME": "relative/path"}
        )
        self.assertEqual(rc_c, 2)
        self.assertIn("config error:", err_c)

        with mock.patch.object(
            cli_auth,
            "oauth_logout",
            side_effect=OAuthStorageError("Refusing to follow symlink file: chatgpt.json"),
        ):
            rc_s, _out_s, err_s = _run_captured(cli_auth._cmd_auth_logout, env=env)
        self.assertEqual(rc_s, 1)
        self.assertIn("auth error:", err_s)

        # Unknown auth_action fallback
        ns = cli.argparse.Namespace(auth_action="unknown")
        rc_u, _out_u, err_u = _run_captured(cli_auth._cmd_auth, ns, env=env)
        self.assertEqual(rc_u, 2)
        self.assertIn("unknown auth action", err_u)

    def test_windows_login_hides_misleading_stdin_paste_hint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {"AGENT_VOICE_INPUT_HOME": str(Path(td) / "app")}
            notices: list[str] = []

            def _fake_login(_auth_dir: Path, **kwargs: object) -> LoginResult:
                notify = kwargs["notify_fn"]
                assert callable(notify)
                notify("Open this URL in your browser: https://auth.openai.com/example")
                return LoginResult(
                    profile="default",
                    account_sub="sub_win",
                    account_email_masked="w***@example.com",
                    client_id_prefix="oaiapp_w...",
                    expires_at=2_000_000_000,
                    scopes=(REQUIRED_SCOPE,),
                    reused_client=False,
                )

            with (
                mock.patch.object(cli_auth, "supports_stdin_callback_paste", return_value=False),
                mock.patch.object(cli_auth, "oauth_login", side_effect=_fake_login),
            ):
                rc, _out, _err = _run_captured(
                    cli_auth._cmd_auth_login,
                    env=env,
                    no_browser=True,
                    allow_stdin_paste=True,
                    notify_fn=notices.append,
                    is_wsl_fn=lambda _e: False,
                )
                rc_stderr, _out2, err2 = _run_captured(
                    cli_auth._cmd_auth_login,
                    env=env,
                    no_browser=True,
                    is_wsl_fn=lambda _e: False,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(rc_stderr, 0)
            joined = "\n".join(notices)
            self.assertNotIn("paste the full callback URL", joined)
            self.assertIn("localhost callback URL", joined)
            self.assertNotIn("paste the full callback URL", err2)
            self.assertIn("localhost callback URL", err2)

    def test_auth_login_and_logout_load_dotenv_proxy_and_status_stays_offline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "app"
            app_home.mkdir()
            (app_home / ".env").write_text(
                "HTTPS_PROXY=http://proxy.from.dotenv:8080\nNO_PROXY=localhost\n",
                encoding="utf-8",
            )
            seen_envs: list[dict[str, str]] = []

            def _capture_factory(env_map, **_kw):
                seen_envs.append(dict(env_map))
                return lambda *_a, **_k: (200, b"{}")

            # 1. auth login merges .env proxy without overwriting existing process env
            with (
                mock.patch.object(cli_auth, "make_oauth_http_request_fn", side_effect=_capture_factory),
                mock.patch.object(
                    cli_auth,
                    "oauth_login",
                    return_value=LoginResult(
                        profile="default",
                        account_sub="sub-1",
                        account_email_masked="a***@example.com",
                        client_id_prefix="app_1234...",
                        expires_at=2_000_000_000,
                        scopes=("api.connectors.invoke",),
                        reused_client=True,
                    ),
                ) as login_mock,
            ):
                rc_login, _o, _e = _run_captured(
                    cli_auth._cmd_auth_login,
                    env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
                )
            self.assertEqual(rc_login, 0)
            self.assertTrue(callable(login_mock.call_args.kwargs["http_request_fn"]))
            self.assertEqual(seen_envs[-1]["HTTPS_PROXY"], "http://proxy.from.dotenv:8080")
            self.assertEqual(seen_envs[-1]["NO_PROXY"], "localhost")

            # Existing process HTTPS_PROXY is NOT overwritten by .env
            with (
                mock.patch.object(cli_auth, "make_oauth_http_request_fn", side_effect=_capture_factory),
                mock.patch.object(
                    cli_auth,
                    "oauth_logout",
                    return_value=LogoutResult(
                        profile="default",
                        had_tokens=False,
                        forgot_client=False,
                        revoked=False,
                        revoke_error="",
                    ),
                ) as logout_mock,
            ):
                rc_logout, _o, _e = _run_captured(
                    cli_auth._cmd_auth_logout,
                    env={
                        "AGENT_VOICE_INPUT_HOME": str(app_home),
                        "HTTPS_PROXY": "http://proc.override:9000",
                    },
                )
            self.assertEqual(rc_logout, 0)
            self.assertTrue(callable(logout_mock.call_args.kwargs["http_request_fn"]))
            self.assertEqual(seen_envs[-1]["HTTPS_PROXY"], "http://proc.override:9000")
            self.assertEqual(seen_envs[-1]["NO_PROXY"], "localhost")

            # Corrupt/invalid UTF-8 .env never blocks login/logout
            (app_home / ".env").write_bytes(b"\xff\xfeinvalid")
            with (
                mock.patch.object(cli_auth, "make_oauth_http_request_fn", side_effect=_capture_factory),
                mock.patch.object(
                    cli_auth,
                    "oauth_logout",
                    return_value=LogoutResult(
                        profile="default",
                        had_tokens=False,
                        forgot_client=False,
                        revoked=False,
                        revoke_error="",
                    ),
                ),
            ):
                rc_bad_env, _o, _e = _run_captured(
                    cli_auth._cmd_auth_logout,
                    env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
                )
            self.assertEqual(rc_bad_env, 0)

            # auth status stays purely offline and never loads .env
            with mock.patch.object(
                cli_auth, "load_env_files", side_effect=AssertionError("must not load .env")
            ):
                rc_st, _o, _e = _run_captured(
                    cli_auth._cmd_auth_status,
                    as_json=True,
                    env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
                )
            self.assertEqual(rc_st, 0)

    def test_auth_status_non_default_profile_next_hint_preserves_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "app"
            _write_private_store(app_home / "auth", _sample_store())

            rc_work, out_work, _err_work = _run_captured(
                cli_auth._cmd_auth_status,
                profile="work",
                env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
            )
            self.assertEqual(rc_work, 0)
            self.assertIn("run 'agent-voice-input auth login --profile work'", out_work)

            # Default profile omits --profile
            rc_def, out_def, _err_def = _run_captured(
                cli_auth._cmd_auth_status,
                profile="default",
                env={"AGENT_VOICE_INPUT_HOME": str(Path(td) / "empty_app")},
            )
            self.assertEqual(rc_def, 0)
            self.assertIn("run 'agent-voice-input auth login'", out_def)
            self.assertNotIn("--profile default", out_def)

    def test_status_open_permissions_hint_is_platform_aware(self) -> None:
        payload = {
            "provider": "chatgpt",
            "status": "connected",
            "connected": True,
            "exists": True,
            "profile": "default",
            "active_profile": "default",
            "profiles": ["default"],
            "has_direct_scope": True,
            "permissions_ok": False,
        }
        with mock.patch.object(openai_oauth.os, "name", "nt"):
            win_text = "\n".join(cli_auth._format_auth_status_human(payload))
        self.assertIn("NTFS permissions too open", win_text)
        self.assertNotIn("chmod", win_text)

        with mock.patch.object(openai_oauth.os, "name", "posix"):
            posix_text = "\n".join(cli_auth._format_auth_status_human(payload))
        self.assertIn("chmod 700 / chmod 600", posix_text)

    def test_leading_dash_profile_login_cmd_parses_through_real_cli(self) -> None:
        import shlex
        from agent_voice_input.cli_common import _format_auth_login_cmd

        cmd_str = _format_auth_login_cmd("-work")
        self.assertEqual(cmd_str, "agent-voice-input auth login --profile=-work")
        argv = shlex.split(cmd_str)[1:]
        self.assertEqual(argv, ["auth", "login", "--profile=-work"])

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            seen_profiles: list[str] = []

            def _fake_login(_auth_dir, **kwargs):
                seen_profiles.append(kwargs["profile"])
                return LoginResult(
                    profile=kwargs["profile"],
                    account_sub="sub-dash",
                    account_email_masked="d***@example.com",
                    client_id_prefix="oaiapp_d...",
                    expires_at=1_800_003_600,
                    scopes=(REQUIRED_SCOPE,),
                    reused_client=False,
                )

            with (
                mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True),
                mock.patch.object(cli_auth, "oauth_login", side_effect=_fake_login),
                mock.patch.object(cli_auth, "is_wsl", return_value=False),
            ):
                rc, out, err = _run_captured(cli.main, argv)
            self.assertEqual(rc, 0, err)
            self.assertEqual(seen_profiles, ["-work"])
            self.assertIn("profile=-work", out)


if __name__ == "__main__":
    unittest.main()
