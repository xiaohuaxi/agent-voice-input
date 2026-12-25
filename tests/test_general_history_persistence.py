"""Tests for persistent personal dictation history (<app_home>/general/history.json).

Covers:
- Config parsing & validation of ``[refiner.general_history] persist`` (always | on_exit | off)
- ``resolve_general_history_dir`` hermetic isolation & permission checks
- Tier 1 ``GeneralHistoryStore`` export/import/trim/freeze/clear/secret-filter semantics
- Tier 2 ``general_history_store`` locking, orphan .pyzk.*.tmp cleanup, 8 MiB bounds,
  security/fail-open recovery, no-TTL retention, and receiver fingerprinting
- Daemon lifecycle (lock-after load/delete, SIGHUP & urgent SIGTERM close flush order,
  all-mode secret skipping, runtime OAuth account-switch isolation)
- ``OpenAIResponsesRefiner`` first-request ``expected_account_sub`` pinning and
  ``OAuthTransientError`` ``refresh_leeway_sec=0`` regression
"""
from __future__ import annotations

import datetime
import errno
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input._vendor.py_zerokit import atomic_io as _zerokit_atomic_io  # noqa: E402
from agent_voice_input._vendor.py_zerokit import file_lock as _zerokit_file_lock  # noqa: E402
from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    Config,
    ConfigError,
    DEFAULT_GENERAL_HISTORY_PERSIST,
    GeneralHistoryConfig,
    RefinerConfig,
    _validate_general_history_config,
    load_config,
    redact_secrets,
    resolve_general_history_dir,
)
from agent_voice_input.daemon import (  # noqa: E402
    VoiceInputDaemon,
    _OAUTH_SIG_NEEDS_CONVERGE,
    _UnavailableRefiner,
)
from agent_voice_input.general_history import GeneralHistoryStore  # noqa: E402
from agent_voice_input.general_history_store import (  # noqa: E402
    GeneralHistoryPersistence,
    HISTORY_FILENAME,
    HISTORY_SCHEMA_VERSION,
    _cleanup_orphan_tmp_files,
    _inspect_existing_general_dir,
    _read_snapshot_bytes,
    _safe_unlink_regular_file,
    compute_receiver_fingerprint,
    normalize_receiver_base_url,
)
from agent_voice_input.http_transport import HttpResponse  # noqa: E402
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.openai_oauth import (  # noqa: E402
    AccessTokenResult,
    OAuthAuthRequiredError,
    OAuthTransientError,
    REQUIRED_SCOPE,
    STORE_FILENAME,
    STORE_VERSION,
)
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner_core import BaseRefiner, RefinerResult  # noqa: E402
from agent_voice_input.refiner_responses import OpenAIResponsesRefiner  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402

from tests.test_general_history import (  # noqa: E402
    _MinimalFakePlatform,
    _RecordingAsr,
    _SpyRefiner,
    _make_test_wav as _make_speech_wav,
    _run_daemon_utterance,
    _ts,
)

_UTC8 = datetime.timezone(datetime.timedelta(hours=8))


def _write_oauth_store(
    auth_dir: Path,
    *,
    profile: str = "default",
    account_sub: str = "user-sub-a",
    access_token: str = "tok-a-123456",
    refresh_token: str = "ref-a-123456",
    expires_at: int | None = None,
) -> Path:
    auth_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(auth_dir, 0o700)
    now = int(time.time())
    exp = int(expires_at) if expires_at is not None else (now + 3600)
    data = {
        "version": STORE_VERSION,
        "active_profile": profile,
        "profiles": {
            profile: {
                "client_id": "oaiapp_test_12345678",
                "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                "status": "connected",
                "access_token": access_token,
                "refresh_token": refresh_token,
                "token_type": "Bearer",
                "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
                "expires_at": exp,
                "earliest_refresh_at": now + 1800,
                "obtained_at": now - 60,
                "refreshed_at": now - 30,
                "account_sub": account_sub,
                "account_email": "u@example.com",
            }
        },
    }
    p = auth_dir / STORE_FILENAME
    p.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(p, 0o600)
    if os.name == "nt":
        from agent_voice_input._vendor.py_zerokit.private_fs import chmod_private

        chmod_private(auth_dir)
        chmod_private(p)
    return p


class TestGeneralHistoryPersistConfig(unittest.TestCase):
    def test_persist_default_and_example_toml(self) -> None:
        cfg = Config()
        self.assertTrue(cfg.refiner.general_history.enabled)
        self.assertEqual(cfg.refiner.general_history.persist, "always")
        self.assertEqual(DEFAULT_GENERAL_HISTORY_PERSIST, "always")

        ex_cfg, _ = load_config(
            config_path=REPO_ROOT / "config.example.toml",
            env={},
            load_default_env_files=False,
        )
        self.assertTrue(ex_cfg.refiner.general_history.enabled)
        self.assertEqual(ex_cfg.refiner.general_history.persist, "always")

    def test_default_enabled_persists_and_explicit_opt_outs_clean_residual_without_writing(self) -> None:
        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="Notes", bundle_id="com.apple.Notes", title="t")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-test-valid-key"}
            hist_path = td_path / ".agent-voice-input" / "general" / HISTORY_FILENAME

            # 1. Default Config() -> enabled=True & persist="always" persists confirmed general utterances
            cfg_default = Config(refiner=RefinerConfig(provider="deepseek"))
            self.assertTrue(cfg_default.refiner.general_history.enabled)
            self.assertEqual(cfg_default.refiner.general_history.persist, "always")
            d_def = VoiceInputDaemon(
                cfg_default,
                env=env,
                runtime_dir=td_path / "rt_def",
                platform=_MinimalFakePlatform(),
                asr_provider=_RecordingAsr("默认开启首句"),
                refiner=_SpyRefiner(out_text="默认开启持久化终稿"),
                tracker=SessionTracker(
                    home_dir=td_path,
                    runtime_dir=td_path / "rt_def",
                    env=env,
                ),
            )
            try:
                d_def.acquire_lock()
                self.assertTrue(d_def._startup_general_history_after_lock())
                self.assertIsNotNone(d_def.general_history)
                _run_daemon_utterance(d_def, wav_bytes, seq_id=1, win=win)
                self.assertTrue(hist_path.is_file())
                saved = json.loads(hist_path.read_text(encoding="utf-8"))
                self.assertIn("默认开启持久化终稿", saved["buckets"][0]["active_entries"][0])
            finally:
                d_def.close()

            # 2. Explicit enabled=False cleans residual history.json on startup and never writes on utterance/close
            cfg_disabled = Config(
                refiner=RefinerConfig(
                    provider="deepseek",
                    general_history=GeneralHistoryConfig(enabled=False),
                )
            )
            d_dis = VoiceInputDaemon(
                cfg_disabled,
                env=env,
                runtime_dir=td_path / "rt_dis",
                platform=_MinimalFakePlatform(),
                asr_provider=_RecordingAsr("关闭后口述"),
                refiner=_SpyRefiner(out_text="关闭后不落盘"),
                tracker=SessionTracker(
                    home_dir=td_path,
                    runtime_dir=td_path / "rt_dis",
                    env=env,
                ),
            )
            try:
                d_dis.acquire_lock()
                self.assertFalse(d_dis._startup_general_history_after_lock())
                self.assertIsNone(d_dis.general_history)
                self.assertFalse(hist_path.exists())
                _run_daemon_utterance(d_dis, wav_bytes, seq_id=1, win=win)
                self.assertFalse(hist_path.exists())
            finally:
                d_dis.close()
            self.assertFalse(hist_path.exists())

            # 3. Re-seed residual file, then explicit persist="off" cleans residual and stays pure in-memory
            hist_path.parent.mkdir(parents=True, exist_ok=True)
            hist_path.write_text("{}", encoding="utf-8")
            os.chmod(hist_path, 0o600)
            cfg_mem_only = Config(
                refiner=RefinerConfig(
                    provider="deepseek",
                    general_history=GeneralHistoryConfig(persist="off"),
                )
            )
            self.assertTrue(cfg_mem_only.refiner.general_history.enabled)
            self.assertEqual(cfg_mem_only.refiner.general_history.persist, "off")
            d_mem = VoiceInputDaemon(
                cfg_mem_only,
                env=env,
                runtime_dir=td_path / "rt_mem",
                platform=_MinimalFakePlatform(),
                asr_provider=_RecordingAsr("纯内存口述"),
                refiner=_SpyRefiner(out_text="纯内存不落盘终稿"),
                tracker=SessionTracker(
                    home_dir=td_path,
                    runtime_dir=td_path / "rt_mem",
                    env=env,
                ),
            )
            try:
                d_mem.acquire_lock()
                self.assertFalse(d_mem._startup_general_history_after_lock())
                self.assertIsNotNone(d_mem.general_history)
                self.assertFalse(hist_path.exists())
                _run_daemon_utterance(d_mem, wav_bytes, seq_id=1, win=win)
                assert d_mem.general_history is not None
                self.assertIn("纯内存不落盘终稿", d_mem.general_history.snapshot(process="Notes")[0])
                self.assertFalse(hist_path.exists())
            finally:
                d_mem.close()
            self.assertFalse(hist_path.exists())

    def test_persist_toml_modes_and_validation_even_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            for raw_val, expected in (
                ("always", "always"),
                ("ON_EXIT", "on_exit"),
                ("off", "off"),
            ):
                p.write_text(
                    f'[refiner.general_history]\nenabled = false\npersist = "{raw_val}"\n',
                    encoding="utf-8",
                )
                cfg, _ = load_config(config_path=p, env={}, load_default_env_files=False)
                self.assertFalse(cfg.refiner.general_history.enabled)
                self.assertEqual(cfg.refiner.general_history.persist, expected)

            for bad_toml in (
                '[refiner.general_history]\nenabled = false\npersist = "disk"\n',
                '[refiner.general_history]\nenabled = true\npersist = "never"\n',
                "[refiner.general_history]\nenabled = false\npersist = true\n",
                "[refiner.general_history]\nenabled = false\npersist = 123\n",
            ):
                p.write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config(config_path=p, env={}, load_default_env_files=False)

        with self.assertRaises(ConfigError):
            _validate_general_history_config(GeneralHistoryConfig(persist=123))  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            _validate_general_history_config(GeneralHistoryConfig(persist="invalid"))

    @unittest.skipIf(os.name == "nt", "POSIX-only: 0700 directory mode assertion")
    def test_resolve_general_history_dir_isolation_and_create(self) -> None:
        self.assertIsNone(resolve_general_history_dir(env={}))

        with tempfile.TemporaryDirectory() as td:
            custom_home = Path(td) / "custom-home"
            env = {
                "AGENT_VOICE_INPUT_HOME": str(custom_home),
                "AGENT_VOICE_INPUT_CONFIG": str(Path(td) / "other" / "config.toml"),
            }
            d_no_create = resolve_general_history_dir(env=env, create=False)
            self.assertEqual(d_no_create, custom_home / "general")
            self.assertFalse(custom_home.exists())

            d_created = resolve_general_history_dir(env=env, create=True)
            self.assertEqual(d_created, custom_home / "general")
            self.assertTrue(d_created is not None and d_created.is_dir())
            self.assertEqual(stat.S_IMODE(d_created.stat().st_mode), 0o700)


class TestGeneralHistoryStoreStateMethods(unittest.TestCase):
    def test_export_import_roundtrip_global_and_app_lru_order(self) -> None:
        cfg_g = GeneralHistoryConfig(enabled=True, scope="global", max_chars=220, chunk_chars=70)
        s1 = GeneralHistoryStore(cfg_g, tz=_UTC8)
        self.assertTrue(s1.is_empty())
        self.assertEqual(s1.revision, 0)
        s1.clear()
        self.assertEqual(s1.revision, 0)

        for i in range(6):
            ok = s1.append(
                f"第{i}条【未闭合内容" + ("测试" * 18),
                process="WeChat",
                ts=_ts(2026, 12, 15, 10, i),
            )
            self.assertTrue(ok)
        self.assertFalse(s1.is_empty())
        snap1, ep1 = s1.snapshot_with_epoch(process="WeChat")
        exported = s1.export_state()
        self.assertEqual(exported["scope"], "global")
        self.assertEqual(len(exported["buckets"]), 1)
        self.assertEqual(exported["buckets"][0]["key"], "global")
        self.assertGreater(ep1, 0)

        s2 = GeneralHistoryStore(cfg_g, tz=_UTC8)
        self.assertTrue(s2.import_state(exported))
        snap2, ep2 = s2.snapshot_with_epoch(process="WeChat")
        self.assertEqual(snap2, snap1)
        self.assertEqual(ep2, ep1)

        # App scope preserves exact LRU order across buckets
        cfg_a = GeneralHistoryConfig(enabled=True, scope="app", max_chars=200, chunk_chars=80)
        sa1 = GeneralHistoryStore(cfg_a, max_buckets=3, tz=_UTC8)
        sa1.append("a1", process="AppA", ts=_ts(2026, 12, 15, 10, 0))
        sa1.append("b1", process="AppB", ts=_ts(2026, 12, 15, 10, 1))
        sa1.append("a2", process="AppA", ts=_ts(2026, 12, 15, 10, 2))  # AppA becomes newest
        exp_a = sa1.export_state()
        self.assertEqual([b["key"] for b in exp_a["buckets"]], ["proc:appb", "proc:appa"])

        sa2 = GeneralHistoryStore(cfg_a, max_buckets=1, tz=_UTC8)
        self.assertTrue(sa2.import_state(exp_a))
        # Evicts oldest (AppB) and keeps newest (AppA)
        self.assertEqual(sa2.snapshot(process="AppB"), ())
        self.assertIn("a2", sa2.snapshot(process="AppA")[0])

    def test_import_state_trimming_on_shrink_and_empty_active_render(self) -> None:
        cfg_small = GeneralHistoryConfig(enabled=True, scope="global", max_chars=25, chunk_chars=20)
        s = GeneralHistoryStore(cfg_small, tz=_UTC8)
        # Shrink evicts sealed chunks, drops older active entries, and truncates overlong single active entry
        ok = s.import_state(
            {
                "scope": "global",
                "buckets": [
                    {
                        "key": "global",
                        "eviction_epoch": 3,
                        "sealed_chunks": ["A" * 20, "B" * 20],
                        "active_entries": ["older-entry-12345", "Z" * 40],
                    }
                ],
            }
        )
        self.assertTrue(ok)
        chunks, epoch = s.snapshot_with_epoch()
        self.assertEqual(epoch, 5)  # 3 + 2 evicted sealed chunks
        self.assertEqual(chunks, ("Z" * 25,))

        # Sealed-only bucket (empty active_entries) renders without empty tail chunk
        s_sealed = GeneralHistoryStore(
            GeneralHistoryConfig(enabled=True, scope="global", max_chars=100, chunk_chars=50),
            tz=_UTC8,
        )
        self.assertTrue(
            s_sealed.import_state(
                {
                    "scope": "global",
                    "buckets": [
                        {
                            "key": "global",
                            "eviction_epoch": 1,
                            "sealed_chunks": ["[12-15 10:00] sealed-only"],
                            "active_entries": [],
                        }
                    ],
                }
            )
        )
        self.assertEqual(s_sealed.snapshot(), ("[12-15 10:00] sealed-only",))

        # Bucket emptied after eviction is skipped cleanly
        s_evicted = GeneralHistoryStore(cfg_small, tz=_UTC8)
        self.assertTrue(
            s_evicted.import_state(
                {
                    "scope": "global",
                    "buckets": [
                        {
                            "key": "global",
                            "eviction_epoch": 0,
                            "sealed_chunks": ["X" * 100],
                            "active_entries": [],
                        }
                    ],
                }
            )
        )
        self.assertTrue(s_evicted.is_empty())
        self.assertEqual(s_evicted.export_state()["buckets"], [])

    def test_import_state_rejects_invalid_and_freeze_clear_redact(self) -> None:
        s_dis = GeneralHistoryStore(GeneralHistoryConfig(enabled=False))
        self.assertFalse(s_dis.import_state({"scope": "global", "buckets": []}))

        s_g = GeneralHistoryStore(GeneralHistoryConfig(enabled=True, scope="global"))
        s_g.append("existing", process="Notes", ts=_ts(2026, 12, 15, 10, 0))
        bad_payloads = [
            "not-a-mapping",
            {"scope": "app", "buckets": []},
            {"scope": 123, "buckets": []},
            {"scope": "global", "buckets": "not-list"},
            {"scope": "global", "buckets": [{"key": "global", "sealed_chunks": [], "active_entries": ["a"]}, {"key": "global", "sealed_chunks": [], "active_entries": ["b"]}]},
            {"scope": "global", "buckets": ["not-dict"]},
            {"scope": "global", "buckets": [{"key": "proc:x", "sealed_chunks": [], "active_entries": ["a"]}]},
            {"scope": "global", "buckets": [{"key": "", "sealed_chunks": [], "active_entries": ["a"]}]},
            {"scope": "global", "buckets": [{"key": "global", "eviction_epoch": True, "sealed_chunks": [], "active_entries": ["a"]}]},
            {"scope": "global", "buckets": [{"key": "global", "eviction_epoch": -1, "sealed_chunks": [], "active_entries": ["a"]}]},
            {"scope": "global", "buckets": [{"key": "global", "sealed_chunks": "bad", "active_entries": []}]},
            {"scope": "global", "buckets": [{"key": "global", "sealed_chunks": [""], "active_entries": []}]},
            {"scope": "global", "buckets": [{"key": "global", "sealed_chunks": [], "active_entries": [123]}]},
        ]
        for bad in bad_payloads:
            self.assertFalse(s_g.import_state(bad), f"expected False for {bad!r}")  # type: ignore[arg-type]
        # Existing state untouched after failed imports
        self.assertIn("existing", s_g.snapshot()[0])

        s_a = GeneralHistoryStore(GeneralHistoryConfig(enabled=True, scope="app"))
        self.assertFalse(
            s_a.import_state(
                {"scope": "app", "buckets": [{"key": "badkey", "sealed_chunks": [], "active_entries": ["x"]}]}
            )
        )
        self.assertFalse(
            s_a.import_state(
                {
                    "scope": "app",
                    "buckets": [
                        {"key": "proc:a", "sealed_chunks": [], "active_entries": ["x"]},
                        {"key": "proc:a", "sealed_chunks": [], "active_entries": ["y"]},
                    ],
                }
            )
        )
        s_bad_scope = GeneralHistoryStore(GeneralHistoryConfig(enabled=True, scope="weird"))
        self.assertFalse(
            s_bad_scope.import_state(
                {"scope": "weird", "buckets": [{"key": "x", "sealed_chunks": [], "active_entries": ["a"]}]}
            )
        )

        # Redact filter on append skips entire entry
        env = {"DEEPSEEK_API_KEY": "sk-secret-value-99999"}
        self.assertFalse(
            s_g.append(
                "my key is sk-secret-value-99999",
                process="Notes",
                ts=_ts(2026, 12, 15, 10, 5),
                redact_fn=lambda t: redact_secrets(t, env),
            )
        )
        self.assertNotIn("REDACTED", s_g.snapshot()[0])

        # Clear & freeze
        s_g.clear()
        self.assertTrue(s_g.is_empty())
        self.assertFalse(s_g.frozen)
        s_g.freeze()
        self.assertTrue(s_g.frozen)
        self.assertFalse(s_g.append("after freeze", process="Notes"))
        self.assertFalse(s_g.import_state({"scope": "global", "buckets": []}))


class TestReceiverFingerprintAndPersistenceStore(unittest.TestCase):
    def test_receiver_fingerprint_normalization_and_isolation(self) -> None:
        self.assertEqual(compute_receiver_fingerprint(provider="off"), "")
        self.assertEqual(compute_receiver_fingerprint(provider=""), "")
        self.assertEqual(compute_receiver_fingerprint(provider="chatgpt", oauth_account_sub=""), "")

        fp_cg_a = compute_receiver_fingerprint(
            provider="codex", oauth_profile="default", oauth_account_sub="sub-a"
        )
        fp_cg_a2 = compute_receiver_fingerprint(
            provider="chatgpt", oauth_profile="default", oauth_account_sub="sub-a", model="gpt-6-luna"
        )
        fp_cg_b = compute_receiver_fingerprint(
            provider="chatgpt", oauth_profile="default", oauth_account_sub="sub-b"
        )
        fp_cg_p2 = compute_receiver_fingerprint(
            provider="chatgpt", oauth_profile="work", oauth_account_sub="sub-a"
        )
        self.assertTrue(fp_cg_a.startswith("sha256:"))
        self.assertEqual(len(fp_cg_a), len("sha256:") + 64)
        self.assertEqual(fp_cg_a, fp_cg_a2)
        self.assertNotEqual(fp_cg_a, fp_cg_b)
        self.assertNotEqual(fp_cg_a, fp_cg_p2)

        # Direct provider ignores model & API key; normalizes URL host/port/userinfo/secret query
        fp_ds1 = compute_receiver_fingerprint(
            provider="deepseek",
            base_url="https://user:pass@API.DEEPSEEK.COM:443/v1/?api_key=sk-123&tenant=t1#frag",
            model="deepseek-flash",
        )
        fp_ds2 = compute_receiver_fingerprint(
            provider="deepseek",
            base_url="https://api.deepseek.com/v1?tenant=t1",
            model="deepseek-chat-v4",
        )
        self.assertEqual(fp_ds1, fp_ds2)

        # Different routing_key / tenant / path -> different fingerprint (exact-match secret param filter!)
        fp_ds3 = compute_receiver_fingerprint(
            provider="deepseek",
            base_url="https://api.deepseek.com/v2?tenant=t1",
        )
        self.assertNotEqual(fp_ds1, fp_ds3)

        fp_rk_a = compute_receiver_fingerprint(
            provider="openai-compatible",
            base_url="https://proxy.example.com/v1?routing_key=a&api_key=sk-secret-1&x-api-key=k1&sig=s1&PASSWD=p1",
        )
        fp_rk_b = compute_receiver_fingerprint(
            provider="openai-compatible",
            base_url="https://proxy.example.com/v1?routing_key=b&token=tok-2&auth_token=at-2&secret=sec-2&signature=sg-2",
        )
        fp_rk_a_clean = compute_receiver_fingerprint(
            provider="openai-compatible",
            base_url="https://proxy.example.com/v1?routing_key=a",
        )
        self.assertEqual(fp_rk_a, fp_rk_a_clean)
        self.assertNotEqual(fp_rk_a, fp_rk_b)
        self.assertEqual(
            normalize_receiver_base_url(
                "openai-compatible",
                "https://proxy.example.com/v1?routing_key=a&key=k&apikey=ak&access_token=at&auth=au&password=pw",
            ),
            "https://proxy.example.com/v1?routing_key=a",
        )

        # OpenRouter isolates upstream vendor prefix
        fp_or_g1 = compute_receiver_fingerprint(provider="openrouter", model="google/gemini-3.8-flash")
        fp_or_g2 = compute_receiver_fingerprint(provider="openrouter", model="google/gemini-3.9-pro")
        fp_or_a = compute_receiver_fingerprint(provider="openrouter", model="anthropic/claude-sonnet")
        self.assertEqual(fp_or_g1, fp_or_g2)
        self.assertNotEqual(fp_or_g1, fp_or_a)

        # AGY fixed identity & edge URLs
        self.assertEqual(normalize_receiver_base_url("agy"), "agy-acp")
        self.assertEqual(normalize_receiver_base_url("openai-compatible", ""), "")
        self.assertEqual(normalize_receiver_base_url("openai-compatible", "not-a-url/"), "not-a-url")
        self.assertEqual(
            normalize_receiver_base_url("openai-compatible", "http://[::1]:8080/v1/"),
            "http://[::1]:8080/v1",
        )
        self.assertEqual(
            normalize_receiver_base_url("openai-compatible", "http://example.com:80/v1"),
            "http://example.com/v1",
        )
        self.assertEqual(
            normalize_receiver_base_url("openai-compatible", "https://example.com:badport/v1"),
            "https://example.com/v1",
        )
        # Malformed IPv6 URLs raising ValueError in urlsplit() must never crash fingerprinting
        self.assertEqual(normalize_receiver_base_url("deepseek", "https://[::1/v1"), "")
        self.assertEqual(
            compute_receiver_fingerprint(provider="deepseek", base_url="https://[::1/v1"),
            "",
        )
        self.assertEqual(
            compute_receiver_fingerprint(
                provider="openrouter", base_url="https://[::1/v1", model="openai/gpt-5"
            ),
            "",
        )

    @unittest.skipIf(os.name == "nt", "POSIX-only: 0600 file mode assertion")
    def test_persistence_three_modes_orphan_cleanup_no_ttl_and_isolated_env(self) -> None:
        fp = compute_receiver_fingerprint(provider="deepseek")
        cfg = GeneralHistoryConfig(enabled=True, scope="global", max_chars=2000, chunk_chars=500)

        # 1. Hermetic env without HOME -> silent in-memory degradation
        logs: list[str] = []
        p_iso = GeneralHistoryPersistence(env={}, log_fn=logs.append)
        s_iso = GeneralHistoryStore(cfg, tz=_UTC8)
        self.assertFalse(
            p_iso.startup_after_lock(enabled=True, persist_mode="always", store=s_iso, receiver_fingerprint=fp)
        )
        self.assertFalse(p_iso.owned)
        self.assertTrue(any("isolated env" in m for m in logs))

        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "home"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
            gen_dir = app_home / "general"
            hist_path = gen_dir / HISTORY_FILENAME

            # 2. persist="off" when dir absent -> does NOT create empty general/ dir
            p_off0 = GeneralHistoryPersistence(env=env)
            self.assertFalse(
                p_off0.startup_after_lock(
                    enabled=True, persist_mode="off", store=GeneralHistoryStore(cfg), receiver_fingerprint=fp
                )
            )
            self.assertFalse(gen_dir.exists())

            # 3. persist="always": create 0700 dir, clean orphan .pyzk.*.tmp, write 0600 file
            gen_dir.mkdir(parents=True, mode=0o700)
            orphan = gen_dir / ".pyzk.12345.0123456789abcdef.tmp"
            orphan.write_bytes(b"stale")
            keep_other = gen_dir / "other.txt"
            keep_other.write_text("keep", encoding="utf-8")

            s1 = GeneralHistoryStore(cfg, tz=_UTC8)
            p1 = GeneralHistoryPersistence(env=env, log_fn=logs.append)
            self.assertTrue(
                p1.startup_after_lock(enabled=True, persist_mode="always", store=s1, receiver_fingerprint=fp)
            )
            self.assertTrue(p1.owned)
            self.assertTrue(p1.dir_lock_held)
            self.assertFalse(orphan.exists())
            self.assertTrue(keep_other.exists())

            s1.append("第一句历史", process="WeChat", ts=_ts(2026, 12, 15, 9, 0))
            self.assertTrue(p1.save_snapshot(s1, receiver_fingerprint=fp, generation=0))
            self.assertTrue(hist_path.is_file())
            self.assertEqual(stat.S_IMODE(hist_path.stat().st_mode), 0o600)
            payload = json.loads(hist_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], HISTORY_SCHEMA_VERSION)
            self.assertEqual(payload["scope"], "global")
            self.assertEqual(payload["receiver_fingerprint"], fp)
            self.assertTrue(payload["updated_at"].endswith("Z"))
            self.assertEqual(payload["buckets"][0]["key"], "global")

            # Clean close in always mode needs no rewrite; release dir lock
            self.assertFalse(p1.flush_on_close(s1, persist_mode="always", receiver_fingerprint=fp, close_generation=1))
            p1.close_and_release()

            # 4. Very old updated_at (no TTL!) + unknown forward-compat fields -> restores intact!
            payload["updated_at"] = "2019-01-01T00:00:00Z"
            payload["future_top_field"] = {"v": 99}
            payload["buckets"][0]["future_bucket_field"] = "ok"
            hist_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

            s2 = GeneralHistoryStore(cfg, tz=_UTC8)
            p2 = GeneralHistoryPersistence(env=env)
            self.assertTrue(
                p2.startup_after_lock(enabled=True, persist_mode="on_exit", store=s2, receiver_fingerprint=fp)
            )
            # on_exit deletes history.json right after loading into memory!
            self.assertFalse(hist_path.exists())
            self.assertIn("第一句历史", s2.snapshot(process="WeChat")[0])
            s2.append("第二句退出落盘", process="Notes", ts=_ts(2026, 12, 15, 9, 5))
            # Flush on close writes it back
            self.assertTrue(p2.flush_on_close(s2, persist_mode="on_exit", receiver_fingerprint=fp, close_generation=1))
            p2.close_and_release()
            self.assertTrue(hist_path.is_file())

            # 5. persist="off" removes residual history.json
            p_off = GeneralHistoryPersistence(env=env)
            self.assertFalse(
                p_off.startup_after_lock(
                    enabled=True, persist_mode="off", store=GeneralHistoryStore(cfg), receiver_fingerprint=fp
                )
            )
            self.assertFalse(hist_path.exists())

    @unittest.skipIf(os.name == "nt", "POSIX-only: fcntl.flock ENOLCK fallback semantics")
    def test_directory_lock_contention_and_unsupported_flock_fallback(self) -> None:
        fp = compute_receiver_fingerprint(provider="deepseek")
        cfg = GeneralHistoryConfig(enabled=True, scope="global")

        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "home"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
            p1 = GeneralHistoryPersistence(env=env)
            s1 = GeneralHistoryStore(cfg, tz=_UTC8)
            self.assertTrue(
                p1.startup_after_lock(enabled=True, persist_mode="always", store=s1, receiver_fingerprint=fp)
            )
            s1.append("主实例数据", process="Notes", ts=_ts(2026, 12, 15, 10, 0))
            self.assertTrue(p1.save_snapshot(s1, receiver_fingerprint=fp))

            # Second instance hits LockBusyError -> degrades to pure memory without deleting or modifying p1's file
            logs2: list[str] = []
            p2 = GeneralHistoryPersistence(env=env, log_fn=logs2.append)
            s2 = GeneralHistoryStore(cfg, tz=_UTC8)
            self.assertFalse(
                p2.startup_after_lock(enabled=True, persist_mode="on_exit", store=s2, receiver_fingerprint=fp)
            )
            self.assertFalse(p2.owned)
            self.assertTrue(s2.is_empty())
            self.assertTrue((app_home / "general" / HISTORY_FILENAME).is_file())
            self.assertTrue(any("locked by another instance" in m for m in logs2))

            # Even persist="off" skips cleanup when dir lock is busy!
            p_off = GeneralHistoryPersistence(env=env)
            self.assertFalse(
                p_off.startup_after_lock(enabled=False, persist_mode="off", store=None, receiver_fingerprint=fp)
            )
            self.assertTrue((app_home / "general" / HISTORY_FILENAME).is_file())
            p1.close_and_release()

            # Unsupported flock (ENOLCK) -> degrades to unlocked persistence and skips orphan cleanup
            gen_dir = app_home / "general"
            orphan = gen_dir / ".pyzk.9999.abcdef0123456789.tmp"
            orphan.write_bytes(b"leave-alone-when-unlocked")
            logs_u: list[str] = []
            p_u = GeneralHistoryPersistence(env=env, log_fn=logs_u.append)
            s_u = GeneralHistoryStore(cfg, tz=_UTC8)
            with mock.patch.object(
                _zerokit_file_lock, "fd_lock", side_effect=OSError(errno.ENOLCK, "no locks")
            ):
                ok = p_u.startup_after_lock(
                    enabled=True, persist_mode="always", store=s_u, receiver_fingerprint=fp
                )
            self.assertTrue(ok)
            self.assertTrue(p_u.owned)
            self.assertFalse(p_u.dir_lock_held)
            self.assertTrue(orphan.exists())  # NOT cleaned when unlocked!
            self.assertIn("主实例数据", s_u.snapshot(process="Notes")[0])
            self.assertTrue(any("flock unsupported" in m for m in logs_u))
            p_u.close_and_release()

    @unittest.skipIf(os.name == "nt", "POSIX-only: os.symlink and os.getuid owner checks")
    def test_security_fail_open_corruption_oversize_symlink_and_redaction(self) -> None:
        fp = compute_receiver_fingerprint(provider="deepseek")
        cfg = GeneralHistoryConfig(enabled=True, scope="global", max_chars=2000, chunk_chars=500)

        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "home"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
            gen_dir = app_home / "general"
            gen_dir.mkdir(parents=True, mode=0o700)
            hist_path = gen_dir / HISTORY_FILENAME

            # Fail-open bad file payloads -> deleted and cold-started
            bad_files = [
                b"\xff\xfeinvalid-utf8",
                b"{not json",
                b"[]",
                json.dumps({"schema_version": 2, "scope": "global", "receiver_fingerprint": fp, "buckets": []}).encode(),
                json.dumps({"schema_version": True, "scope": "global", "receiver_fingerprint": fp, "buckets": []}).encode(),
                json.dumps({"schema_version": 1, "scope": "app", "receiver_fingerprint": fp, "buckets": []}).encode(),
                json.dumps({"schema_version": 1, "scope": "global", "receiver_fingerprint": "sha256:other", "buckets": []}).encode(),
                json.dumps({"schema_version": 1, "scope": "global", "receiver_fingerprint": fp, "buckets": "bad"}).encode(),
                json.dumps({"schema_version": 1, "scope": "global", "receiver_fingerprint": fp, "buckets": [{"key": "bad", "sealed_chunks": [], "active_entries": ["x"]}]}).encode(),
            ]
            for idx, raw in enumerate(bad_files):
                hist_path.write_bytes(raw)
                s = GeneralHistoryStore(cfg, tz=_UTC8)
                p = GeneralHistoryPersistence(env=env)
                self.assertTrue(
                    p.startup_after_lock(enabled=True, persist_mode="always", store=s, receiver_fingerprint=fp),
                    f"case {idx}",
                )
                self.assertTrue(s.is_empty(), f"case {idx}")
                self.assertFalse(hist_path.exists(), f"case {idx} should delete bad file")
                p.close_and_release()

            # Oversized read (> max_bytes) -> deleted & cold-started
            hist_path.write_bytes(b"{" + b" " * 2000 + b"}")
            s_ov = GeneralHistoryStore(cfg, tz=_UTC8)
            p_ov = GeneralHistoryPersistence(env=env, max_bytes=512)
            self.assertTrue(
                p_ov.startup_after_lock(enabled=True, persist_mode="always", store=s_ov, receiver_fingerprint=fp)
            )
            self.assertTrue(s_ov.is_empty())
            self.assertFalse(hist_path.exists())
            # Oversized write (> max_bytes) -> skipped cleanly
            s_ov.append("超长内容" * 100, process="Notes", ts=_ts(2026, 12, 15, 10, 0))
            self.assertFalse(p_ov.save_snapshot(s_ov, receiver_fingerprint=fp))
            self.assertFalse(hist_path.exists())
            p_ov.close_and_release()

            # Symlink history.json -> refused and NOT unlinked
            victim = Path(td) / "victim.txt"
            victim.write_text("keep-me", encoding="utf-8")
            os.symlink(victim, hist_path)
            s_sym = GeneralHistoryStore(cfg, tz=_UTC8)
            p_sym = GeneralHistoryPersistence(env=env)
            self.assertTrue(
                p_sym.startup_after_lock(enabled=True, persist_mode="always", store=s_sym, receiver_fingerprint=fp)
            )
            self.assertTrue(s_sym.is_empty())
            self.assertTrue(hist_path.is_symlink())
            self.assertTrue(victim.exists())
            p_sym.close_and_release()
            hist_path.unlink()

            # Wrong UID -> refused and NOT unlinked
            hist_path.write_text("{}", encoding="utf-8")
            data_uid, st_uid = _read_snapshot_bytes(hist_path, expected_uid=os.getuid() + 12345)
            self.assertIsNone(data_uid)
            self.assertEqual(st_uid, "wrong_uid")
            self.assertFalse(_safe_unlink_regular_file(hist_path, expected_uid=os.getuid() + 12345))
            self.assertTrue(hist_path.exists())
            hist_path.unlink()

            # Non-regular file (directory at history.json) -> refused
            hist_path.mkdir()
            data_dir, st_dir = _read_snapshot_bytes(hist_path, expected_uid=os.getuid())
            self.assertIsNone(data_dir)
            self.assertEqual(st_dir, "non_regular")
            hist_path.rmdir()

            # Pre-write redaction safety net & load-time trim/sanitize rewrite in always mode
            secret_env = {"OPENAI_API_KEY": "sk-proj-supersecret987654321"}
            redact_fn = lambda text: redact_secrets(text, secret_env)
            pre_data = {
                "schema_version": 1,
                "updated_at": "2026-12-15T00:00:00Z",
                "scope": "global",
                "receiver_fingerprint": fp,
                "buckets": [
                    {
                        "key": "global",
                        "eviction_epoch": 0,
                        "sealed_chunks": ["[12-15 09:00] 历史含密钥 sk-proj-supersecret987654321 尾部"],
                        "active_entries": [
                            "[12-15 09:01] 正常条目",
                            "[12-15 09:02] 活动含密 sk-proj-supersecret987654321",
                        ],
                    }
                ],
            }
            hist_path.write_text(json.dumps(pre_data, ensure_ascii=False), encoding="utf-8")
            s_red = GeneralHistoryStore(cfg, tz=_UTC8)
            p_red = GeneralHistoryPersistence(env=env)
            self.assertTrue(
                p_red.startup_after_lock(
                    enabled=True,
                    persist_mode="always",
                    store=s_red,
                    receiver_fingerprint=fp,
                    redact_fn=redact_fn,
                )
            )
            disk_after = json.loads(hist_path.read_text(encoding="utf-8"))
            self.assertNotIn("sk-proj-supersecret987654321", json.dumps(disk_after))
            self.assertNotIn("[REDACTED]", json.dumps(disk_after))
            self.assertEqual(disk_after["buckets"][0]["active_entries"], ["[12-15 09:01] 正常条目"])
            self.assertEqual(disk_after["buckets"][0]["sealed_chunks"], [])
            self.assertEqual(disk_after["buckets"][0]["eviction_epoch"], 1)
            self.assertNotIn("[REDACTED]", "\n".join(s_red.snapshot()))

            # DirectorySyncError still marks saved; generic OSError marks dirty for retry on close
            s_red.append("新内容A", process="Notes", ts=_ts(2026, 12, 15, 10, 0))
            with mock.patch(
                "agent_voice_input.general_history_store._os_compat.atomic_write_private_bytes",
                side_effect=_zerokit_atomic_io.DirectorySyncError(errno.EIO, "fsync failed"),
            ):
                self.assertTrue(p_red.save_snapshot(s_red, receiver_fingerprint=fp, generation=0))

            s_red.append("新内容B", process="Notes", ts=_ts(2026, 12, 15, 10, 1))
            with mock.patch(
                "agent_voice_input.general_history_store._os_compat.atomic_write_private_bytes",
                side_effect=OSError(errno.ENOSPC, "disk full"),
            ):
                self.assertFalse(p_red.save_snapshot(s_red, receiver_fingerprint=fp, generation=0))
            # On close, dirty state is retried and succeeds!
            self.assertTrue(
                p_red.flush_on_close(s_red, persist_mode="always", receiver_fingerprint=fp, close_generation=1)
            )
            self.assertIn("新内容B", hist_path.read_text(encoding="utf-8"))
            p_red.close_and_release()

            # Generation guard prevents stale write & delayed delete from clobbering newer snapshot
            s_g = GeneralHistoryStore(cfg, tz=_UTC8)
            p_g = GeneralHistoryPersistence(env=env)
            self.assertTrue(
                p_g.startup_after_lock(enabled=True, persist_mode="always", store=s_g, receiver_fingerprint=fp)
            )
            s_g.append("gen1-entry", process="Notes", ts=_ts(2026, 12, 15, 11, 0))
            self.assertTrue(p_g.save_snapshot(s_g, receiver_fingerprint=fp, generation=1))
            # Stale gen 0 write rejected
            self.assertFalse(p_g.save_snapshot(s_g, receiver_fingerprint=fp, generation=0))
            # Delayed delete for gen 1 does NOT delete gen 1's already-written file
            self.assertFalse(p_g.delete_snapshot(min_generation=1))
            self.assertTrue(hist_path.exists())
            # Delete for gen 2 DOES remove gen 1's file
            self.assertTrue(p_g.delete_snapshot(min_generation=2))
            self.assertFalse(hist_path.exists())
            p_g.close_and_release()

            # Symlink general/ dir degrades to in-memory
            real_elsewhere = Path(td) / "elsewhere"
            real_elsewhere.mkdir()
            for child in list(gen_dir.iterdir()):
                child.unlink()
            gen_dir.rmdir()
            os.symlink(real_elsewhere, gen_dir)
            with self.assertRaises(ConfigError):
                _inspect_existing_general_dir(app_home, expected_uid=os.getuid())
            p_bad_dir = GeneralHistoryPersistence(env=env)
            self.assertFalse(
                p_bad_dir.startup_after_lock(
                    enabled=True, persist_mode="always", store=GeneralHistoryStore(cfg), receiver_fingerprint=fp
                )
            )

    def test_load_redacts_before_max_chars_trim_and_drops_secret_sealed_chunks(self) -> None:
        fp = compute_receiver_fingerprint(provider="deepseek")
        # Shrink max_chars to 32 so slicing an overlong Bearer entry would cut off "Bearer "
        cfg_small = GeneralHistoryConfig(enabled=True, scope="global", max_chars=32, chunk_chars=32)
        redact_fn = lambda text: redact_secrets(text, {})

        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "home"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
            gen_dir = app_home / "general"
            gen_dir.mkdir(parents=True, mode=0o700)
            hist_path = gen_dir / HISTORY_FILENAME

            bearer_entry = (
                "[12-15 09:00] Authorization: Bearer opaque_secret_token_tail_1234567890abcdef"
            )
            secret_sealed = "[12-15 08:50] Authorization: Bearer sealed_secret_token_9876543210"
            payload = {
                "schema_version": 1,
                "updated_at": "2026-12-15T00:00:00Z",
                "scope": "global",
                "receiver_fingerprint": fp,
                "buckets": [
                    {
                        "key": "global",
                        "eviction_epoch": 0,
                        "sealed_chunks": [secret_sealed],
                        "active_entries": [bearer_entry],
                    }
                ],
            }
            hist_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

            s = GeneralHistoryStore(cfg_small, tz=_UTC8)
            p = GeneralHistoryPersistence(env=env)
            self.assertTrue(
                p.startup_after_lock(
                    enabled=True,
                    persist_mode="always",
                    store=s,
                    receiver_fingerprint=fp,
                    redact_fn=redact_fn,
                )
            )
            # Both raw untrimmed entries were dropped whole before max_chars slicing -> empty store & file deleted!
            self.assertTrue(s.is_empty())
            self.assertEqual(s.snapshot(), ())
            self.assertFalse(hist_path.exists())
            p.close_and_release()

    def test_corrupted_deep_nesting_lone_surrogates_and_linear_active_trim(self) -> None:
        fp = compute_receiver_fingerprint(provider="deepseek")
        cfg = GeneralHistoryConfig(enabled=True, scope="global", max_chars=200, chunk_chars=100)

        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "home"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
            gen_dir = app_home / "general"
            gen_dir.mkdir(parents=True, mode=0o700)
            hist_path = gen_dir / HISTORY_FILENAME

            # 1. Deeply nested JSON triggers RecursionError -> fail-open discard & cold start
            depth = sys.getrecursionlimit() + 500
            hist_path.write_bytes((b"[" * depth) + (b"]" * depth))
            s_rec = GeneralHistoryStore(cfg, tz=_UTC8)
            p_rec = GeneralHistoryPersistence(env=env)
            self.assertTrue(
                p_rec.startup_after_lock(
                    enabled=True, persist_mode="always", store=s_rec, receiver_fingerprint=fp
                )
            )
            self.assertTrue(s_rec.is_empty())
            self.assertFalse(hist_path.exists())
            p_rec.close_and_release()

            # 2. Snapshot containing lone UTF-16 surrogate (\ud800) -> rejected before import & discarded
            for field_name, bucket_obj in (
                ("active", '{"key":"global","eviction_epoch":0,"sealed_chunks":[],"active_entries":["bad\\ud800entry"]}'),
                ("sealed", '{"key":"global","eviction_epoch":0,"sealed_chunks":["bad\\udfffchunk"],"active_entries":[]}'),
                ("key", '{"key":"proc:\\ud800","eviction_epoch":0,"sealed_chunks":[],"active_entries":["ok"]}'),
            ):
                use_cfg = GeneralHistoryConfig(
                    enabled=True, scope=("app" if field_name == "key" else "global")
                )
                raw_json = (
                    f'{{"schema_version":1,"scope":"{use_cfg.scope}",'
                    f'"receiver_fingerprint":"{fp}","buckets":[{bucket_obj}]}}'
                ).encode("utf-8")
                hist_path.write_bytes(raw_json)
                s_sur = GeneralHistoryStore(use_cfg, tz=_UTC8)
                p_sur = GeneralHistoryPersistence(env=env)
                self.assertTrue(
                    p_sur.startup_after_lock(
                        enabled=True, persist_mode="always", store=s_sur, receiver_fingerprint=fp
                    ),
                    field_name,
                )
                self.assertTrue(s_sur.is_empty(), field_name)
                self.assertFalse(hist_path.exists(), field_name)
                p_sur.close_and_release()

            # 3. Linear trim of large active_entries list (no O(N^2) pop(0))
            s_lin = GeneralHistoryStore(
                GeneralHistoryConfig(enabled=True, scope="global", max_chars=25, chunk_chars=25),
                tz=_UTC8,
            )
            many_entries = [f"e{i:05d}" for i in range(10000)]  # each len 6; sep len 2 -> 3 entries = 22 chars
            t0 = time.monotonic()
            ok_lin = s_lin.import_state(
                {
                    "scope": "global",
                    "buckets": [
                        {
                            "key": "global",
                            "eviction_epoch": 0,
                            "sealed_chunks": [],
                            "active_entries": many_entries,
                        }
                    ],
                }
            )
            elapsed = time.monotonic() - t0
            self.assertTrue(ok_lin)
            self.assertLess(elapsed, 2.0)
            exp_lin = s_lin.export_state()["buckets"][0]["active_entries"]
            self.assertEqual(exp_lin, ["e09997", "e09998", "e09999"])
            self.assertEqual(s_lin.snapshot(), ("e09997\n\ne09998\n\ne09999",))

    def test_json_loads_recursion_error_mock_fail_open_and_cleanup(self) -> None:
        fp = compute_receiver_fingerprint(provider="deepseek")
        cfg = GeneralHistoryConfig(enabled=True, scope="global", max_chars=200, chunk_chars=100)

        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "home"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
            gen_dir = app_home / "general"
            gen_dir.mkdir(parents=True, mode=0o700)
            hist_path = gen_dir / HISTORY_FILENAME
            hist_path.write_text('{"schema_version": 1, "scope": "global"}', encoding="utf-8")

            logs: list[str] = []
            s = GeneralHistoryStore(cfg, tz=_UTC8)
            p = GeneralHistoryPersistence(env=env, log_fn=logs.append)
            with mock.patch(
                "agent_voice_input.general_history_store.json.loads",
                side_effect=RecursionError("maximum recursion depth exceeded"),
            ):
                self.assertTrue(
                    p.startup_after_lock(
                        enabled=True,
                        persist_mode="always",
                        store=s,
                        receiver_fingerprint=fp,
                    )
                )
            self.assertTrue(s.is_empty())
            self.assertFalse(hist_path.exists())
            self.assertTrue(any("corrupted_json" in line for line in logs))
            p.close_and_release()

    def test_transient_read_error_degrades_to_read_only_and_preserves_disk_snapshot(self) -> None:
        fp = compute_receiver_fingerprint(provider="deepseek")
        cfg = GeneralHistoryConfig(enabled=True, scope="global", max_chars=2000, chunk_chars=500)

        for persist_mode in ("on_exit", "always"):
            for err_status in ("open_error", "read_error"):
                with self.subTest(persist=persist_mode, status=err_status), tempfile.TemporaryDirectory() as td:
                    app_home = Path(td) / "home"
                    env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
                    gen_dir = app_home / "general"
                    gen_dir.mkdir(parents=True, mode=0o700)
                    hist_path = gen_dir / HISTORY_FILENAME
                    orig_payload = {
                        "schema_version": 1,
                        "updated_at": "2026-12-15T00:00:00Z",
                        "scope": "global",
                        "receiver_fingerprint": fp,
                        "buckets": [
                            {
                                "key": "global",
                                "eviction_epoch": 0,
                                "sealed_chunks": [],
                                "active_entries": ["[12-15 09:00] 珍贵原快照不可误删"],
                            }
                        ],
                    }
                    orig_bytes = json.dumps(orig_payload, ensure_ascii=False).encode("utf-8")
                    hist_path.write_bytes(orig_bytes)

                    s = GeneralHistoryStore(cfg, tz=_UTC8)
                    p = GeneralHistoryPersistence(env=env)
                    with mock.patch(
                        "agent_voice_input.general_history_store._read_snapshot_bytes",
                        return_value=(None, err_status),
                    ):
                        self.assertTrue(
                            p.startup_after_lock(
                                enabled=True,
                                persist_mode=persist_mode,
                                store=s,
                                receiver_fingerprint=fp,
                            )
                        )
                    self.assertTrue(p.read_only_protected)
                    self.assertTrue(s.is_empty())
                    # Even if new entries are appended or delete/save/close flush runs, original disk file stays intact!
                    s.append("本轮内存新条目", process="Notes", ts=_ts(2026, 12, 15, 10, 0))
                    self.assertFalse(p.save_snapshot(s, receiver_fingerprint=fp, generation=0))
                    self.assertFalse(p.delete_snapshot(min_generation=1))
                    self.assertFalse(
                        p.flush_on_close(
                            s,
                            persist_mode=persist_mode,
                            receiver_fingerprint=fp,
                            close_generation=2,
                        )
                    )
                    p.close_and_release()
                    self.assertTrue(hist_path.is_file())
                    self.assertEqual(hist_path.read_bytes(), orig_bytes)


class TestDaemonPersistenceLifecycleAndOAuthIsolation(unittest.TestCase):
    def _make_daemon(
        self,
        td_path: Path,
        cfg: Config,
        *,
        env: dict[str, str],
        rt_name: str = "rt",
        asr: BaseAsrProvider | None = None,
        refiner: BaseRefiner | None = None,
        platform: _MinimalFakePlatform | None = None,
    ) -> VoiceInputDaemon:
        rt = td_path / rt_name
        return VoiceInputDaemon(
            cfg,
            env=env,
            runtime_dir=rt,
            platform=platform or _MinimalFakePlatform(),
            asr_provider=asr or _RecordingAsr("草稿"),
            refiner=refiner,
            tracker=SessionTracker(home_dir=td_path, runtime_dir=rt, env=env),
        )

    def test_lock_after_load_second_instance_cannot_steal_or_delete_snapshot(self) -> None:
        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="chat")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-test-valid-key"}
            hist_path = td_path / ".agent-voice-input" / "general" / HISTORY_FILENAME

            cfg_on_exit = Config(
                refiner=RefinerConfig(
                    provider="deepseek",
                    general_history=GeneralHistoryConfig(enabled=True, persist="on_exit"),
                )
            )
            # Instance 1 acquires lock, commits utterance, closes -> writes history.json
            d1 = self._make_daemon(
                td_path,
                cfg_on_exit,
                env=env,
                asr=_RecordingAsr("首轮口述"),
                refiner=_SpyRefiner(out_text="首轮终稿"),
            )
            d1.acquire_lock()
            d1._startup_general_history_after_lock()
            _run_daemon_utterance(d1, wav_bytes, seq_id=1, win=win)
            self.assertFalse(hist_path.exists())  # on_exit: zero disk footprint while running
            d1.close()
            self.assertTrue(hist_path.is_file())

            # Construct second instance WITHOUT acquiring lock -> __init__ and close MUST NOT delete history.json
            d_unowned = self._make_daemon(
                td_path,
                cfg_on_exit,
                env=env,
                asr=_RecordingAsr("未持锁"),
                refiner=_SpyRefiner(out_text="未持锁"),
            )
            self.assertTrue(hist_path.is_file())
            d_unowned.close()
            self.assertTrue(hist_path.is_file())

            # Instance 2 acquires lock -> loads history.json and immediately unlinks it
            ref2 = _SpyRefiner(out_text="次轮终稿")
            d2 = self._make_daemon(
                td_path,
                cfg_on_exit,
                env=env,
                asr=_RecordingAsr("次轮口述"),
                refiner=ref2,
            )
            d2.acquire_lock()
            d2._startup_general_history_after_lock()
            self.assertFalse(hist_path.exists())  # deleted right after load
            # Instance 3 fails acquire_lock -> must not disturb d2
            d3 = self._make_daemon(
                td_path,
                cfg_on_exit,
                env=env,
                refiner=_SpyRefiner(),
            )
            with self.assertRaises(RuntimeError):
                d3.acquire_lock()
            d3.close()

            _run_daemon_utterance(d2, wav_bytes, seq_id=1, win=win)
            self.assertIn("首轮终稿", ref2.calls[0]["general_history"][0])
            # Simulate urgent SIGTERM: close() MUST STILL flush history.json before releasing lock!
            d2.request_urgent_shutdown()
            d2.close()
            self.assertTrue(hist_path.is_file())
            saved = json.loads(hist_path.read_text(encoding="utf-8"))
            self.assertIn("次轮终稿", saved["buckets"][0]["active_entries"][-1])

    def test_always_mode_writes_per_commit_and_close_order_precedes_archive_and_platform(self) -> None:
        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="Notes", bundle_id="com.apple.Notes", title="t")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-test-valid-key"}
            hist_path = td_path / ".agent-voice-input" / "general" / HISTORY_FILENAME

            cfg_always = Config(
                refiner=RefinerConfig(
                    provider="deepseek",
                    general_history=GeneralHistoryConfig(enabled=True, persist="always"),
                )
            )
            order: list[str] = []

            class _OrderPlatform(_MinimalFakePlatform):
                def close(self, deadline=None) -> None:
                    order.append("platform_close")
                    super().close(deadline=deadline)

            d = self._make_daemon(
                td_path,
                cfg_always,
                env=env,
                asr=_RecordingAsr("实时落盘草稿"),
                refiner=_SpyRefiner(out_text="实时落盘终稿"),
                platform=_OrderPlatform(),
            )
            d.acquire_lock()
            d._startup_general_history_after_lock()
            _run_daemon_utterance(d, wav_bytes, seq_id=1, win=win)
            # In always mode, history.json is written immediately inside commit gate
            self.assertTrue(hist_path.is_file())
            self.assertIn("实时落盘终稿", hist_path.read_text(encoding="utf-8"))

            orig_flush = d._flush_general_history_on_close
            orig_wait = d.wait_pending_archives

            def _wrapped_flush() -> None:
                order.append("history_flush")
                orig_flush()

            def _wrapped_wait(*a, **kw) -> None:
                order.append("wait_archives")
                orig_wait(*a, **kw)

            d._flush_general_history_on_close = _wrapped_flush  # type: ignore[method-assign]
            d.wait_pending_archives = _wrapped_wait  # type: ignore[method-assign]
            d.close()
            self.assertEqual(order[:3], ["history_flush", "wait_archives", "platform_close"])

    def test_sighup_registration_and_respects_sig_ign(self) -> None:
        if not hasattr(signal, "SIGHUP"):
            self.skipTest("SIGHUP not available on this platform")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-test-valid-key"}
            hist_path = td_path / ".agent-voice-input" / "general" / HISTORY_FILENAME
            cfg = Config(
                refiner=RefinerConfig(
                    provider="deepseek",
                    general_history=GeneralHistoryConfig(enabled=True, persist="on_exit"),
                )
            )

            # 1. When SIGHUP is SIG_DFL, serve_forever registers a handler and SIGHUP triggers graceful close flush
            prev = signal.signal(signal.SIGHUP, signal.SIG_DFL)
            try:
                d = self._make_daemon(td_path, cfg, env=env, refiner=_SpyRefiner())
                assert d.general_history is not None
                d.general_history.append("挂起信号前保存", process="Notes", ts=_ts(2026, 12, 15, 10, 0))
                started = threading.Event()

                def _start_listener(_cb, stop_evt=None) -> None:
                    started.set()
                    os.kill(os.getpid(), signal.SIGHUP)

                d.platform.start_event_listener = _start_listener  # type: ignore[method-assign]
                d.serve_forever()
                self.assertTrue(started.is_set())
                self.assertTrue(hist_path.is_file())
                self.assertIn("挂起信号前保存", hist_path.read_text(encoding="utf-8"))
                self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_DFL)
            finally:
                signal.signal(signal.SIGHUP, prev)

            # 2. When SIGHUP is inherited SIG_IGN, serve_forever must NOT overwrite SIG_IGN
            prev2 = signal.signal(signal.SIGHUP, signal.SIG_IGN)
            try:
                seen_hup: list[object] = []
                d2 = self._make_daemon(td_path, cfg, env=env, rt_name="rt2", refiner=_SpyRefiner())

                def _start_and_stop(_cb, stop_evt=None) -> None:
                    seen_hup.append(signal.getsignal(signal.SIGHUP))
                    d2._stop_evt.set()

                d2.platform.start_event_listener = _start_and_stop  # type: ignore[method-assign]
                d2.serve_forever()
                self.assertEqual(seen_hup, [signal.SIG_IGN])
                self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            finally:
                signal.signal(signal.SIGHUP, prev2)

    def test_all_modes_skip_secret_entries_before_memory_and_disk(self) -> None:
        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="chat")
        for persist_mode in ("off", "on_exit", "always"):
            with self.subTest(persist=persist_mode), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-unit-00000000"}
                hist_path = td_path / ".agent-voice-input" / "general" / HISTORY_FILENAME
                cfg = Config(
                    refiner=RefinerConfig(
                        provider="deepseek",
                        general_history=GeneralHistoryConfig(enabled=True, persist=persist_mode),
                    )
                )
                pasted: list[str] = []
                plat = _MinimalFakePlatform(
                    deliver_fn=lambda txt, _kw: (
                        pasted.append(txt),
                        PasteOutcome(True, True, "ok", "WeChat", True),
                    )[1]
                )
                d = self._make_daemon(
                    td_path,
                    cfg,
                    env=env,
                    asr=_RecordingAsr("把密钥发过去"),
                    refiner=_SpyRefiner(out_text="密钥是 sk-unit-00000000 别泄漏"),
                    platform=plat,
                )
                d.acquire_lock()
                d._startup_general_history_after_lock()
                _run_daemon_utterance(d, wav_bytes, seq_id=1, win=win)
                # Delivery still succeeded for the user
                self.assertEqual(len(pasted), 1)
                # Entire entry skipped from memory (no [REDACTED] placeholder!)
                assert d.general_history is not None
                self.assertTrue(d.general_history.is_empty())
                d.close()
                self.assertFalse(hist_path.exists())

    def test_oauth_hot_reload_account_switch_isolates_inflight_task_and_deletes_disk_snapshot(self) -> None:
        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="Notes", bundle_id="com.apple.Notes", title="t")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            app_home = td_path / ".agent-voice-input"
            auth_dir = app_home / "auth"
            hist_path = app_home / "general" / HISTORY_FILENAME
            _write_oauth_store(auth_dir, profile="default", account_sub="sub-account-A")

            env = {"HOME": str(td_path)}
            cfg = Config(
                refiner=RefinerConfig(
                    provider="chatgpt",
                    general_history=GeneralHistoryConfig(enabled=True, persist="always"),
                )
            )

            refine_entered = threading.Event()
            release_refine = threading.Event()
            created_refiners: list[BaseRefiner] = []

            class _BlockingAccountRefiner(BaseRefiner):
                provider_name = "chatgpt"
                _supports_oauth_account_pin = True

                def __init__(self, label: str, *, block: bool = False) -> None:
                    self.label = label
                    self.block = block
                    self.calls: list[dict] = []

                def refine(self, asr_input, **kw) -> RefinerResult:
                    self.calls.append(dict(kw))
                    if self.block:
                        refine_entered.set()
                        release_refine.wait(timeout=5.0)
                    txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                    return RefinerResult(text=f"{self.label}:{txt}", provider="chatgpt", model="gpt-6-luna", latency_ms=1)

            def _fake_create_refiner(*_a, **_kw):
                idx = len(created_refiners)
                r = _BlockingAccountRefiner(f"acct{idx}", block=(idx == 0))
                created_refiners.append(r)
                return r

            with mock.patch("agent_voice_input.daemon.create_refiner", side_effect=_fake_create_refiner):
                d = self._make_daemon(
                    td_path,
                    cfg,
                    env=env,
                    asr=_RecordingAsr("旧账号在途口述"),
                    refiner=None,
                )
                d.acquire_lock()
                d._startup_general_history_after_lock()
                assert d.general_history is not None
                store_a = d.general_history
                store_a.append("账号A已有历史", process="Notes", ts=_ts(2026, 12, 15, 9, 0))
                d._on_general_history_committed(store_a, d._general_history_gen)
                self.assertTrue(hist_path.is_file())

                # 1. Same-account token rotation preserves store_a & disk snapshot
                _write_oauth_store(
                    auth_dir,
                    profile="default",
                    account_sub="sub-account-A",
                    access_token="tok-a-rotated-999",
                )
                # Ensure mtime/size changes for stat_signature
                os.utime(auth_dir / "chatgpt.json", (time.time() + 2, time.time() + 2))
                self.assertFalse(d._maybe_hot_reload_oauth_refiner())
                self.assertIs(d.general_history, store_a)
                self.assertTrue(hist_path.is_file())

                # 2. Start an utterance under account A; block inside refine while switching to account B
                worker_err: list[BaseException] = []

                def _run_a() -> None:
                    try:
                        _run_daemon_utterance(d, wav_bytes, seq_id=1, win=win)
                    except BaseException as exc:
                        worker_err.append(exc)

                th_a = threading.Thread(target=_run_a, daemon=True)
                th_a.start()
                self.assertTrue(refine_entered.wait(timeout=5.0))
                # Verify first-request received account A's pinned_profile & expected_account_sub!
                first_call = created_refiners[0].calls[0]  # type: ignore[attr-defined]
                self.assertEqual(first_call.get("pinned_profile"), "default")
                self.assertEqual(first_call.get("expected_account_sub"), "sub-account-A")

                # Switch OAuth store to account B while task A is in flight!
                _write_oauth_store(
                    auth_dir,
                    profile="work",
                    account_sub="sub-account-B",
                    access_token="tok-b-123456",
                )
                os.utime(auth_dir / "chatgpt.json", (time.time() + 5, time.time() + 5))
                self.assertTrue(d._maybe_hot_reload_oauth_refiner())

                # store_a is frozen, d.general_history is a brand-new empty store, and old disk snapshot deleted!
                self.assertTrue(store_a.frozen)
                self.assertIsNot(d.general_history, store_a)
                self.assertTrue(d.general_history.is_empty())
                self.assertFalse(hist_path.exists())

                # Unblock in-flight task A -> it must NOT write back into account B's store or disk!
                release_refine.set()
                th_a.join(timeout=5.0)
                self.assertEqual(worker_err, [])
                self.assertTrue(d.general_history.is_empty())
                self.assertFalse(hist_path.exists())
                d.close()

    def test_auto_provider_single_resolution_and_drift_blocks_old_history_reuse(self) -> None:
        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="Notes", bundle_id="com.apple.Notes", title="t")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            app_home = td_path / ".agent-voice-input"
            auth_dir = app_home / "auth"
            gen_dir = app_home / "general"
            gen_dir.mkdir(parents=True, mode=0o700)
            hist_path = gen_dir / HISTORY_FILENAME

            # Pre-seed DeepSeek disk snapshot while OAuth is initially absent
            fp_ds = compute_receiver_fingerprint(provider="deepseek")
            hist_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "updated_at": "2026-12-15T00:00:00Z",
                        "scope": "global",
                        "receiver_fingerprint": fp_ds,
                        "buckets": [
                            {
                                "key": "global",
                                "eviction_epoch": 0,
                                "sealed_chunks": [],
                                "active_entries": ["[12-15 09:00] DeepSeek绝密旧历史"],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-ds-valid-key"}
            cfg = Config(
                refiner=RefinerConfig(
                    provider="auto",
                    general_history=GeneralHistoryConfig(enabled=True, persist="always"),
                )
            )

            # 1. Startup race: OAuth logs in RIGHT BETWEEN initial decision and create_refiner()!
            from agent_voice_input.refiner import create_refiner as _real_create_refiner

            seen_resolved_providers: list[str | None] = []
            created_chatgpt_calls: list[dict] = []

            class _SpyChatGptRefiner(BaseRefiner):
                provider_name = "chatgpt"
                _supports_oauth_account_pin = True

                def refine(self, asr_input, **kw) -> RefinerResult:
                    created_chatgpt_calls.append(dict(kw))
                    txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                    return RefinerResult(text=f"cgpt:{txt}", provider="chatgpt", model="gpt-6-luna", latency_ms=1)

            def _racy_create_refiner(*a, **kw):
                seen_resolved_providers.append(kw.get("resolved_provider"))
                if len(seen_resolved_providers) == 1:
                    # Simulate user logging into ChatGPT OAuth mid-startup!
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-new-user")
                    return _real_create_refiner(*a, **kw)
                return _SpyChatGptRefiner()

            with mock.patch("agent_voice_input.daemon.create_refiner", side_effect=_racy_create_refiner):
                d = self._make_daemon(
                    td_path,
                    cfg,
                    env=env,
                    asr=_RecordingAsr("首句口述"),
                    refiner=None,
                )
                # Startup drift (logged_out -> logged_in) MUST NOT publish stale paid deepseek refiner:
                # daemon re-resolved once and converged directly to ChatGPT.
                self.assertEqual(seen_resolved_providers, ["deepseek", "chatgpt"])
                self.assertEqual(d.refiner.provider_name, "chatgpt")
                self.assertEqual(d.resolved_refiner_provider, "chatgpt")
                self.assertEqual(
                    d._general_history_fingerprint,
                    compute_receiver_fingerprint(
                        provider="chatgpt",
                        oauth_profile="default",
                        oauth_account_sub="sub-new-user",
                    ),
                )
                d.acquire_lock()
                d._startup_general_history_after_lock()
                assert d.general_history is not None
                # Old DeepSeek disk snapshot is discarded on fingerprint mismatch; never reused!
                self.assertTrue(d.general_history.is_empty())
                self.assertFalse(hist_path.exists())

                _run_daemon_utterance(d, wav_bytes, seq_id=1, win=win)
                self.assertEqual(len(created_chatgpt_calls), 1)
                self.assertEqual(created_chatgpt_calls[0].get("general_history", ()), ())
                self.assertEqual(created_chatgpt_calls[0].get("expected_account_sub"), "sub-new-user")
                d.close()

            # 1b. Startup persistent drift (both attempts drift) -> fail-closed _UnavailableRefiner
            os.unlink(auth_dir / STORE_FILENAME)
            hist_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "updated_at": "2026-12-15T00:00:00Z",
                        "scope": "global",
                        "receiver_fingerprint": fp_ds,
                        "buckets": [
                            {
                                "key": "global",
                                "eviction_epoch": 0,
                                "sealed_chunks": [],
                                "active_entries": ["[12-15 09:00] DeepSeek绝密旧历史2"],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            init_drift_calls = [0]

            def _persistent_drift_startup_create(*a, **kw):
                init_drift_calls[0] += 1
                if init_drift_calls[0] == 1:
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-init-1")
                    return _real_create_refiner(*a, **kw)
                if init_drift_calls[0] == 2:
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-init-2")
                    return _SpyChatGptRefiner()
                return _SpyChatGptRefiner()

            with mock.patch(
                "agent_voice_input.daemon.create_refiner",
                side_effect=_persistent_drift_startup_create,
            ):
                d_unavail = self._make_daemon(
                    td_path,
                    cfg,
                    env=env,
                    rt_name="rt1b",
                    asr=_RecordingAsr("持续漂移首句"),
                    refiner=None,
                )
                self.assertIsInstance(d_unavail.refiner, _UnavailableRefiner)
                self.assertFalse(d_unavail.active_pipeline["refiner"]["ready"])
                self.assertIs(d_unavail._oauth_stat_sig, _OAUTH_SIG_NEEDS_CONVERGE)
                self.assertEqual(d_unavail._general_history_fingerprint, "")
                d_unavail.acquire_lock()
                d_unavail._startup_general_history_after_lock()
                assert d_unavail.general_history is not None
                self.assertTrue(d_unavail.general_history.is_empty())
                self.assertFalse(hist_path.exists())
                # Once OAuth settles, next hot-reload converges cleanly to sub-init-2
                self.assertTrue(d_unavail._maybe_hot_reload_oauth_refiner())
                self.assertIsInstance(d_unavail.refiner, _SpyChatGptRefiner)
                self.assertEqual(d_unavail.resolved_refiner_provider, "chatgpt")
                d_unavail.close()

            # 2. Hot-reload race: OAuth switches A -> B -> C during create_refiner() -> re-resolves to C & clears A history!
            _write_oauth_store(auth_dir, profile="default", account_sub="sub-acct-A")
            reload_calls = [0]

            def _racy_reload_create(*_a, **_kw):
                reload_calls[0] += 1
                if reload_calls[0] == 2:
                    # Switch to C during hot-reload construction of B!
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-acct-C")
                return _SpyChatGptRefiner()

            with mock.patch("agent_voice_input.daemon.create_refiner", side_effect=_racy_reload_create):
                d2 = self._make_daemon(td_path, cfg, env=env, rt_name="rt2", refiner=None)
                d2.acquire_lock()
                d2._startup_general_history_after_lock()
                assert d2.general_history is not None
                store_before = d2.general_history
                store_before.append("账号A私有历史", process="Notes", ts=_ts(2026, 12, 15, 9, 0))
                d2._on_general_history_committed(store_before, d2._general_history_gen)
                self.assertTrue(hist_path.is_file())

                _write_oauth_store(auth_dir, profile="default", account_sub="sub-acct-B")
                os.utime(auth_dir / STORE_FILENAME, (time.time() + 10, time.time() + 10))
                self.assertTrue(d2._maybe_hot_reload_oauth_refiner())
                self.assertEqual(reload_calls[0], 3)
                self.assertTrue(store_before.frozen)
                self.assertIsNot(d2.general_history, store_before)
                self.assertTrue(d2.general_history.is_empty())
                self.assertEqual(
                    d2._general_history_fingerprint,
                    compute_receiver_fingerprint(
                        provider="chatgpt",
                        oauth_profile="default",
                        oauth_account_sub="sub-acct-C",
                    ),
                )
                self.assertFalse(hist_path.exists())
                d2.close()

    def test_auto_hot_reload_logout_relogin_race_never_publishes_paid_refiner(self) -> None:
        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="Notes", bundle_id="com.apple.Notes", title="t")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            app_home = td_path / ".agent-voice-input"
            auth_dir = app_home / "auth"
            hist_path = app_home / "general" / HISTORY_FILENAME
            env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-unit-0000"}
            cfg = Config(
                refiner=RefinerConfig(
                    provider="auto",
                    general_history=GeneralHistoryConfig(enabled=True, persist="always"),
                )
            )

            class _TrackedPaidDeepSeekRefiner(BaseRefiner):
                provider_name = "deepseek"

                def __init__(self) -> None:
                    self.calls: list[dict] = []
                    self.closed = False

                def refine(self, asr_input, **kw) -> RefinerResult:
                    self.calls.append(dict(kw))
                    txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                    return RefinerResult(text=f"paid:{txt}", provider="deepseek", model="deepseek-chat", latency_ms=1)

                def close(self) -> None:
                    self.closed = True

            class _TrackedChatGptRefiner(BaseRefiner):
                provider_name = "chatgpt"
                _supports_oauth_account_pin = True

                def __init__(self) -> None:
                    self.calls: list[dict] = []
                    self.closed = False

                def refine(self, asr_input, **kw) -> RefinerResult:
                    self.calls.append(dict(kw))
                    txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                    return RefinerResult(text=f"cgpt:{txt}", provider="chatgpt", model="gpt-6-luna", latency_ms=1)

                def close(self) -> None:
                    self.closed = True

            # Subcase A: logged_out -> relogin during deepseek build -> re-resolves to ChatGPT, 0 paid calls
            _write_oauth_store(auth_dir, profile="default", account_sub="sub-A")
            paid_instances_a: list[_TrackedPaidDeepSeekRefiner] = []
            cgpt_instances_a: list[_TrackedChatGptRefiner] = []

            def _create_subcase_a(*_a, **kw):
                prov = kw.get("resolved_provider")
                if prov == "deepseek":
                    # User re-logs into ChatGPT mid-reload while deepseek is being built!
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-B")
                    r = _TrackedPaidDeepSeekRefiner()
                    paid_instances_a.append(r)
                    return r
                r = _TrackedChatGptRefiner()
                cgpt_instances_a.append(r)
                return r

            with mock.patch("agent_voice_input.daemon.create_refiner", side_effect=_create_subcase_a):
                d = self._make_daemon(
                    td_path,
                    cfg,
                    env=env,
                    rt_name="rt_a",
                    asr=_RecordingAsr("登出重登竞态口述"),
                    refiner=None,
                )
                d.acquire_lock()
                d._startup_general_history_after_lock()
                assert d.general_history is not None
                d.general_history.append("账号A旧历史", process="Notes", ts=_ts(2026, 12, 15, 9, 0))
                d._on_general_history_committed(d.general_history, d._general_history_gen)
                self.assertTrue(hist_path.is_file())

                # Simulate logout (delete auth file) right before utterance runs
                os.unlink(auth_dir / STORE_FILENAME)
                _run_daemon_utterance(d, wav_bytes, seq_id=1, win=win)

                # Paid DeepSeek refiner MUST have been closed and NEVER called!
                self.assertEqual(len(paid_instances_a), 1)
                self.assertTrue(paid_instances_a[0].closed)
                self.assertEqual(paid_instances_a[0].calls, [])
                # Utterance went to re-resolved ChatGPT (sub-B) with clean history!
                self.assertEqual(d.resolved_refiner_provider, "chatgpt")
                self.assertEqual(len(cgpt_instances_a[-1].calls), 1)
                self.assertEqual(cgpt_instances_a[-1].calls[0].get("general_history", ()), ())
                self.assertEqual(cgpt_instances_a[-1].calls[0].get("expected_account_sub"), "sub-B")
                d.close()

            # Subcase B: logged_out -> relogin -> still drifting on retry -> fail-closed _UnavailableRefiner
            _write_oauth_store(auth_dir, profile="default", account_sub="sub-A")
            paid_instances_b: list[_TrackedPaidDeepSeekRefiner] = []
            cgpt_instances_b: list[_TrackedChatGptRefiner] = []
            drift_phase = [0]

            def _create_subcase_b(*_a, **kw):
                prov = kw.get("resolved_provider")
                if prov == "deepseek":
                    drift_phase[0] = 1
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-B")
                    r = _TrackedPaidDeepSeekRefiner()
                    paid_instances_b.append(r)
                    return r
                r = _TrackedChatGptRefiner()
                cgpt_instances_b.append(r)
                if drift_phase[0] == 1:
                    # Still drifting on retry attempt!
                    drift_phase[0] = 2
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-C")
                return r

            pasted_b: list[str] = []
            with mock.patch("agent_voice_input.daemon.create_refiner", side_effect=_create_subcase_b):
                d2 = self._make_daemon(
                    td_path,
                    cfg,
                    env=env,
                    rt_name="rt_b",
                    asr=_RecordingAsr("持续抖动回退原稿"),
                    refiner=None,
                    platform=_MinimalFakePlatform(
                        deliver_fn=lambda txt, _kw: (
                            pasted_b.append(txt),
                            PasteOutcome(True, True, "ok", "Notes", True),
                        )[1]
                    ),
                )
                d2.acquire_lock()
                d2._startup_general_history_after_lock()
                assert d2.general_history is not None
                store_a = d2.general_history
                store_a.append("账号A私有历史", process="Notes", ts=_ts(2026, 12, 15, 9, 0))
                d2._on_general_history_committed(store_a, d2._general_history_gen)
                self.assertTrue(hist_path.is_file())

                os.unlink(auth_dir / STORE_FILENAME)
                _run_daemon_utterance(d2, wav_bytes, seq_id=1, win=win)

                # 0 requests to paid DeepSeek, 0 requests to unstable ChatGPT; fell back to ASR draft!
                self.assertEqual(len(paid_instances_b), 1)
                self.assertTrue(paid_instances_b[0].closed)
                self.assertEqual(paid_instances_b[0].calls, [])
                self.assertEqual(len(cgpt_instances_b), 2)
                self.assertTrue(cgpt_instances_b[1].closed)
                self.assertEqual(cgpt_instances_b[1].calls, [])
                self.assertIsInstance(d2.refiner, _UnavailableRefiner)
                self.assertFalse(d2.active_pipeline["refiner"]["ready"])
                self.assertIs(d2._oauth_stat_sig, _OAUTH_SIG_NEEDS_CONVERGE)
                self.assertEqual(d2._general_history_fingerprint, "")
                self.assertEqual(d2.last_result.get("refiner_fallback"), "asr_draft")
                self.assertEqual(pasted_b, ["持续抖动回退原稿"])
                self.assertTrue(store_a.frozen)
                self.assertTrue(d2.general_history.is_empty())
                self.assertFalse(hist_path.exists())

                # Next utterance after OAuth settles converges automatically to ChatGPT (sub-C)
                _run_daemon_utterance(d2, wav_bytes, seq_id=2, win=win)
                self.assertEqual(d2.resolved_refiner_provider, "chatgpt")
                self.assertIsInstance(d2.refiner, _TrackedChatGptRefiner)
                self.assertEqual(len(cgpt_instances_b[-1].calls), 1)
                self.assertEqual(cgpt_instances_b[-1].calls[0].get("general_history", ()), ())
                self.assertEqual(cgpt_instances_b[-1].calls[0].get("expected_account_sub"), "sub-C")
                d2.close()

    def test_startup_drift_to_config_conflict_falls_back_to_unavailable_refiner_without_crash(
        self,
    ) -> None:
        from agent_voice_input.refiner import create_refiner as _real_create_refiner

        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="Notes", bundle_id="com.apple.Notes", title="t")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            app_home = td_path / ".agent-voice-input"
            auth_dir = app_home / "auth"
            env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-unit-0000"}
            cfg = Config(
                refiner=RefinerConfig(
                    provider="auto",
                    api="chat-completions",
                    general_history=GeneralHistoryConfig(enabled=True, persist="always"),
                )
            )

            calls = [0]

            def _drift_to_conflict_create(*a, **kw):
                calls[0] += 1
                if calls[0] == 1:
                    # OAuth transitions from logged-out to logged-in mid-startup -> triggers retry
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-conflict")
                return _real_create_refiner(*a, **kw)

            pasted: list[str] = []
            with mock.patch(
                "agent_voice_input.daemon.create_refiner",
                side_effect=_drift_to_conflict_create,
            ):
                d = self._make_daemon(
                    td_path,
                    cfg,
                    env=env,
                    rt_name="rt_conflict",
                    asr=_RecordingAsr("启动冲突回退原稿"),
                    refiner=None,
                    platform=_MinimalFakePlatform(
                        deliver_fn=lambda txt, _kw: (
                            pasted.append(txt),
                            PasteOutcome(True, True, "ok", "Notes", True),
                        )[1]
                    ),
                )
            try:
                self.assertEqual(calls[0], 2)
                self.assertIsInstance(d.refiner, _UnavailableRefiner)
                self.assertEqual(d.resolved_refiner_provider, "chatgpt")
                self.assertEqual(d.refiner.status_category, "config_conflict")
                self.assertFalse(d.active_pipeline["refiner"]["ready"])
                self.assertEqual(d.active_pipeline["refiner"]["status_category"], "config_conflict")
                self.assertEqual(d.active_pipeline["refiner"]["auth_status"], "config_conflict")
                self.assertIn("chat-completions", d.active_pipeline["refiner"]["reason"])
                self.assertIs(d._oauth_stat_sig, _OAUTH_SIG_NEEDS_CONVERGE)

                _run_daemon_utterance(d, wav_bytes, seq_id=1, win=win)
                self.assertEqual(d.last_result.get("refiner_fallback"), "asr_draft")
                self.assertEqual(pasted, ["启动冲突回退原稿"])

                # Deleting the conflicting OAuth store recovers cleanly back to DeepSeek
                os.unlink(auth_dir / STORE_FILENAME)
                self.assertTrue(d._maybe_hot_reload_oauth_refiner())
                self.assertEqual(d.resolved_refiner_provider, "deepseek")
                self.assertNotIsInstance(d.refiner, _UnavailableRefiner)
                self.assertTrue(d.active_pipeline["refiner"]["ready"])
                self.assertIsNone(d._oauth_stat_sig)
                self.assertFalse(d._maybe_hot_reload_oauth_refiner())
            finally:
                d.close()

    def test_persistent_drift_then_oauth_file_absent_recovers_to_deepseek(self) -> None:
        from agent_voice_input.refiner import create_refiner as _real_create_refiner

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            app_home = td_path / ".agent-voice-input"
            auth_dir = app_home / "auth"
            env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-unit-0000"}
            cfg = Config(
                refiner=RefinerConfig(
                    provider="auto",
                    general_history=GeneralHistoryConfig(enabled=True, persist="always"),
                )
            )

            # Case 1: Hot-reload persistent drift ending with auth file absent -> next reload recovers to DeepSeek
            _write_oauth_store(auth_dir, profile="default", account_sub="sub-A")
            reload_phase = [0]

            def _hot_reload_drift_to_absent(*a, **kw):
                reload_phase[0] += 1
                if reload_phase[0] == 2:
                    # Attempt 0 after unlink sees absent -> builds deepseek, meanwhile OAuth briefly reappears
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-B")
                elif reload_phase[0] == 3:
                    # Attempt 1 sees sub-B -> builds chatgpt, meanwhile OAuth is deleted again!
                    os.unlink(auth_dir / STORE_FILENAME)
                return _real_create_refiner(*a, **kw)

            with mock.patch(
                "agent_voice_input.daemon.create_refiner",
                side_effect=_hot_reload_drift_to_absent,
            ):
                d = self._make_daemon(td_path, cfg, env=env, rt_name="rt_hr_absent", refiner=None)
                try:
                    self.assertEqual(d.resolved_refiner_provider, "chatgpt")
                    os.unlink(auth_dir / STORE_FILENAME)
                    self.assertTrue(d._maybe_hot_reload_oauth_refiner())
                    self.assertIsInstance(d.refiner, _UnavailableRefiner)
                    self.assertFalse((auth_dir / STORE_FILENAME).exists())
                    self.assertIs(d._oauth_stat_sig, _OAUTH_SIG_NEEDS_CONVERGE)

                    # Auth file is now stably absent (stat_signature() == None); must NOT short-circuit!
                    self.assertTrue(d._maybe_hot_reload_oauth_refiner())
                    self.assertEqual(d.resolved_refiner_provider, "deepseek")
                    self.assertNotIsInstance(d.refiner, _UnavailableRefiner)
                    self.assertTrue(d.active_pipeline["refiner"]["ready"])
                    self.assertIsNone(d._oauth_stat_sig)
                    # Subsequent check while still absent short-circuits cleanly
                    self.assertFalse(d._maybe_hot_reload_oauth_refiner())
                finally:
                    d.close()

            # Case 2: Startup persistent drift ending with auth file absent -> next reload recovers to DeepSeek
            startup_phase = [0]

            def _startup_drift_to_absent(*a, **kw):
                startup_phase[0] += 1
                if startup_phase[0] == 1:
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-S1")
                elif startup_phase[0] == 2:
                    os.unlink(auth_dir / STORE_FILENAME)
                return _real_create_refiner(*a, **kw)

            with mock.patch(
                "agent_voice_input.daemon.create_refiner",
                side_effect=_startup_drift_to_absent,
            ):
                d_start = self._make_daemon(
                    td_path, cfg, env=env, rt_name="rt_start_absent", refiner=None
                )
                try:
                    self.assertIsInstance(d_start.refiner, _UnavailableRefiner)
                    self.assertFalse((auth_dir / STORE_FILENAME).exists())
                    self.assertIs(d_start._oauth_stat_sig, _OAUTH_SIG_NEEDS_CONVERGE)

                    self.assertTrue(d_start._maybe_hot_reload_oauth_refiner())
                    self.assertEqual(d_start.resolved_refiner_provider, "deepseek")
                    self.assertNotIsInstance(d_start.refiner, _UnavailableRefiner)
                    self.assertTrue(d_start.active_pipeline["refiner"]["ready"])
                    self.assertIsNone(d_start._oauth_stat_sig)
                    self.assertFalse(d_start._maybe_hot_reload_oauth_refiner())
                finally:
                    d_start.close()

    def test_disabled_history_skips_fingerprint_and_malformed_base_url_does_not_crash_startup(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-test-valid-key"}
            bad_url = "https://[::1/v1"

            # 1. general_history.enabled=False skips compute_receiver_fingerprint completely
            cfg_off = Config(
                refiner=RefinerConfig(
                    provider="deepseek",
                    base_url=bad_url,
                    general_history=GeneralHistoryConfig(enabled=False),
                )
            )
            with mock.patch(
                "agent_voice_input.daemon.compute_receiver_fingerprint",
                side_effect=AssertionError("must not be called when general_history is disabled"),
            ) as mock_fp:
                d_off = self._make_daemon(
                    td_path,
                    cfg_off,
                    env=env,
                    rt_name="rt_off",
                    refiner=_SpyRefiner(out_text="ok"),
                )
                self.assertEqual(d_off._general_history_fingerprint, "")
                mock_fp.assert_not_called()
                d_off.close()

            # 2. Even with general_history.enabled=True, malformed base_url returns "" without ValueError
            cfg_on = Config(
                refiner=RefinerConfig(
                    provider="deepseek",
                    base_url=bad_url,
                    general_history=GeneralHistoryConfig(enabled=True),
                )
            )
            d_on = self._make_daemon(
                td_path,
                cfg_on,
                env=env,
                rt_name="rt_on",
                refiner=_SpyRefiner(out_text="ok"),
            )
            self.assertEqual(d_on._general_history_fingerprint, "")
            d_on.close()

    def test_empty_bucket_first_request_pins_oauth_account_and_blocks_cross_account_write(self) -> None:
        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="Notes", bundle_id="com.apple.Notes", title="t")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            app_home = td_path / ".agent-voice-input"
            auth_dir = app_home / "auth"
            hist_path = app_home / "general" / HISTORY_FILENAME
            _write_oauth_store(auth_dir, profile="default", account_sub="sub-acct-A")

            env = {"HOME": str(td_path)}
            cfg = Config(
                refiner=RefinerConfig(
                    provider="chatgpt",
                    general_history=GeneralHistoryConfig(enabled=True, persist="always"),
                )
            )
            http_calls: list[object] = []

            def _tx(req):
                http_calls.append(req)
                return HttpResponse(status=200, headers={}, body=b"")

            real_ref = OpenAIResponsesRefiner(
                cfg,
                provider_name="chatgpt",
                auth_dir=auth_dir,
                env=env,
                transport=_tx,
            )

            # Switch OAuth store to Account B inside ASR (after daemon pinned Account A context, while bucket is EMPTY!)
            class _SwitchAccountInAsr(_RecordingAsr):
                def transcribe(self, wav_bytes_in, context=None, is_cancelled=None, cancel_token=None):
                    _write_oauth_store(auth_dir, profile="default", account_sub="sub-acct-B")
                    return super().transcribe(wav_bytes_in, context, is_cancelled, cancel_token)

            with mock.patch("agent_voice_input.daemon.create_refiner", return_value=real_ref):
                d = self._make_daemon(
                    td_path,
                    cfg,
                    env=env,
                    asr=_SwitchAccountInAsr("空桶首轮口述"),
                    refiner=None,
                )
                d.acquire_lock()
                d._startup_general_history_after_lock()
                assert d.general_history is not None
                self.assertTrue(d.general_history.is_empty())

                _run_daemon_utterance(d, wav_bytes, seq_id=1, win=win)
                # Empty-bucket first request still pinned expected_account_sub="sub-acct-A" ->
                # OpenAIResponsesRefiner failed closed (0 HTTP calls, fallback to asr_draft) and
                # NEVER wrote Account B output into Account A's bucket or disk snapshot!
                self.assertEqual(http_calls, [])
                self.assertTrue(d.general_history.is_empty())
                self.assertFalse(hist_path.exists())
                d.close()

    def test_committed_last_utterance_during_shutdown_is_recorded_and_flushed(self) -> None:
        wav_bytes = _make_speech_wav()
        win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="chat")
        for persist_mode in ("on_exit", "always"):
            with self.subTest(persist=persist_mode), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                env = {"HOME": str(td_path), "DEEPSEEK_API_KEY": "sk-test-valid-key"}
                hist_path = td_path / ".agent-voice-input" / "general" / HISTORY_FILENAME
                cfg = Config(
                    refiner=RefinerConfig(
                        provider="deepseek",
                        general_history=GeneralHistoryConfig(enabled=True, persist=persist_mode),
                    )
                )

                pasted_committed = threading.Event()
                allow_deliver_return = threading.Event()

                def _deliver_then_pause(txt: str, kw: dict) -> PasteOutcome:
                    # before_commit() has ALREADY succeeded inside _MinimalFakePlatform.deliver_text!
                    # Signal test thread to invoke daemon.close() (setting _stop_evt) RIGHT NOW!
                    pasted_committed.set()
                    allow_deliver_return.wait(timeout=5.0)
                    # Verify is_cancelled() does NOT retroactively cancel an already-committed delivery!
                    ic = kw.get("is_cancelled")
                    self.assertFalse(bool(ic and ic()))
                    return PasteOutcome(True, True, "ok", "WeChat", True)

                d = self._make_daemon(
                    td_path,
                    cfg,
                    env=env,
                    asr=_RecordingAsr("关机前最后一句"),
                    refiner=_SpyRefiner(out_text="关机前已贴末句终稿"),
                    platform=_MinimalFakePlatform(deliver_fn=_deliver_then_pause),
                )
                d.acquire_lock()
                d._startup_general_history_after_lock()

                utt_done = threading.Event()
                utt_err: list[BaseException] = []

                def _run_utt() -> None:
                    try:
                        _run_daemon_utterance(d, wav_bytes, seq_id=1, win=win)
                    except BaseException as exc:
                        utt_err.append(exc)
                    finally:
                        utt_done.set()

                th_u = threading.Thread(target=_run_utt, daemon=True)
                th_u.start()
                self.assertTrue(pasted_committed.wait(timeout=5.0))

                # Trigger daemon.close() while the already-committed delivery is finishing!
                close_th = threading.Thread(target=d.close, daemon=True)
                close_th.start()
                # Wait until _initiate_shutdown() has set _stop_evt
                self.assertTrue(d._stop_evt.wait(timeout=5.0))
                # Now let delivery return and commit history before close() freezes & flushes
                allow_deliver_return.set()

                close_th.join(timeout=5.0)
                th_u.join(timeout=5.0)
                self.assertFalse(close_th.is_alive())
                self.assertTrue(utt_done.is_set())
                self.assertEqual(utt_err, [])

                # The last confirmed pasted utterance MUST be persisted to history.json!
                self.assertTrue(hist_path.is_file())
                saved = json.loads(hist_path.read_text(encoding="utf-8"))
                self.assertIn("关机前已贴末句终稿", saved["buckets"][0]["active_entries"][-1])


class TestRefinerResponsesOAuthAccountPinRegression(unittest.TestCase):
    def test_first_request_account_mismatch_fails_closed_without_http_send(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_dir = Path(td) / "auth"
            _write_oauth_store(auth_dir, profile="default", account_sub="sub-B")
            cfg = Config(
                refiner=RefinerConfig(
                    provider="chatgpt",
                    general_history=GeneralHistoryConfig(enabled=True),
                )
            )
            http_calls: list[object] = []

            def _tx(req):
                http_calls.append(req)
                return HttpResponse(status=200, headers={}, body=b"")

            ref = OpenAIResponsesRefiner(
                cfg,
                provider_name="chatgpt",
                auth_dir=auth_dir,
                env={"HOME": td},
                transport=_tx,
            )
            res = ref.refine(
                AsrResult("hello", "fake", "m", 1),
                mode="general",
                general_history=("[12-15 09:00] 账号A私密口述",),
                pinned_profile="default",
                expected_account_sub="sub-A",
            )
            self.assertEqual(res.used_fallback, "asr_draft")
            self.assertEqual(http_calls, [])

    def test_oauth_transient_fallback_passes_expected_account_sub(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_dir = Path(td) / "auth"
            _write_oauth_store(auth_dir, profile="default", account_sub="sub-A")
            cfg = Config(
                refiner=RefinerConfig(
                    provider="chatgpt",
                    general_history=GeneralHistoryConfig(enabled=True),
                )
            )
            ref = OpenAIResponsesRefiner(
                cfg,
                provider_name="chatgpt",
                auth_dir=auth_dir,
                env={"HOME": td},
            )
            seen_calls: list[dict] = []

            def _fake_get_access_token(_auth_dir, **kw):
                seen_calls.append(dict(kw))
                if len(seen_calls) == 1:
                    raise OAuthTransientError("temporary refresh outage")
                # Return a mismatched sub to verify both kw propagation AND post-check guard
                return AccessTokenResult(
                    access_token="tok-wrong",
                    expires_at=time.time() + 300.0,
                    profile="default",
                    account_sub="sub-B",
                    refreshed=False,
                )

            with (
                mock.patch("agent_voice_input.refiner_responses.get_access_token", side_effect=_fake_get_access_token),
                mock.patch.object(ref, "_note_proactive_refresh_transient_failure", return_value=True),
            ):
                with self.assertRaises(OAuthAuthRequiredError) as ctx:
                    ref._resolve_endpoint_and_auth(
                        pinned_profile="default",
                        expected_account_sub="sub-A",
                    )
            self.assertEqual(ctx.exception.code, "account_switched")
            self.assertEqual(len(seen_calls), 2)
            self.assertEqual(seen_calls[0].get("expected_account_sub"), "sub-A")
            self.assertEqual(seen_calls[1].get("refresh_leeway_sec"), 0)
            self.assertEqual(seen_calls[1].get("expected_account_sub"), "sub-A")


if __name__ == "__main__":
    unittest.main()
