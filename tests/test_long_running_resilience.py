"""Offline tests for v0.11.0 long-running sleep/wake resilience and overhead bounds."""
from __future__ import annotations

import base64
import errno
import http.client
import http.server
import io
import json
import os
from pathlib import Path
import select
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input.config import Config, RemoteConfig, RemoteHostConfig  # noqa: E402
from agent_voice_input.daemon import (  # noqa: E402
    VoiceInputDaemon,
    rotate_daemon_log_if_needed,
)
from agent_voice_input.diagnose import read_redacted_log_tail  # noqa: E402
from agent_voice_input.http_transport import (  # noqa: E402
    CancelToken,
    HttpRequest,
    HttpTransportError,
    _BoundedDnsResolver,
    _KEEPALIVE_POOL,
    _KeepAlivePool,
    _SplitTimeoutHTTPConnection,
    _SplitTimeoutHTTPSConnection,
    _is_idle_socket_stale,
    _normalize_proxy_fingerprint,
    _parse_http_proxy_route,
    _redact_proxy_error_text,
    _resolve_system_proxy_key,
    classify_transport_error,
    classify_transport_reason,
    evict_all_keepalive_connections,
    sanitize_transport_exception_text,
    urllib_http_transport,
)
from agent_voice_input.platform_common import ForegroundWindow  # noqa: E402
from agent_voice_input.platform_macos import read_mac_shim_source  # noqa: E402
from agent_voice_input.platform_wsl import list_win_shim_sources, read_win_shim_source  # noqa: E402
from agent_voice_input.refiner_core import BaseRefiner, RefinerResult  # noqa: E402
from agent_voice_input.refiner_responses import (  # noqa: E402
    OpenAIResponsesRefiner,
    _InstanceKeepAlivePool,
    _ResponsesAuthTarget,
)
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.workspace_ctx import SessionMatch  # noqa: E402


def _make_paired_conn(host: str = "127.0.0.1", port: int = 8080) -> tuple[_SplitTimeoutHTTPConnection, socket.socket]:
    client_sock, peer_sock = socket.socketpair()
    conn = _SplitTimeoutHTTPConnection(host, port, timeout=5.0)
    conn.sock = client_sock
    conn._cur_sock = client_sock
    return conn, peer_sock


class KeepAlivePoolAndBoundedDnsTests(unittest.TestCase):
    def tearDown(self) -> None:
        _KEEPALIVE_POOL.evict_all()

    def test_keepalive_pool_dual_clock_sleep_drift_and_clock_rollback_eviction(self) -> None:
        clocks = {"mono": 100.0, "wall": 1_700_000_000.0}
        pool = _KeepAlivePool(
            max_per_origin=3,
            idle_timeout_sec=45.0,
            sleep_drift_sec=15.0,
            mono_fn=lambda: clocks["mono"],
            wall_fn=lambda: clocks["wall"],
        )

        c1, p1 = _make_paired_conn()
        try:
            pool.release("http", "127.0.0.1", 8080, c1, proxy_key="")

            # Normal 10s progression (wall_age == mono_age == 10s < 45s): reuses socket
            clocks["mono"] += 10.0
            clocks["wall"] += 10.0
            got, reused = pool.acquire("http", "127.0.0.1", 8080, 5.0, proxy_key="")
            self.assertTrue(reused)
            self.assertIs(got, c1)
            pool.release("http", "127.0.0.1", 8080, got, proxy_key="")

            # Simulate OS sleep: monotonic barely advances (+1s) while wall clock jumps (+20s -> drift 19s > 15s)
            clocks["mono"] += 1.0
            clocks["wall"] += 20.0
            got2, reused2 = pool.acquire("http", "127.0.0.1", 8080, 5.0, proxy_key="")
            self.assertFalse(reused2)
            self.assertIsNot(got2, c1)
            self.assertIsNone(c1.sock)
            got2.close()
        finally:
            c1.close()
            p1.close()

        # Simulate large wall-clock rollback (-20s < -15s): evicts stale connection
        c2, p2 = _make_paired_conn()
        try:
            pool.release("http", "127.0.0.1", 8080, c2, proxy_key="")
            clocks["mono"] += 1.0
            clocks["wall"] -= 20.0
            got3, reused3 = pool.acquire("http", "127.0.0.1", 8080, 5.0, proxy_key="")
            self.assertFalse(reused3)
            self.assertIsNone(c2.sock)
            got3.close()
        finally:
            c2.close()
            p2.close()

        # Bidirectional drift: mono +30s while wall only +10s (wall rolled back 20s -> wall_age=+10s, |drift|=20s > 15s)
        c2b, p2b = _make_paired_conn()
        try:
            pool.release("http", "127.0.0.1", 8080, c2b, proxy_key="")
            clocks["mono"] += 30.0
            clocks["wall"] += 10.0
            got3b, reused3b = pool.acquire("http", "127.0.0.1", 8080, 5.0, proxy_key="")
            self.assertFalse(reused3b)
            self.assertIsNone(c2b.sock)
            got3b.close()
        finally:
            c2b.close()
            p2b.close()

        # Simulate normal monotonic TTL expiration (> 45s)
        c3, p3 = _make_paired_conn()
        try:
            pool.release("http", "127.0.0.1", 8080, c3, proxy_key="")
            clocks["mono"] += 46.0
            clocks["wall"] += 46.0
            got4, reused4 = pool.acquire("http", "127.0.0.1", 8080, 5.0, proxy_key="")
            self.assertFalse(reused4)
            self.assertIsNone(c3.sock)
            got4.close()
        finally:
            c3.close()
            p3.close()

    def test_keepalive_pool_zero_ms_select_probe_drops_eof_and_dirty_sockets(self) -> None:
        pool = _KeepAlivePool(max_per_origin=3, idle_timeout_sec=45.0)

        # 1) Peer closes connection (FIN/EOF) while idle -> 0ms select detects readable and drops it
        c_eof, p_eof = _make_paired_conn()
        try:
            pool.release("http", "127.0.0.1", 9000, c_eof, proxy_key="")
            p_eof.close()
            got, reused = pool.acquire("http", "127.0.0.1", 9000, 5.0, proxy_key="")
            self.assertFalse(reused)
            self.assertIsNone(c_eof.sock)
            got.close()
        finally:
            c_eof.close()
            p_eof.close()

        # 2) Stack has [clean_older, dirty_newer] -> drops dirty_newer and seamlessly reuses clean_older
        c_clean, p_clean = _make_paired_conn()
        c_dirty, p_dirty = _make_paired_conn()
        try:
            pool.release("http", "127.0.0.1", 9000, c_clean, proxy_key="")
            pool.release("http", "127.0.0.1", 9000, c_dirty, proxy_key="")
            p_dirty.sendall(b"HTTP/1.1 408 Request Timeout\r\n\r\n")
            got2, reused2 = pool.acquire("http", "127.0.0.1", 9000, 5.0, proxy_key="")
            self.assertTrue(reused2)
            self.assertIs(got2, c_clean)
            self.assertIsNone(c_dirty.sock)
        finally:
            c_clean.close()
            p_clean.close()
            c_dirty.close()
            p_dirty.close()

        # 3) Dirty socket passed to release() is rejected and closed immediately
        c_bad_rel, p_bad_rel = _make_paired_conn()
        try:
            p_bad_rel.sendall(b"stray")
            pool.release("http", "127.0.0.1", 9000, c_bad_rel, proxy_key="")
            self.assertIsNone(c_bad_rel.sock)
            self.assertEqual(pool.evict_all(), 0)
        finally:
            c_bad_rel.close()
            p_bad_rel.close()

        # 4) SSLSocket.pending() > 0 or negative fileno is immediately detected as stale
        class _PendingSsl:
            def pending(self) -> int:
                return 4

        class _ClosedFdSock:
            def fileno(self) -> int:
                return -1

        self.assertTrue(_is_idle_socket_stale(None))
        self.assertTrue(_is_idle_socket_stale(_PendingSsl()))
        self.assertTrue(_is_idle_socket_stale(_ClosedFdSock()))

    def test_keepalive_pool_proxy_key_isolation_and_inflight_proxy_switch(self) -> None:
        pool = _KeepAlivePool(max_per_origin=3, idle_timeout_sec=45.0)
        c_direct, p_direct = _make_paired_conn("api.example.com", 443)
        c_proxy_a, p_proxy_a = _make_paired_conn("api.example.com", 443)
        try:
            pool.release("https", "api.example.com", 443, c_direct, proxy_key="")
            pool.release(
                "https", "api.example.com", 443, c_proxy_a, proxy_key="http://proxy-a.corp:8080"
            )

            # Request for proxy-b must NOT reuse direct or proxy-a sockets
            got_b, reused_b = pool.acquire(
                "https", "api.example.com", 443, 5.0, proxy_key="http://proxy-b.corp:8080"
            )
            self.assertFalse(reused_b)
            got_b.close()

            # Request for proxy-a reuses c_proxy_a, and direct reuses c_direct
            got_a, reused_a = pool.acquire(
                "https", "api.example.com", 443, 5.0, proxy_key="http://proxy-a.corp:8080"
            )
            self.assertTrue(reused_a)
            self.assertIs(got_a, c_proxy_a)

            # In-flight proxy change: acquired under proxy-a, released after proxy switched to proxy-b -> dropped!
            pool.release(
                "https", "api.example.com", 443, got_a, proxy_key="http://proxy-b.corp:8080"
            )
            self.assertIsNone(got_a.sock)

            got_d, reused_d = pool.acquire("https", "api.example.com", 443, 5.0, proxy_key="")
            self.assertTrue(reused_d)
            self.assertIs(got_d, c_direct)
        finally:
            c_direct.close()
            p_direct.close()
            c_proxy_a.close()
            p_proxy_a.close()
            pool.evict_all()

        # Verify _InstanceKeepAlivePool proxy_key reflects dynamic HTTPS_PROXY/NO_PROXY without leaking credentials
        dyn_env = {"HTTPS_PROXY": "http://alice:super_secret_pw@proxy1.local:8080"}
        inst_pool = _InstanceKeepAlivePool(dyn_env, explicit_env=True)
        k1 = inst_pool._resolve_proxy_key("https", "api.openai.com", 443)
        self.assertIn("proxy1.local:8080", k1)
        self.assertNotIn("super_secret_pw", k1)
        dyn_env["HTTPS_PROXY"] = "http://alice:other_secret_pw@proxy1.local:8080"
        k2 = inst_pool._resolve_proxy_key("https", "api.openai.com", 443)
        self.assertNotEqual(k1, k2)
        dyn_env["NO_PROXY"] = "api.openai.com"
        self.assertEqual(inst_pool._resolve_proxy_key("https", "api.openai.com", 443), "")

    def test_keepalive_proxy_key_and_release_never_call_blocking_proxy_bypass_or_gethostbyname(self) -> None:
        # 1) Pure local NO_PROXY matching (CIDR, suffix, host:port) never touches proxy_bypass or gethostbyname
        with (
            mock.patch.dict(
                os.environ,
                {
                    "HTTPS_PROXY": "http://proxy.corp:8080",
                    "NO_PROXY": "127.0.0.0/8,.internal.corp,*.aliyuncs.com,*.port.local:8443,*.,localhost:8443",
                },
                clear=False,
            ),
            mock.patch(
                "urllib.request.getproxies",
                return_value={"https": "http://proxy.corp:8080"},
            ),
            mock.patch(
                "urllib.request.proxy_bypass",
                side_effect=AssertionError("blocking urllib.request.proxy_bypass must not be called"),
            ),
            mock.patch(
                "socket.gethostbyname",
                side_effect=AssertionError("blocking socket.gethostbyname must not be called"),
            ),
        ):
            # Ensure a host-provided lowercase no_proxy cannot shadow the uppercase NO_PROXY under test.
            # On Windows os.environ is case-insensitive so popping "no_proxy" would also remove "NO_PROXY".
            if os.name != "nt":
                os.environ.pop("no_proxy", None)
            self.assertEqual(_resolve_system_proxy_key("https", "127.0.0.1", 443), "")
            self.assertEqual(_resolve_system_proxy_key("https", "api.internal.corp", 443), "")
            self.assertEqual(_resolve_system_proxy_key("https", "dashscope.aliyuncs.com", 443), "")
            self.assertEqual(_resolve_system_proxy_key("https", "aliyuncs.com", 443), "")
            self.assertIn("proxy.corp:8080", _resolve_system_proxy_key("https", "evilaliyuncs.com", 443))
            self.assertEqual(_resolve_system_proxy_key("https", "svc.port.local", 8443), "")
            self.assertIn("proxy.corp:8080", _resolve_system_proxy_key("https", "svc.port.local", 443))
            self.assertEqual(_resolve_system_proxy_key("https", "localhost", 8443), "")
            self.assertIn("proxy.corp:8080", _resolve_system_proxy_key("https", "localhost", 443))
            self.assertIn("proxy.corp:8080", _resolve_system_proxy_key("https", "api.openai.com", 443))

        # 1b) Lowercase no_proxy strictly overrides uppercase NO_PROXY (aligned with CPython urllib)
        with (
            mock.patch.dict(
                os.environ,
                {
                    "NO_PROXY": "*",
                    "no_proxy": "only-lower.local",
                },
                clear=False,
            ),
            mock.patch("urllib.request.getproxies", return_value={"https": "http://proxy.corp:8080"}),
        ):
            self.assertEqual(_resolve_system_proxy_key("https", "only-lower.local", 443), "")
            self.assertIn("proxy.corp:8080", _resolve_system_proxy_key("https", "api.openai.com", 443))

        with (
            mock.patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": ""}, clear=False),
            mock.patch("urllib.request.getproxies", return_value={"https": "http://proxy.corp:8080"}),
        ):
            self.assertIn("proxy.corp:8080", _resolve_system_proxy_key("https", "api.openai.com", 443))

        # 2) Full keepalive loopback request AND proxied request never call blocking proxy_bypass / gethostbyname
        proxied_paths: list[str] = []

        class _OkHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                proxied_paths.append(self.path)
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        th.start()
        try:
            loopback_no_proxy_env = {
                "HTTP_PROXY": "",
                "http_proxy": "",
                "HTTPS_PROXY": "",
                "https_proxy": "",
                "ALL_PROXY": "",
                "all_proxy": "",
                "NO_PROXY": "127.0.0.1,localhost,::1",
                "no_proxy": "127.0.0.1,localhost,::1",
            }
            with (
                mock.patch.dict(os.environ, loopback_no_proxy_env, clear=False),
                mock.patch(
                    "urllib.request.proxy_bypass",
                    side_effect=AssertionError("blocking proxy_bypass called during keepalive request"),
                ),
                mock.patch(
                    "socket.gethostbyname",
                    side_effect=AssertionError("blocking gethostbyname called during keepalive request"),
                ),
            ):
                resp = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{port}/ping",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
            self.assertEqual(resp.status, 200)

            # Real proxied request through keep-alive proxy route (never calls blocking proxy_bypass / gethostbyname)
            proxied_paths.clear()
            with (
                mock.patch.dict(os.environ, {"no_proxy": "", "NO_PROXY": ""}, clear=False),
                mock.patch("urllib.request.getproxies", return_value={"http": f"http://127.0.0.1:{port}"}),
                mock.patch(
                    "urllib.request.proxy_bypass",
                    side_effect=AssertionError("blocking proxy_bypass called during proxied request"),
                ),
                mock.patch(
                    "socket.gethostbyname",
                    side_effect=AssertionError("blocking gethostbyname called during proxied request"),
                ),
            ):
                resp_p = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{port}/via-proxy",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
            self.assertEqual(resp_p.status, 200)
            self.assertTrue(any(p.startswith("http://127.0.0.1:") for p in proxied_paths))
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)
            _KEEPALIVE_POOL.evict_all()

    def test_keepalive_pool_evict_all_invalidates_inflight_lease_and_concurrent_stress(self) -> None:
        pool = _KeepAlivePool(max_per_origin=4, idle_timeout_sec=45.0)
        c1, p1 = _make_paired_conn()
        try:
            pool.release("http", "127.0.0.1", 8081, c1, proxy_key="")
            leased, reused = pool.acquire("http", "127.0.0.1", 8081, 5.0, proxy_key="")
            self.assertTrue(reused)
            self.assertIs(leased, c1)

            # Power resume triggers evict_all() while leased is in flight
            pool.evict_all()

            # Returning the pre-eviction lease must close and reject it
            pool.release("http", "127.0.0.1", 8081, leased, proxy_key="")
            self.assertIsNone(leased.sock)
            self.assertEqual(pool.evict_all(), 0)
        finally:
            c1.close()
            p1.close()

        # Concurrent acquire / release / evict_all stress with real socketpairs
        errors: list[BaseException] = []
        peers: list[socket.socket] = []
        peers_lock = threading.Lock()
        stop_evt = threading.Event()

        def _worker(tid: int) -> None:
            try:
                for i in range(40):
                    conn, reused = pool.acquire("http", "127.0.0.1", 8082, 2.0, proxy_key="")
                    if not reused:
                        cs, ps = socket.socketpair()
                        conn.sock = cs
                        conn._cur_sock = cs
                        with peers_lock:
                            peers.append(ps)
                    if (tid + i) % 7 == 0:
                        conn.abort_inflight()
                    pool.release("http", "127.0.0.1", 8082, conn, proxy_key="")
            except BaseException as exc:
                errors.append(exc)

        def _evictor() -> None:
            try:
                while not stop_evt.is_set():
                    pool.evict_all()
                    time.sleep(0.002)
            except BaseException as exc:
                errors.append(exc)

        ev_th = threading.Thread(target=_evictor, daemon=True)
        workers = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        ev_th.start()
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=10.0)
        stop_evt.set()
        ev_th.join(timeout=2.0)
        pool.evict_all()
        for ps in peers:
            ps.close()
        self.assertEqual(errors, [])

    def test_bounded_dns_cancel_token_interrupts_hung_getaddrinfo_immediately(self) -> None:
        dns_started = threading.Event()
        dns_release = threading.Event()

        def _hung_getaddrinfo(*_args: object, **_kwargs: object) -> list[object]:
            dns_started.set()
            dns_release.wait(timeout=10.0)
            return []

        tok = CancelToken()
        t0 = time.monotonic()

        def _cancel_soon() -> None:
            if dns_started.wait(timeout=5.0):
                tok.cancel("user_cancelled")

        canceller = threading.Thread(target=_cancel_soon, daemon=True)
        canceller.start()
        try:
            with (
                mock.patch("agent_voice_input.http_transport._should_use_system_proxy", return_value=False),
                mock.patch("socket.getaddrinfo", side_effect=_hung_getaddrinfo),
            ):
                req = HttpRequest(
                    url="https://hung-dns.example.invalid/v1/test",
                    method="GET",
                    headers={},
                    body=b"",
                    timeout_sec=8.0,
                    connect_timeout_sec=8.0,
                    cancel_token=tok,
                )
                with self.assertRaises(HttpTransportError) as ctx:
                    urllib_http_transport(req)
            elapsed = time.monotonic() - t0
            self.assertEqual(ctx.exception.retry_kind, "never")
            self.assertIn("cancelled", str(ctx.exception).lower())
            self.assertFalse(dns_release.is_set())
            self.assertLess(elapsed, 4.0, f"DNS cancel took too long: {elapsed:.3f}s")
        finally:
            dns_release.set()
            canceller.join(timeout=5.0)

    def test_bounded_dns_timeout_and_max_inflight_worker_cap(self) -> None:
        resolver = _BoundedDnsResolver(max_inflight=2)
        gate = threading.Event()
        lock = threading.Lock()
        active = 0
        peak = 0
        calls = 0

        def _slow_dns(host: str, port: int, *_rest: object) -> list[tuple[object, ...]]:
            nonlocal active, peak, calls
            with lock:
                calls += 1
                active += 1
                peak = max(peak, active)
            try:
                gate.wait(timeout=10.0)
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
            finally:
                with lock:
                    active -= 1

        try:
            # 4 consecutive hung DNS lookups that time out quickly: at most 2 workers may ever run concurrently!
            for _ in range(4):
                with self.assertRaises(TimeoutError):
                    resolver.resolve(
                        "slow.example.invalid",
                        443,
                        deadline=time.monotonic() + 0.05,
                        resolver_fn=_slow_dns,
                    )
            self.assertLessEqual(peak, 2)
            self.assertEqual(calls, 2)
        finally:
            gate.set()

        # Once stuck workers drain, slots recover cleanly and subsequent lookups succeed
        deadline_wait = time.monotonic() + 2.0
        while time.monotonic() < deadline_wait:
            with lock:
                if active == 0:
                    break
            time.sleep(0.01)

        out = resolver.resolve(
            "ok.example.invalid",
            443,
            deadline=time.monotonic() + 1.0,
            resolver_fn=lambda host, port, *_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))],
        )
        self.assertEqual(len(out), 1)


def _recv_http_message(
    sock: socket.socket, stop_evt: threading.Event
) -> tuple[str, dict[str, str], bytes, list[tuple[str, str]]] | None:
    """Read one HTTP/1.x request head + Content-Length body from a persistent loopback socket."""
    buf = b""
    sock.settimeout(0.05)
    while b"\r\n\r\n" not in buf:
        if stop_evt.is_set():
            return None
        try:
            chunk = sock.recv(4096)
        except TimeoutError:
            continue
        except OSError:
            return None
        if not chunk:
            return None
        buf += chunk
    head_bytes, rest = buf.split(b"\r\n\r\n", 1)
    lines = head_bytes.decode("iso-8859-1").split("\r\n")
    req_line = lines[0]
    hdrs: dict[str, str] = {}
    raw_hdr_pairs: list[tuple[str, str]] = []
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            k_low = k.strip().lower()
            v_str = v.strip()
            hdrs[k_low] = v_str
            raw_hdr_pairs.append((k_low, v_str))
    clen = int(hdrs.get("content-length") or "0")
    body = rest
    while len(body) < clen:
        if stop_evt.is_set():
            return None
        try:
            chunk = sock.recv(max(4096, clen - len(body)))
        except TimeoutError:
            continue
        except OSError:
            return None
        if not chunk:
            return None
        body += chunk
    return req_line, hdrs, body[:clen], raw_hdr_pairs


class _LoopbackHttpProxyServer:
    """Real loopback TCP/HTTP proxy supporting HTTP keep-alive forwarding and HTTPS CONNECT tunnels."""

    def __init__(
        self,
        *,
        expected_auth: str | None = None,
        hang_connect: bool = False,
        reject_connect_status: str | None = None,
        truncate_connect_headers: bool = False,
        drop_second_req_after_read: bool = False,
    ) -> None:
        self.expected_auth = expected_auth
        self.hang_connect = hang_connect
        self.reject_connect_status = reject_connect_status
        self.truncate_connect_headers = truncate_connect_headers
        self.drop_second_req_after_read = drop_second_req_after_read
        self._stop = threading.Event()
        self._connect_hang_events: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._active_socks: set[socket.socket] = set()
        self._threads: list[threading.Thread] = []
        self.tcp_accepts = 0
        self.connect_lines: list[str] = []
        self.connect_host_header_counts: list[int] = []
        self.connect_requests: list[tuple[str, dict[str, str]]] = []
        self.http_requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(16)
        self._srv.settimeout(0.05)
        self.port = self._srv.getsockname()[1]
        self._accept_th = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_th.start()

    def _track(self, sock: socket.socket) -> None:
        with self._lock:
            self._active_socks.add(sock)

    def connect_hang_event(self, target: str) -> threading.Event:
        with self._lock:
            return self._connect_hang_events.setdefault(target, threading.Event())

    def _untrack_and_close(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        with self._lock:
            self._active_socks.discard(sock)
        try:
            sock.close()
        except OSError:
            pass

    def close_all_client_sockets(self) -> None:
        with self._lock:
            socks = list(self._active_socks)
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self.close_all_client_sockets()
        self._accept_th.join(timeout=2.0)
        with self._lock:
            ths = list(self._threads)
        for th in ths:
            th.join(timeout=2.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                self.tcp_accepts += 1
            self._track(client)
            th = threading.Thread(target=self._handle_client, args=(client,), daemon=True)
            with self._lock:
                self._threads.append(th)
            th.start()

    def _handle_client(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        req_count_on_conn = 0
        try:
            while not self._stop.is_set():
                msg = _recv_http_message(client, self._stop)
                if msg is None:
                    break
                req_line, hdrs, body, raw_hdr_pairs = msg
                parts = req_line.split(" ", 2)
                if len(parts) < 2:
                    break
                method, target = parts[0].upper(), parts[1]
                req_count_on_conn += 1

                if method == "CONNECT":
                    with self._lock:
                        self.connect_lines.append(req_line)
                        self.connect_host_header_counts.append(
                            sum(1 for k, _ in raw_hdr_pairs if k == "host")
                        )
                        self.connect_requests.append((target, dict(hdrs)))
                    if self.hang_connect:
                        self.connect_hang_event(target).set()
                        self._stop.wait(timeout=5.0)
                        break
                    if self.truncate_connect_headers:
                        client.sendall(b"HTTP/1.1 200 Connection Established\r\nX-Partial: 1\r\n")
                        break
                    if self.reject_connect_status:
                        client.sendall(
                            f"HTTP/1.1 {self.reject_connect_status}\r\n"
                            "Proxy-Authenticate: Basic realm=\"corp\"\r\n"
                            "Connection: close\r\n\r\n".encode("iso-8859-1")
                        )
                        break
                    if self.expected_auth is not None and hdrs.get("proxy-authorization") != self.expected_auth:
                        client.sendall(
                            b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                            b"Proxy-Authenticate: Basic realm=\"corp\"\r\n"
                            b"Connection: close\r\n\r\n"
                        )
                        break
                    t_host, t_port_s = target.rsplit(":", 1)
                    connect_host = (
                        "127.0.0.1"
                        if t_host.lower() in ("localhost", "[::1]")
                        else t_host.strip("[]")
                    )
                    upstream = socket.create_connection((connect_host, int(t_port_s)), timeout=2.0)
                    self._track(upstream)
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    self._relay_tunnel(client, upstream)
                    break

                with self._lock:
                    self.http_requests.append((method, target, dict(hdrs), body))

                if self.drop_second_req_after_read and req_count_on_conn == 2:
                    self.drop_second_req_after_read = False
                    break

                if self.expected_auth is not None and hdrs.get("proxy-authorization") != self.expected_auth:
                    err_body = b'{"error":"proxy_auth_required"}'
                    client.sendall(
                        b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: keep-alive\r\n"
                        + f"Content-Length: {len(err_body)}\r\n\r\n".encode("ascii")
                        + err_body
                    )
                    continue

                if target.endswith("/redir307"):
                    base_prefix = target[: -len("/redir307")]
                    client.sendall(
                        b"HTTP/1.1 307 Temporary Redirect\r\n"
                        + f"Location: {base_prefix}/echo\r\n".encode("iso-8859-1")
                        + b"Content-Length: 0\r\n"
                        b"Connection: keep-alive\r\n\r\n"
                    )
                    continue

                if target.endswith("/407"):
                    err_body = b'{"error":"auth"}'
                    client.sendall(
                        b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: keep-alive\r\n"
                        + f"Content-Length: {len(err_body)}\r\n\r\n".encode("ascii")
                        + err_body
                    )
                    continue

                payload = json.dumps(
                    {
                        "method": method,
                        "target": target,
                        "host": hdrs.get("host", ""),
                        "proxy_auth": hdrs.get("proxy-authorization", ""),
                        "body": body.decode("utf-8", errors="replace"),
                        "conn_req_no": req_count_on_conn,
                    }
                ).encode("utf-8")
                close_hdr = ""
                should_close = False
                if target.endswith("/close-proxy"):
                    # Emit duplicate Proxy-Connection headers (close THEN keep-alive) and deliberately
                    # keep the server socket OPEN so the test fails if the client drops earlier headers!
                    close_hdr = "Proxy-Connection: close\r\nProxy-Connection: keep-alive\r\n"
                    should_close = False
                elif target.endswith("/close-conn"):
                    close_hdr = "Connection: close\r\nConnection: keep-alive\r\n"
                    should_close = False
                else:
                    close_hdr = "Connection: keep-alive\r\n"
                client.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + close_hdr.encode("ascii")
                    + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
                    + payload
                )
                if should_close:
                    break
        except OSError:
            pass
        finally:
            self._untrack_and_close(upstream)
            self._untrack_and_close(client)

    def _relay_tunnel(self, client: socket.socket, upstream: socket.socket) -> None:
        client.setblocking(False)
        upstream.setblocking(False)
        while not self._stop.is_set():
            try:
                rlist, _, _ = select.select([client, upstream], [], [], 0.05)
            except (OSError, ValueError):
                break
            if not rlist:
                continue
            for src in rlist:
                dst = upstream if src is client else client
                try:
                    data = src.recv(16384)
                except BlockingIOError:
                    continue
                except OSError:
                    return
                if not data:
                    return
                view = memoryview(data)
                sent = 0
                while sent < len(data) and not self._stop.is_set():
                    try:
                        n = dst.send(view[sent:])
                        if n <= 0:
                            return
                        sent += n
                    except BlockingIOError:
                        select.select([], [dst], [], 0.05)
                    except OSError:
                        return


class _LoopbackTlsOriginServer:
    """Real OpenSSL TLS HTTP/1.1 origin server recording ClientHello SNI and Keep-Alive requests."""

    def __init__(self, cert_path: Path, key_path: Path) -> None:
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._active_socks: set[socket.socket] = set()
        self._threads: list[threading.Thread] = []
        self.sni_names: list[str | None] = []
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.tls_handshakes = 0
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        self._ctx.sni_callback = self._on_sni
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(16)
        self._srv.settimeout(0.05)
        self.port = self._srv.getsockname()[1]
        self._accept_th = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_th.start()

    def _on_sni(self, _ssl_sock: ssl.SSLSocket, server_name: str | None, _ctx: ssl.SSLContext) -> None:
        with self._lock:
            self.sni_names.append(server_name)

    def stop(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        with self._lock:
            socks = list(self._active_socks)
            ths = list(self._threads)
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
        self._accept_th.join(timeout=2.0)
        for th in ths:
            th.join(timeout=2.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                raw_sock, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                self._active_socks.add(raw_sock)
            th = threading.Thread(target=self._handle_conn, args=(raw_sock,), daemon=True)
            with self._lock:
                self._threads.append(th)
            th.start()

    def _handle_conn(self, raw_sock: socket.socket) -> None:
        tls_sock: ssl.SSLSocket | None = None
        req_no = 0
        try:
            raw_sock.settimeout(2.0)
            tls_sock = self._ctx.wrap_socket(raw_sock, server_side=True)
            with self._lock:
                self._active_socks.discard(raw_sock)
                self._active_socks.add(tls_sock)
                self.tls_handshakes += 1
            while not self._stop.is_set():
                msg = _recv_http_message(tls_sock, self._stop)
                if msg is None:
                    break
                req_line, hdrs, body, _ = msg
                parts = req_line.split(" ", 2)
                if len(parts) < 2:
                    break
                method, path = parts[0].upper(), parts[1]
                req_no += 1
                with self._lock:
                    self.requests.append((method, path, dict(hdrs), body))
                if path == "/redir307":
                    tls_sock.sendall(
                        b"HTTP/1.1 307 Temporary Redirect\r\n"
                        b"Location: /v1/echo\r\n"
                        b"Content-Length: 0\r\n"
                        b"Connection: keep-alive\r\n\r\n"
                    )
                    continue
                payload = json.dumps(
                    {
                        "method": method,
                        "path": path,
                        "host": hdrs.get("host", ""),
                        "proxy_auth": hdrs.get("proxy-authorization", ""),
                        "body": body.decode("utf-8", errors="replace"),
                        "conn_req_no": req_no,
                    }
                ).encode("utf-8")
                tls_sock.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Connection: keep-alive\r\n"
                    + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
                    + payload
                )
        except OSError:
            pass
        finally:
            sock_to_close = tls_sock if tls_sock is not None else raw_sock
            with self._lock:
                self._active_socks.discard(raw_sock)
                if tls_sock is not None:
                    self._active_socks.discard(tls_sock)
            try:
                sock_to_close.close()
            except OSError:
                pass


def _generate_localhost_cert(tmp_dir: Path) -> tuple[Path, Path]:
    """Generate a self-signed cert valid ONLY for DNS:localhost and IP:::1 (NOT IP:127.0.0.1)."""
    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        raise unittest.SkipTest("openssl binary unavailable for loopback TLS cert generation")
    cfg_path = tmp_dir / "openssl.cnf"
    cert_path = tmp_dir / "localhost.crt"
    key_path = tmp_dir / "localhost.key"
    cfg_path.write_text(
        "[req]\n"
        "prompt = no\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_req\n"
        "[dn]\n"
        "CN = localhost\n"
        "[v3_req]\n"
        "subjectAltName = DNS:localhost,IP:::1\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-config",
            str(cfg_path),
            "-extensions",
            "v3_req",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"openssl cert generation failed: {proc.stderr.strip()}")
    return cert_path, key_path


class HttpProxyKeepAliveTests(unittest.TestCase):
    def setUp(self) -> None:
        _KEEPALIVE_POOL.evict_all()

    def tearDown(self) -> None:
        _KEEPALIVE_POOL.evict_all()

    def _clean_proxy_env(self, extra: dict[str, str]) -> dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        base.update(extra)
        return base

    def test_https_target_via_http_connect_proxy_reuses_tunnel_and_verifies_target_sni(self) -> None:
        expected_auth = "Basic " + base64.b64encode(b"alice:s@cret 1").decode("ascii")
        with tempfile.TemporaryDirectory(prefix="avi-tls-proxy-") as td:
            cert_path, key_path = _generate_localhost_cert(Path(td))
            client_ssl_ctx = ssl.create_default_context(cafile=str(cert_path))
            self.assertTrue(client_ssl_ctx.check_hostname)
            self.assertEqual(client_ssl_ctx.verify_mode, ssl.CERT_REQUIRED)

            origin = _LoopbackTlsOriginServer(cert_path, key_path)
            proxy = _LoopbackHttpProxyServer(expected_auth=expected_auth)
            try:
                proxy_url = f"http://alice:s%40cret%201@127.0.0.1:{proxy.port}"
                env_map = self._clean_proxy_env({"HTTPS_PROXY": proxy_url})
                with (
                    mock.patch.dict(os.environ, env_map, clear=True),
                    mock.patch.object(_KEEPALIVE_POOL, "_get_ssl_context", return_value=client_ssl_ctx),
                ):
                    r1 = urllib_http_transport(
                        HttpRequest(
                            url=f"https://localhost:{origin.port}/v1/echo?n=1",
                            method="GET",
                            headers={},
                            body=b"",
                            timeout_sec=3.0,
                        )
                    )
                    r2 = urllib_http_transport(
                        HttpRequest(
                            url=f"https://localhost:{origin.port}/v1/echo?n=2",
                            method="POST",
                            headers={"Content-Type": "application/json"},
                            body=b'{"hello":"tunnel"}',
                            timeout_sec=3.0,
                        )
                    )
                    r3 = urllib_http_transport(
                        HttpRequest(
                            url=f"https://localhost:{origin.port}/redir307",
                            method="POST",
                            headers={"Content-Type": "text/plain"},
                            body=b"keep-me",
                            timeout_sec=3.0,
                        )
                    )

                # Also verify schemeless proxy shorthand normalizes to the same pool key & reuses tunnel!
                env_schemeless = self._clean_proxy_env(
                    {"HTTPS_PROXY": f"alice:s%40cret%201@127.0.0.1:{proxy.port}"}
                )
                with (
                    mock.patch.dict(os.environ, env_schemeless, clear=True),
                    mock.patch.object(_KEEPALIVE_POOL, "_get_ssl_context", return_value=client_ssl_ctx),
                ):
                    r4 = urllib_http_transport(
                        HttpRequest(
                            url=f"https://localhost:{origin.port}/v1/echo?n=4",
                            method="GET",
                            headers={},
                            body=b"",
                            timeout_sec=3.0,
                        )
                    )

                self.assertEqual(r1.status, 200)
                self.assertEqual(r2.status, 200)
                self.assertEqual(r3.status, 200)
                self.assertEqual(r4.status, 200)
                self.assertEqual(r1.json()["path"], "/v1/echo?n=1")
                self.assertEqual(r1.json()["host"], f"localhost:{origin.port}")
                self.assertEqual(r1.json()["proxy_auth"], "")
                self.assertEqual(r2.json()["body"], '{"hello":"tunnel"}')
                self.assertEqual(r3.json()["method"], "POST")
                self.assertEqual(r3.json()["path"], "/v1/echo")
                self.assertEqual(r3.json()["body"], "keep-me")
                self.assertEqual(r4.json()["conn_req_no"], 5)

                # Exactly ONE TCP connection, ONE CONNECT tunnel, and ONE TLS handshake for all 5 HTTPS hops!
                self.assertEqual(proxy.tcp_accepts, 1)
                self.assertEqual(len(proxy.connect_requests), 1)
                self.assertEqual(proxy.connect_requests[0][0], f"localhost:{origin.port}")
                self.assertEqual(proxy.connect_requests[0][1].get("proxy-authorization"), expected_auth)
                self.assertEqual(origin.tls_handshakes, 1)
                # Real TLS SNI + cert verification used target_host ("localhost"), NOT proxy_host ("127.0.0.1")!
                self.assertEqual(origin.sni_names, ["localhost"])
            finally:
                _KEEPALIVE_POOL.evict_all()
                proxy.stop()
                origin.stop()

    def test_http_target_via_http_proxy_reuses_connection_with_absolute_uri_and_auth(self) -> None:
        expected_auth = "Basic " + base64.b64encode(b"bob:p:ss").decode("ascii")
        proxy = _LoopbackHttpProxyServer(expected_auth=expected_auth)
        direct_paths: list[tuple[str, str]] = []

        class _DirectOriginHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                direct_paths.append((self.path, self.headers.get("Proxy-Authorization", "")))
                body = b'{"direct":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                pass

        direct_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DirectOriginHandler)
        direct_port = direct_srv.server_address[1]
        direct_th = threading.Thread(target=direct_srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        direct_th.start()
        try:
            proxy_url = f"http://bob:p%3Ass@127.0.0.1:{proxy.port}"
            env_map = self._clean_proxy_env({"HTTP_PROXY": proxy_url})
            with mock.patch.dict(os.environ, env_map, clear=True):
                r1 = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/v1/ping?k=1",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
                r2 = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/v1/ping?k=2",
                        method="POST",
                        headers={"Content-Type": "text/plain"},
                        body=b"payload",
                        timeout_sec=3.0,
                    )
                )
                r3 = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/redir307",
                        method="POST",
                        headers={"Content-Type": "text/plain"},
                        body=b"redir-body",
                        timeout_sec=3.0,
                    )
                )

                self.assertEqual(r1.status, 200)
                self.assertEqual(r2.status, 200)
                self.assertEqual(r3.status, 200)
                self.assertEqual(r1.json()["target"], f"http://127.0.0.1:{direct_port}/v1/ping?k=1")
                self.assertEqual(r1.json()["host"], f"127.0.0.1:{direct_port}")
                self.assertEqual(r1.json()["proxy_auth"], expected_auth)
                self.assertEqual(r2.json()["conn_req_no"], 2)
                self.assertEqual(r3.json()["target"], f"http://127.0.0.1:{direct_port}/echo")
                self.assertEqual(r3.json()["body"], "redir-body")
                self.assertEqual(r3.json()["conn_req_no"], 4)
                self.assertEqual(proxy.tcp_accepts, 1)

                # Duplicate Proxy-Connection: close + keep-alive (with server socket kept OPEN)
                # must still prevent returning the socket to the pool!
                r_close = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/close-proxy",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
                self.assertEqual(r_close.status, 200)
                r_next = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/v1/after-close",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
                self.assertEqual(r_next.status, 200)
                self.assertEqual(r_next.json()["conn_req_no"], 1)
                self.assertEqual(proxy.tcp_accepts, 2)

                # Duplicate Connection: close + keep-alive (with server socket kept OPEN) also discards socket
                r_close_conn = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/close-conn",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
                self.assertEqual(r_close_conn.status, 200)
                r_after_conn_close = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/v1/after-conn-close",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
                self.assertEqual(r_after_conn_close.status, 200)
                self.assertEqual(r_after_conn_close.json()["conn_req_no"], 1)
                self.assertEqual(proxy.tcp_accepts, 3)

                # Plain HTTP 407 is returned cleanly and NEVER pooled even if proxy sent keep-alive
                r_407 = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/407",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
                self.assertEqual(r_407.status, 407)
                r_post_407 = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/v1/after-407",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
                self.assertEqual(r_post_407.status, 200)
                self.assertEqual(r_post_407.json()["conn_req_no"], 1)
                self.assertEqual(proxy.tcp_accepts, 4)

            # NO_PROXY bypass goes direct to origin with relative path & ZERO Proxy-Authorization leakage
            env_bypass = self._clean_proxy_env({"HTTP_PROXY": proxy_url, "NO_PROXY": "127.0.0.1"})
            with mock.patch.dict(os.environ, env_bypass, clear=True):
                r_dir = urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{direct_port}/direct-check",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
            self.assertEqual(r_dir.status, 200)
            self.assertEqual(r_dir.json(), {"direct": True})
            self.assertEqual(direct_paths, [("/direct-check", "")])
            self.assertEqual(proxy.tcp_accepts, 4)
        finally:
            _KEEPALIVE_POOL.evict_all()
            proxy.stop()
            direct_srv.shutdown()
            direct_srv.server_close()
            direct_th.join(timeout=2.0)

    def test_http_proxy_pool_isolation_by_target_proxy_and_credentials(self) -> None:
        proxy_a = _LoopbackHttpProxyServer()
        proxy_b = _LoopbackHttpProxyServer()
        try:
            # 1. Same proxy, different target ports do NOT share pool bucket
            env_a = self._clean_proxy_env({"HTTP_PROXY": f"http://127.0.0.1:{proxy_a.port}"})
            with mock.patch.dict(os.environ, env_a, clear=True):
                r_t1 = urllib_http_transport(HttpRequest("http://127.0.0.1:18001/a", "GET", {}, b"", 3.0))
                r_t2 = urllib_http_transport(HttpRequest("http://127.0.0.1:18002/b", "GET", {}, b"", 3.0))
                self.assertEqual(r_t1.json()["conn_req_no"], 1)
                self.assertEqual(r_t2.json()["conn_req_no"], 1)
                self.assertEqual(proxy_a.tcp_accepts, 2)
                # Repeating both targets reuses their respective pooled sockets (still 2 accepts)
                r_t1b = urllib_http_transport(HttpRequest("http://127.0.0.1:18001/a2", "GET", {}, b"", 3.0))
                r_t2b = urllib_http_transport(HttpRequest("http://127.0.0.1:18002/b2", "GET", {}, b"", 3.0))
                self.assertEqual(r_t1b.json()["conn_req_no"], 2)
                self.assertEqual(r_t2b.json()["conn_req_no"], 2)
                self.assertEqual(proxy_a.tcp_accepts, 2)

            # 2. Different proxy server gets its own bucket
            env_b = self._clean_proxy_env({"HTTP_PROXY": f"http://127.0.0.1:{proxy_b.port}"})
            with mock.patch.dict(os.environ, env_b, clear=True):
                r_b1 = urllib_http_transport(HttpRequest("http://127.0.0.1:18001/b1", "GET", {}, b"", 3.0))
                r_b2 = urllib_http_transport(HttpRequest("http://127.0.0.1:18001/b2", "GET", {}, b"", 3.0))
                self.assertEqual(r_b1.json()["conn_req_no"], 1)
                self.assertEqual(r_b2.json()["conn_req_no"], 2)
                self.assertEqual(proxy_b.tcp_accepts, 1)

            # 3. Same proxy + same target, different credentials isolate buckets & never leak auth headers
            env_u1 = self._clean_proxy_env({"HTTP_PROXY": f"http://u1:secretA@127.0.0.1:{proxy_a.port}"})
            env_u2 = self._clean_proxy_env({"HTTP_PROXY": f"http://u2:secretB@127.0.0.1:{proxy_a.port}"})
            auth_u1 = "Basic " + base64.b64encode(b"u1:secretA").decode("ascii")
            auth_u2 = "Basic " + base64.b64encode(b"u2:secretB").decode("ascii")
            with mock.patch.dict(os.environ, env_u1, clear=True):
                ru1 = urllib_http_transport(HttpRequest("http://127.0.0.1:18001/u1", "GET", {}, b"", 3.0))
            with mock.patch.dict(os.environ, env_u2, clear=True):
                ru2 = urllib_http_transport(HttpRequest("http://127.0.0.1:18001/u2", "GET", {}, b"", 3.0))
            with mock.patch.dict(os.environ, env_a, clear=True):
                r_noauth = urllib_http_transport(HttpRequest("http://127.0.0.1:18001/noauth", "GET", {}, b"", 3.0))

            self.assertEqual(ru1.json()["proxy_auth"], auth_u1)
            self.assertEqual(ru1.json()["conn_req_no"], 1)
            self.assertEqual(ru2.json()["proxy_auth"], auth_u2)
            self.assertEqual(ru2.json()["conn_req_no"], 1)
            self.assertEqual(r_noauth.json()["proxy_auth"], "")
            self.assertEqual(r_noauth.json()["conn_req_no"], 3)
            self.assertEqual(proxy_a.tcp_accepts, 4)
        finally:
            _KEEPALIVE_POOL.evict_all()
            proxy_a.stop()
            proxy_b.stop()

    def test_http_proxy_connect_407_timeout_cancel_idle_close_eviction_and_redaction(self) -> None:
        one_char_pw = "4"
        auth_b64 = base64.b64encode(f"u:{one_char_pw}".encode("utf-8")).decode("ascii")

        # 1. Proxy returns 407 on HTTPS CONNECT echoing 1-char password '4' + Basic token + custom text:
        #    CONNECT failure exposes only numeric status code '407' intact (NOT '[REDACTED]07'!),
        #    never leaks free-text reason phrase or Basic token, and closes socket without pooling!
        proxy_407 = _LoopbackHttpProxyServer(
            reject_connect_status=f"407 Proxy Auth Failed {one_char_pw} {auth_b64} LeakedReasonDetail"
        )
        try:
            env_407 = self._clean_proxy_env(
                {"HTTPS_PROXY": f"http://u:{one_char_pw}@127.0.0.1:{proxy_407.port}"}
            )
            with mock.patch.dict(os.environ, env_407, clear=True):
                with self.assertRaises(HttpTransportError) as cm_407:
                    urllib_http_transport(
                        HttpRequest("https://api.example.invalid/v1/test", "POST", {}, b"{}", 3.0)
                    )
            err_407_msg = str(cm_407.exception)
            self.assertEqual(cm_407.exception.retry_kind, "never")
            self.assertIn("status 407", err_407_msg)
            self.assertNotIn("[REDACTED]07", err_407_msg)
            self.assertNotIn(auth_b64, err_407_msg)
            self.assertNotIn("LeakedReasonDetail", err_407_msg)
            self.assertEqual(evict_all_keepalive_connections(), 0)
        finally:
            proxy_407.stop()

        # 1b. Short password redaction preserves normal digits ('status 407') while scrubbing URL userinfo & Basic token
        route_short = _parse_http_proxy_route(f"http://u:{one_char_pw}@127.0.0.1:8080")
        redacted_short = _redact_proxy_error_text(
            f"status 407 via http://u:{one_char_pw}@127.0.0.1:8080 auth Basic {auth_b64} ({auth_b64})",
            f"http://u:{one_char_pw}@127.0.0.1:8080",
            route_short,
        )
        self.assertIn("status 407", redacted_short)
        self.assertNotIn("[REDACTED]07", redacted_short)
        self.assertNotIn(f"u:{one_char_pw}@", redacted_short)
        self.assertNotIn(auth_b64, redacted_short)
        self.assertIn("u:[REDACTED]@", redacted_short)

        # 1c. Truncated CONNECT 200 response (EOF before end-of-headers blank line) raises error & never pools
        proxy_trunc = _LoopbackHttpProxyServer(truncate_connect_headers=True)
        try:
            env_trunc = self._clean_proxy_env({"HTTPS_PROXY": f"http://127.0.0.1:{proxy_trunc.port}"})
            with mock.patch.dict(os.environ, env_trunc, clear=True):
                with self.assertRaises(HttpTransportError) as cm_trunc:
                    urllib_http_transport(
                        HttpRequest("https://api.example.invalid/v1/test", "GET", {}, b"", 3.0)
                    )
            self.assertEqual(cm_trunc.exception.retry_kind, "transient")
            self.assertEqual(cm_trunc.exception.reason, "transport_eof")
            self.assertIn(
                "remote end closed connection without response",
                str(cm_trunc.exception).lower(),
            )
            self.assertEqual(evict_all_keepalive_connections(), 0)
        finally:
            proxy_trunc.stop()

        # 2. Proxy hangs during CONNECT -> bounded by connect_timeout_sec AND interruptible by CancelToken
        secret_pw = "ProxyTopSecret_407!"
        proxy_hang = _LoopbackHttpProxyServer(hang_connect=True)
        try:
            env_hang = self._clean_proxy_env(
                {"HTTPS_PROXY": f"http://corpuser:{secret_pw}@127.0.0.1:{proxy_hang.port}"}
            )
            with mock.patch.dict(os.environ, env_hang, clear=True):
                t0 = time.monotonic()
                with self.assertRaises(HttpTransportError) as cm_to:
                    urllib_http_transport(
                        HttpRequest(
                            "https://phase1-timeout.example.invalid/v1/test",
                            "POST",
                            {},
                            b"{}",
                            timeout_sec=6.0,
                            connect_timeout_sec=0.12,
                        )
                    )
                self.assertLess(time.monotonic() - t0, 3.5)
                self.assertEqual(cm_to.exception.retry_kind, "transient")
                self.assertNotIn(secret_pw, str(cm_to.exception))
                self.assertEqual(evict_all_keepalive_connections(), 0)

                tok = CancelToken()
                hang_ev_can = proxy_hang.connect_hang_event("phase2-cancel.example.invalid:443")
                stop_wait_can = threading.Event()

                def _cancel_on_hang() -> None:
                    if hang_ev_can.wait(timeout=5.0) and not stop_wait_can.is_set():
                        tok.cancel("user_cancelled")

                th_can = threading.Thread(target=_cancel_on_hang, daemon=True)
                th_can.start()
                t1 = time.monotonic()
                try:
                    with self.assertRaises(HttpTransportError) as cm_can:
                        urllib_http_transport(
                            HttpRequest(
                                "https://phase2-cancel.example.invalid/v1/test",
                                "POST",
                                {},
                                b"{}",
                                timeout_sec=6.0,
                                connect_timeout_sec=5.0,
                                cancel_token=tok,
                            )
                        )
                    self.assertTrue(hang_ev_can.is_set())
                finally:
                    stop_wait_can.set()
                    hang_ev_can.set()
                    th_can.join(timeout=5.0)
                self.assertLess(time.monotonic() - t1, 3.5)
                self.assertEqual(cm_can.exception.retry_kind, "never")
                self.assertIn("cancelled", str(cm_can.exception).lower())
                self.assertEqual(evict_all_keepalive_connections(), 0)

                # Simulate Windows WinSock2 select()-poll abort & deadline path even on POSIX hosts
                with mock.patch("agent_voice_input.http_transport._USE_SELECT_ABORT_POLL", True):
                    tok_win = CancelToken()
                    hang_ev_win = proxy_hang.connect_hang_event("phase3-win-cancel.example.invalid:443")
                    stop_wait_win = threading.Event()

                    def _cancel_on_hang_win() -> None:
                        if hang_ev_win.wait(timeout=5.0) and not stop_wait_win.is_set():
                            tok_win.cancel("user_cancelled")

                    th_win = threading.Thread(target=_cancel_on_hang_win, daemon=True)
                    th_win.start()
                    t_win = time.monotonic()
                    try:
                        with self.assertRaises(HttpTransportError) as cm_win:
                            urllib_http_transport(
                                HttpRequest(
                                    "https://phase3-win-cancel.example.invalid/v1/test",
                                    "POST",
                                    {},
                                    b"{}",
                                    timeout_sec=6.0,
                                    connect_timeout_sec=5.0,
                                    cancel_token=tok_win,
                                )
                            )
                        self.assertTrue(hang_ev_win.is_set())
                    finally:
                        stop_wait_win.set()
                        hang_ev_win.set()
                        th_win.join(timeout=5.0)
                    self.assertLess(time.monotonic() - t_win, 3.5)
                    self.assertEqual(cm_win.exception.retry_kind, "never")

                    t_win_to = time.monotonic()
                    with self.assertRaises(HttpTransportError) as cm_win_to:
                        urllib_http_transport(
                            HttpRequest(
                                "https://phase4-win-timeout.example.invalid/v1/test",
                                "POST",
                                {},
                                b"{}",
                                timeout_sec=6.0,
                                connect_timeout_sec=0.12,
                            )
                        )
                    self.assertLess(time.monotonic() - t_win_to, 3.5)
                    self.assertEqual(cm_win_to.exception.retry_kind, "transient")
        finally:
            proxy_hang.stop()

        # 3. Idle server close, mid-send stale close retry, and evict_all_keepalive_connections()
        proxy_live = _LoopbackHttpProxyServer(drop_second_req_after_read=True)
        try:
            env_live = self._clean_proxy_env({"HTTP_PROXY": f"http://127.0.0.1:{proxy_live.port}"})
            with mock.patch.dict(os.environ, env_live, clear=True):
                r1 = urllib_http_transport(HttpRequest("http://127.0.0.1:18080/one", "POST", {}, b"p1", 3.0))
                self.assertEqual(r1.status, 200)
                self.assertEqual(proxy_live.tcp_accepts, 1)

                # 3a. Race-window stale close (server closes after reading 2nd req on reused socket):
                #     keepalive transparently retries on a fresh socket!
                r2 = urllib_http_transport(HttpRequest("http://127.0.0.1:18080/two", "POST", {}, b"p2", 3.0))
                self.assertEqual(r2.status, 200)
                self.assertEqual(r2.json()["body"], "p2")
                self.assertEqual(proxy_live.tcp_accepts, 2)

                # 3b. Idle close while sitting in pool: 0ms select probe drops dead socket and reconnects
                import select as _sel

                with _KEEPALIVE_POOL._lock:
                    pooled_socks = [
                        c.sock
                        for bucket in _KEEPALIVE_POOL._idle.values()
                        for c, *_ in bucket
                        if getattr(c, "sock", None) is not None
                    ]
                self.assertTrue(pooled_socks, "expected live keepalive socket in _KEEPALIVE_POOL._idle")
                proxy_live.close_all_client_sockets()
                _sel.select(pooled_socks, [], [], 1.0)
                r3 = urllib_http_transport(HttpRequest("http://127.0.0.1:18080/three", "POST", {}, b"p3", 3.0))
                self.assertEqual(r3.status, 200)
                self.assertEqual(proxy_live.tcp_accepts, 3)

                # 3c. Power-resume evict_all_keepalive_connections() evicts the pooled proxy socket
                evicted = evict_all_keepalive_connections()
                self.assertGreaterEqual(evicted, 1)
                r4 = urllib_http_transport(HttpRequest("http://127.0.0.1:18080/four", "GET", {}, b"", 3.0))
                self.assertEqual(r4.status, 200)
                self.assertEqual(r4.json()["conn_req_no"], 1)
                self.assertEqual(proxy_live.tcp_accepts, 4)
        finally:
            _KEEPALIVE_POOL.evict_all()
            proxy_live.stop()

    def test_deadline_socketio_tls_nonblocking_cancel_and_timeout_restore(self) -> None:
        import select as _select
        import socket as _socket
        import ssl as _ssl

        from agent_voice_input import http_transport as ht

        class _FakeSslSocket(_ssl.SSLSocket):
            def __init__(self, raw_sock: _socket.socket, on_recv_into: object) -> None:
                self._raw = raw_sock
                self._on_recv_into = on_recv_into
                self._io_refs = 0

            def fileno(self) -> int:
                return self._raw.fileno()

            def gettimeout(self) -> float | None:
                return self._raw.gettimeout()

            def settimeout(self, value: float | None) -> None:
                self._raw.settimeout(value)

            def recv_into(self, buf: bytearray, nbytes: int = 0, flags: int = 0) -> int:
                return self._on_recv_into(self, buf)  # type: ignore[operator]

            def _decref_socketios(self) -> None:
                self._io_refs = max(0, self._io_refs - 1)

        # 1. TLS 1.3 NewSessionTicket / control record consumed then SSLWantReadError -> prompt cancel & timeout restore
        s_cli, s_srv = _socket.socketpair()
        try:
            s_cli.settimeout(12.5)
            s_srv.sendall(b"NST")  # Make TCP readable to emulate a TLS control record with no app plaintext
            aborted = False
            seen_timeouts: list[float | None] = []
            consumed_ctrl = False

            entered_want_read = threading.Event()

            def _recv_ctrl_then_want_read(sock: _FakeSslSocket, _buf: bytearray) -> int:
                nonlocal consumed_ctrl
                seen_timeouts.append(sock.gettimeout())
                if not consumed_ctrl:
                    # Drain the control record bytes on non-blocking socket, then report no plaintext yet
                    consumed_ctrl = True
                    sock._raw.recv(16)
                entered_want_read.set()
                raise _ssl.SSLWantReadError("TLS control record only")

            fake_ssl = _FakeSslSocket(s_cli, _recv_ctrl_then_want_read)
            dio = ht._DeadlineSocketIO(
                fake_ssl,
                "r",
                deadline_getter=lambda: time.monotonic() + 10.0,
                is_aborted=lambda: aborted,
            )

            def _trigger_abort() -> None:
                nonlocal aborted
                if entered_want_read.wait(timeout=5.0):
                    aborted = True

            abort_th = threading.Thread(target=_trigger_abort, daemon=True)
            abort_th.start()
            t0 = time.monotonic()
            try:
                with mock.patch.object(ht, "_USE_SELECT_ABORT_POLL", True):
                    with self.assertRaises(OSError) as cm_ab:
                        dio.readinto(bytearray(64))
            finally:
                entered_want_read.set()
                abort_th.join(timeout=5.0)
                dio.close()
            self.assertLess(time.monotonic() - t0, 4.0)
            self.assertEqual(cm_ab.exception.errno, ht._ABORT_ERRNO)
            self.assertTrue(consumed_ctrl)
            self.assertTrue(seen_timeouts and all(to == 0.0 for to in seen_timeouts))
            self.assertEqual(s_cli.gettimeout(), 12.5)
        finally:
            s_cli.close()
            s_srv.close()

        # 2. SSLWantWriteError (write-set select, deadline=None) then data delivery -> restores original timeout
        s_cli2, s_srv2 = _socket.socketpair()
        try:
            s_cli2.settimeout(7.25)
            calls2 = 0
            select_calls: list[tuple[list[object], list[object], float]] = []
            real_select = _select.select

            def _spy_select(rlist: list[object], wlist: list[object], xlist: list[object], timeout: float):
                select_calls.append((list(rlist), list(wlist), timeout))
                return real_select(rlist, wlist, xlist, timeout)

            def _recv_want_write_then_ok(sock: _FakeSslSocket, buf: bytearray) -> int:
                nonlocal calls2
                calls2 += 1
                self.assertEqual(sock.gettimeout(), 0.0)
                if calls2 == 1:
                    raise _ssl.SSLWantWriteError("TLS key update flush")
                buf[:2] = b"OK"
                return 2

            fake_ssl2 = _FakeSslSocket(s_cli2, _recv_want_write_then_ok)
            dio2 = ht._DeadlineSocketIO(
                fake_ssl2,
                "r",
                deadline_getter=lambda: None,
                is_aborted=lambda: False,
            )
            buf2 = bytearray(16)
            try:
                with (
                    mock.patch.object(ht, "_USE_SELECT_ABORT_POLL", True),
                    mock.patch.object(ht.select, "select", side_effect=_spy_select),
                ):
                    n = dio2.readinto(buf2)
            finally:
                dio2.close()
            self.assertEqual(n, 2)
            self.assertEqual(bytes(buf2[:2]), b"OK")
            self.assertEqual(len(select_calls), 1)
            self.assertEqual(select_calls[0][0], [])
            self.assertEqual(select_calls[0][1], [fake_ssl2])
            self.assertLessEqual(select_calls[0][2], 0.05)
            self.assertEqual(s_cli2.gettimeout(), 7.25)
        finally:
            s_cli2.close()
            s_srv2.close()

        # 3. Deadline expiry under persistent SSLWantReadError -> TimeoutError, timeout restore, & subsequent read rejected
        s_cli3, s_srv3 = _socket.socketpair()
        try:
            s_cli3.settimeout(9.0)

            def _recv_always_want_read(sock: _FakeSslSocket, _buf: bytearray) -> int:
                self.assertEqual(sock.gettimeout(), 0.0)
                raise _ssl.SSLWantReadError("still waiting")

            fake_ssl3 = _FakeSslSocket(s_cli3, _recv_always_want_read)
            dl3 = time.monotonic() + 0.08
            dio3 = ht._DeadlineSocketIO(
                fake_ssl3,
                "r",
                deadline_getter=lambda: dl3,
                is_aborted=lambda: False,
            )
            t_dl = time.monotonic()
            try:
                with mock.patch.object(ht, "_USE_SELECT_ABORT_POLL", True):
                    with self.assertRaises(TimeoutError):
                        dio3.readinto(bytearray(32))
                    self.assertLess(time.monotonic() - t_dl, 3.0)
                    self.assertEqual(s_cli3.gettimeout(), 9.0)
                    with self.assertRaises(OSError):
                        dio3.readinto(bytearray(32))
            finally:
                dio3.close()
        finally:
            s_cli3.close()
            s_srv3.close()

    def test_caller_proxy_authorization_stripped_from_origin_and_direct_requests(self) -> None:
        caller_auth = "Basic " + base64.b64encode(b"caller:hdr-secret").decode("ascii")
        url_auth = "Basic " + base64.b64encode(b"urluser:url-secret").decode("ascii")

        direct_seen: list[tuple[str, str]] = []

        class _DirectProbeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                direct_seen.append((self.path, self.headers.get("Proxy-Authorization", "")))
                body = b'{"direct":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                pass

        direct_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DirectProbeHandler)
        direct_port = direct_srv.server_address[1]
        direct_th = threading.Thread(target=direct_srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        direct_th.start()

        with tempfile.TemporaryDirectory(prefix="avi-pauth-strip-") as td:
            cert_path, key_path = _generate_localhost_cert(Path(td))
            client_ssl_ctx = ssl.create_default_context(cafile=str(cert_path))
            origin = _LoopbackTlsOriginServer(cert_path, key_path)
            proxy = _LoopbackHttpProxyServer()
            try:
                # 1. HTTPS CONNECT via unauthenticated proxy URL + mixed-case caller Proxy-Authorization:
                #    proxy receives caller_auth in CONNECT; origin NEVER sees it (neither initial nor 307 redirect)!
                orig_hdrs = {"pRoXy-AuThOrIzAtIoN": caller_auth, "X-Test": "1"}
                env_https = self._clean_proxy_env({"HTTPS_PROXY": f"http://127.0.0.1:{proxy.port}"})
                with (
                    mock.patch.dict(os.environ, env_https, clear=True),
                    mock.patch.object(_KEEPALIVE_POOL, "_get_ssl_context", return_value=client_ssl_ctx),
                ):
                    r_https = urllib_http_transport(
                        HttpRequest(f"https://localhost:{origin.port}/v1/echo", "GET", orig_hdrs, b"", 3.0)
                    )
                    r_redir = urllib_http_transport(
                        HttpRequest(f"https://localhost:{origin.port}/redir307", "POST", orig_hdrs, b"ok", 3.0)
                    )
                self.assertEqual(r_https.status, 200)
                self.assertEqual(r_redir.status, 200)
                self.assertEqual(orig_hdrs["pRoXy-AuThOrIzAtIoN"], caller_auth)  # caller dict not mutated
                self.assertEqual(proxy.connect_requests[0][1].get("proxy-authorization"), caller_auth)
                self.assertEqual(r_https.json()["proxy_auth"], "")
                self.assertEqual(r_redir.json()["proxy_auth"], "")

                # 2. HTTPS CONNECT via authenticated proxy URL + caller Proxy-Authorization:
                #    proxy URL creds win, caller header still stripped from origin!
                env_https_urlauth = self._clean_proxy_env(
                    {"HTTPS_PROXY": f"http://urluser:url-secret@127.0.0.1:{proxy.port}"}
                )
                with (
                    mock.patch.dict(os.environ, env_https_urlauth, clear=True),
                    mock.patch.object(_KEEPALIVE_POOL, "_get_ssl_context", return_value=client_ssl_ctx),
                ):
                    r_urlauth = urllib_http_transport(
                        HttpRequest(
                            f"https://localhost:{origin.port}/v1/urlauth",
                            "GET",
                            {"Proxy-Authorization": caller_auth},
                            b"",
                            3.0,
                        )
                    )
                self.assertEqual(r_urlauth.status, 200)
                self.assertEqual(proxy.connect_requests[-1][1].get("proxy-authorization"), url_auth)
                self.assertEqual(r_urlauth.json()["proxy_auth"], "")

                # 3. Plain HTTP proxy with unauthenticated proxy URL forwards caller Proxy-Authorization to proxy
                env_http = self._clean_proxy_env({"HTTP_PROXY": f"http://127.0.0.1:{proxy.port}"})
                with mock.patch.dict(os.environ, env_http, clear=True):
                    r_http = urllib_http_transport(
                        HttpRequest(
                            f"http://127.0.0.1:{direct_port}/via-http-proxy",
                            "GET",
                            {"proxy-authorization": caller_auth},
                            b"",
                            3.0,
                        )
                    )
                self.assertEqual(r_http.status, 200)
                self.assertEqual(r_http.json()["proxy_auth"], caller_auth)

                # 4. NO_PROXY direct request strips caller Proxy-Authorization (NEVER leaked to origin!)
                env_direct = self._clean_proxy_env(
                    {"HTTP_PROXY": f"http://127.0.0.1:{proxy.port}", "NO_PROXY": "127.0.0.1"}
                )
                with mock.patch.dict(os.environ, env_direct, clear=True):
                    r_dir = urllib_http_transport(
                        HttpRequest(
                            f"http://127.0.0.1:{direct_port}/direct-no-leak",
                            "GET",
                            {"Proxy-Authorization": caller_auth},
                            b"",
                            3.0,
                        )
                    )
                self.assertEqual(r_dir.status, 200)
                self.assertEqual(direct_seen, [("/direct-no-leak", "")])

                # 5. CRLF / non-latin-1 caller Proxy-Authorization is rejected BEFORE connecting
                #    for BOTH plain HTTP proxy and HTTPS CONNECT proxy without echoing the value!
                accepts_before_bad_auth = proxy.tcp_accepts
                for bad_val in ("Basic c2VjcmV0\r\nX-Injected: evil", "Basic 非法编码"):
                    for env_case, url_case in (
                        (env_http, f"http://127.0.0.1:{direct_port}/bad-auth-http"),
                        (env_https, f"https://localhost:{origin.port}/bad-auth-https"),
                    ):
                        with mock.patch.dict(os.environ, env_case, clear=True):
                            with self.assertRaises(HttpTransportError) as cm_bad_auth:
                                urllib_http_transport(
                                    HttpRequest(url_case, "GET", {"Proxy-Authorization": bad_val}, b"", 3.0)
                                )
                        self.assertEqual(cm_bad_auth.exception.retry_kind, "never")
                        self.assertEqual(str(cm_bad_auth.exception), "Invalid Proxy-Authorization header")
                        self.assertNotIn("c2VjcmV0", str(cm_bad_auth.exception))
                        self.assertNotIn("X-Injected", str(cm_bad_auth.exception))
                self.assertEqual(proxy.tcp_accepts, accepts_before_bad_auth)
            finally:
                _KEEPALIVE_POOL.evict_all()
                proxy.stop()
                origin.stop()
                direct_srv.shutdown()
                direct_srv.server_close()
                direct_th.join(timeout=2.0)

    def test_ipv6_origin_connect_brackets_and_unbracketed_tls_server_hostname(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-ipv6-proxy-") as td:
            cert_path, key_path = _generate_localhost_cert(Path(td))
            real_ctx = ssl.create_default_context(cafile=str(cert_path))
            observed_server_hostnames: list[str | None] = []

            class _SpySslCtx:
                verify_mode = real_ctx.verify_mode
                check_hostname = real_ctx.check_hostname

                def wrap_socket(
                    self,
                    sock: socket.socket,
                    *,
                    server_hostname: str | None = None,
                    do_handshake_on_connect: bool = True,
                ) -> ssl.SSLSocket:
                    observed_server_hostnames.append(server_hostname)
                    return real_ctx.wrap_socket(
                        sock,
                        server_hostname=server_hostname,
                        do_handshake_on_connect=do_handshake_on_connect,
                    )

            origin = _LoopbackTlsOriginServer(cert_path, key_path)
            proxy = _LoopbackHttpProxyServer()
            try:
                env_map = self._clean_proxy_env({"HTTPS_PROXY": f"http://127.0.0.1:{proxy.port}"})
                with (
                    mock.patch.dict(os.environ, env_map, clear=True),
                    mock.patch.object(_KEEPALIVE_POOL, "_get_ssl_context", return_value=_SpySslCtx()),
                ):
                    r1 = urllib_http_transport(
                        HttpRequest(f"https://[::1]:{origin.port}/v1/ipv6", "GET", {}, b"", 3.0)
                    )
                    r2 = urllib_http_transport(
                        HttpRequest(f"https://[::1]:{origin.port}/v1/ipv6-2", "GET", {}, b"", 3.0)
                    )
                self.assertEqual(r1.status, 200)
                self.assertEqual(r2.status, 200)
                # RFC-compliant HTTP/1.1 + single brackets + exactly one Host header across Python 3.10-3.14
                self.assertEqual(proxy.connect_lines, [f"CONNECT [::1]:{origin.port} HTTP/1.1"])
                self.assertEqual(proxy.connect_host_header_counts, [1])
                self.assertEqual(proxy.connect_requests[0][1].get("host"), f"[::1]:{origin.port}")
                # Unbracketed IPv6 passed to wrap_socket(..., server_hostname=...) and verified against IP:::1 SAN
                self.assertEqual(observed_server_hostnames, ["::1"])
                self.assertEqual(r1.json()["host"], f"[::1]:{origin.port}")
                self.assertEqual(r2.json()["conn_req_no"], 2)
                self.assertEqual(proxy.tcp_accepts, 1)

                # Simulate CPython 3.12+ set_tunnel() pre-populating an unbracketed Host header in _tunnel_headers:
                # _tunnel() must still emit exactly one canonical bracketed Host header matching CONNECT authority.
                c_py312 = _SplitTimeoutHTTPSConnection(
                    "127.0.0.1",
                    proxy.port,
                    timeout=3.0,
                    context=_SpySslCtx(),
                    connect_timeout=3.0,
                )
                try:
                    c_py312.set_tunnel(
                        "::1",
                        origin.port,
                        headers={"Host": f"::1:{origin.port}", "Proxy-Authorization": "Basic dTpw"},
                    )
                    c_py312.connect()
                finally:
                    c_py312.close()
                self.assertEqual(proxy.connect_lines[-1], f"CONNECT [::1]:{origin.port} HTTP/1.1")
                self.assertEqual(proxy.connect_host_header_counts[-1], 1)
                self.assertEqual(proxy.connect_requests[-1][1].get("host"), f"[::1]:{origin.port}")
                self.assertEqual(proxy.connect_requests[-1][1].get("proxy-authorization"), "Basic dTpw")
                self.assertEqual(observed_server_hostnames[-1], "::1")
            finally:
                _KEEPALIVE_POOL.evict_all()
                proxy.stop()
                origin.stop()

    def test_http_target_via_https_tls_proxy_reuses_encrypted_connection_and_https_target_still_fails_closed(
        self,
    ) -> None:
        expected_auth = "Basic " + base64.b64encode(b"alice:tls-secret").decode("ascii")
        with tempfile.TemporaryDirectory(prefix="avi-https-proxy-") as td:
            cert_path, key_path = _generate_localhost_cert(Path(td))
            client_ssl_ctx = ssl.create_default_context(cafile=str(cert_path))
            tls_proxy = _LoopbackTlsOriginServer(cert_path, key_path)
            try:
                # 1. Valid single-layer TLS proxy: http:// target via https:// proxy
                proxy_url = f"https://alice:tls-secret@localhost:{tls_proxy.port}"
                env_http = self._clean_proxy_env({"HTTP_PROXY": proxy_url})
                with (
                    mock.patch.dict(os.environ, env_http, clear=True),
                    mock.patch.object(_KEEPALIVE_POOL, "_get_ssl_context", return_value=client_ssl_ctx),
                ):
                    r1 = urllib_http_transport(
                        HttpRequest("http://127.0.0.1:18080/v1/tls-proxy?n=1", "GET", {}, b"", 3.0)
                    )
                    r2 = urllib_http_transport(
                        HttpRequest(
                            "http://127.0.0.1:18080/v1/tls-proxy?n=2",
                            "POST",
                            {"Content-Type": "text/plain"},
                            b"hello-tls-proxy",
                            3.0,
                        )
                    )
                self.assertEqual(r1.status, 200)
                self.assertEqual(r2.status, 200)
                self.assertEqual(r1.json()["path"], "http://127.0.0.1:18080/v1/tls-proxy?n=1")
                self.assertEqual(r1.json()["host"], "127.0.0.1:18080")
                self.assertEqual(r1.json()["proxy_auth"], expected_auth)
                self.assertEqual(r2.json()["body"], "hello-tls-proxy")
                self.assertEqual(r2.json()["conn_req_no"], 2)
                self.assertEqual(tls_proxy.tls_handshakes, 1)
                self.assertEqual(tls_proxy.sni_names, ["localhost"])

                # 2. https:// target via https:// proxy STILL fails closed before any TCP/TLS handshake
                env_https = self._clean_proxy_env({"HTTPS_PROXY": proxy_url})
                with (
                    mock.patch.dict(os.environ, env_https, clear=True),
                    mock.patch.object(_KEEPALIVE_POOL, "_get_ssl_context", return_value=client_ssl_ctx),
                ):
                    with self.assertRaises(HttpTransportError) as cm_fc:
                        urllib_http_transport(
                            HttpRequest("https://api.example.invalid/v1/fail", "GET", {}, b"", 3.0)
                        )
                self.assertEqual(cm_fc.exception.retry_kind, "never")
                self.assertIn("unsupported proxy scheme 'https'", str(cm_fc.exception).lower())
                self.assertNotIn("tls-secret", str(cm_fc.exception))
                self.assertEqual(tls_proxy.tls_handshakes, 1)
            finally:
                _KEEPALIVE_POOL.evict_all()
                tls_proxy.stop()

    def test_unsupported_and_malformed_proxies_fail_closed_without_connecting(self) -> None:
        # 1. Route parser & fingerprint unit coverage
        r_default_port = _parse_http_proxy_route("http://proxy.corp")
        r_schemeless = _parse_http_proxy_route("proxy.corp")
        self.assertIsNotNone(r_default_port)
        self.assertEqual(r_default_port, r_schemeless)
        assert r_default_port is not None
        self.assertEqual((r_default_port.host, r_default_port.port), ("proxy.corp", 80))
        self.assertEqual(r_default_port.proxy_key, "http://proxy.corp:80")

        r_v6 = _parse_http_proxy_route("http://[::1]:8080/")
        assert r_v6 is not None
        self.assertEqual((r_v6.host, r_v6.port, r_v6.proxy_key), ("::1", 8080, "http://[::1]:8080"))

        r_auth = _parse_http_proxy_route("http://u%401:p%3Aw@127.0.0.1:8080")
        assert r_auth is not None
        self.assertEqual(
            r_auth.proxy_auth_header,
            "Basic " + base64.b64encode(b"u@1:p:w").decode("ascii"),
        )
        self.assertNotIn("p:w", r_auth.proxy_key)
        self.assertNotIn("p%3Aw", r_auth.proxy_key)
        self.assertNotIn(r_auth.proxy_auth_header, repr(r_auth))

        for non_poolable in (
            "",
            "https://127.0.0.1:8443",
            "socks5://127.0.0.1:1080",
            "socks5h://127.0.0.1:1080",
            "http://",
            "http://:8080",
            "http://127.0.0.1:notaport",
            "http://127.0.0.1:0",
            "http://127.0.0.1:70000",
            "http://[::1:8080",
            "http://bad host:8080",
        ):
            self.assertIsNone(_parse_http_proxy_route(non_poolable), f"expected None for {non_poolable!r}")
        self.assertTrue(_normalize_proxy_fingerprint("http://[::1:8080"))

        # 2. Trap listeners proving ZERO TCP connections are made to either proxy OR origin on fail-closed
        proxy_trap = _LoopbackHttpProxyServer()
        origin_trap = _LoopbackHttpProxyServer()
        try:
            fail_closed_cases = (
                (
                    {"HTTPS_PROXY": f"https://user:TopSecretPass99@127.0.0.1:{proxy_trap.port}"},
                    f"https://127.0.0.1:{origin_trap.port}/v1/x",
                    "unsupported proxy scheme",
                ),
                (
                    {"ALL_PROXY": f"socks5://user:TopSecretPass99@127.0.0.1:{proxy_trap.port}"},
                    f"https://127.0.0.1:{origin_trap.port}/v1/x",
                    "unsupported proxy scheme",
                ),
                (
                    {"HTTPS_PROXY": "http://"},
                    f"https://127.0.0.1:{origin_trap.port}/v1/x",
                    "invalid proxy url",
                ),
                (
                    {"HTTPS_PROXY": "http://user:TopSecretPass99@[::1:8080"},
                    f"https://127.0.0.1:{origin_trap.port}/v1/x",
                    "invalid proxy url",
                ),
                (
                    {"HTTP_PROXY": "http://user:TopSecretPass99@127.0.0.1:notaport"},
                    f"http://127.0.0.1:{origin_trap.port}/v1/x",
                    "invalid proxy url",
                ),
            )
            for proxy_env, target_url, expected_frag in fail_closed_cases:
                env_bad = self._clean_proxy_env(proxy_env)
                with mock.patch.dict(os.environ, env_bad, clear=True):
                    with self.assertRaises(HttpTransportError) as cm_bad:
                        urllib_http_transport(
                            HttpRequest(
                                target_url,
                                "GET",
                                {},
                                b"",
                                timeout_sec=1.0,
                                connect_timeout_sec=0.2,
                            )
                        )
                msg = str(cm_bad.exception)
                self.assertEqual(cm_bad.exception.retry_kind, "never", f"for {proxy_env!r}")
                self.assertIn(expected_frag, msg.lower(), f"for {proxy_env!r}: {msg}")
                if "unsupported proxy scheme" in expected_frag:
                    self.assertIn("HTTP_PROXY/HTTPS_PROXY=http://...", msg)
                    self.assertIn("NO_PROXY", msg)
                self.assertNotIn("TopSecretPass99", msg)
                self.assertNotIn("[::1:8080", msg)
                self.assertNotIn("socks5://", msg)
                self.assertNotIn(f"https://user:", msg)

            self.assertEqual(proxy_trap.tcp_accepts, 0)
            self.assertEqual(origin_trap.tcp_accepts, 0)

            # 3. Dual-protocol env (HTTP_PROXY=http://... + ALL_PROXY=socks5://...) selects scheme-specific
            #    http:// proxy and keeps Keep-Alive working without false rejection!
            env_dual = self._clean_proxy_env(
                {
                    "HTTP_PROXY": f"http://127.0.0.1:{proxy_trap.port}",
                    "ALL_PROXY": "socks5://127.0.0.1:1080",
                }
            )
            with mock.patch.dict(os.environ, env_dual, clear=True):
                r_dual = urllib_http_transport(
                    HttpRequest(f"http://127.0.0.1:{origin_trap.port}/dual", "GET", {}, b"", 2.0)
                )
            self.assertEqual(r_dual.status, 200)
            self.assertEqual(proxy_trap.tcp_accepts, 1)
            self.assertEqual(origin_trap.tcp_accepts, 0)
        finally:
            _KEEPALIVE_POOL.evict_all()
            proxy_trap.stop()
            origin_trap.stop()


class PowerResumeAndDaemonLogRotationTests(unittest.TestCase):
    def tearDown(self) -> None:
        _KEEPALIVE_POOL.evict_all()

    def test_daemon_power_resume_evicts_pools_clears_stale_state_without_toast(self) -> None:
        class _DummyPlatform:
            def __init__(self) -> None:
                self.hud_calls: list[tuple[str, str]] = []
                self.stop_drains: list[bool] = []
                self.last_audio_error = ""

            def start_event_listener(self, cb: object, *, stop_evt: object = None) -> None:
                self._cb = cb

            def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
                del window
                return True

            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(hwnd=777, process="Ghostty", title="active")

            def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
                return hint if (hint and hint.process) else self.get_foreground_window()

            def start_recording(
                self,
                runtime_dir: Path,
                *,
                loopback: bool = False,
                seq_id: int | None = None,
                cancel_token: object = None,
            ) -> None:
                del runtime_dir, loopback, seq_id, cancel_token

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                self.stop_drains.append(bool(drain))
                return b"", "mock_mic"

            def cancel_recording(self) -> None:
                pass

            def beep(self, kind: str) -> None:
                del kind

            def hud(self, state: str, text: str = "", *_a: object, **_kw: object) -> None:
                self.hud_calls.append((state, text))

            def close(self, *, deadline: float | None = None) -> None:
                del deadline

        class _DummyRefiner(BaseRefiner):
            provider_name = "dummy"

            def __init__(self) -> None:
                self.evict_calls = 0

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                return RefinerResult(text=str(asr_input), provider="dummy", model="m")

            def evict_connections(self) -> int:
                self.evict_calls += 1
                return 2

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            plat = _DummyPlatform()
            ref = _DummyRefiner()
            cfg = Config()
            cfg.asr.provider = "openai"
            cfg.refiner.provider = "off"
            cfg.hotkey.debounce_ms = 0
            cfg.audio.tail_drain_sec = 0.0
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td, "XDG_RUNTIME_DIR": str(rt_dir), "OPENAI_API_KEY": "sk-dummy-test"},
                runtime_dir=rt_dir,
                platform=plat,
                refiner=ref,
                paste_settle_sec=0.0,
            )
            c_shared, p_shared = _make_paired_conn("api.openai.com", 443)
            try:
                _KEEPALIVE_POOL.release("https", "api.openai.com", 443, c_shared, proxy_key="")
                daemon._origin_win = ForegroundWindow(hwnd=999, process="WindowsTerminal.exe", title="old")
                daemon._last_trigger_ts = 12345.0
                daemon._clipboard_busy_until = 99999.0
                daemon._recorder_lost_stop_absorbed = True
                daemon._auto_stop_absorbed = True

                log_buf: list[str] = []
                with mock.patch("sys.stderr") as fake_err:
                    fake_err.write.side_effect = log_buf.append
                    daemon._on_platform_event({"event": "power_resume", "ts_ms": 42000})

                # Shared pool evicted and socket closed; refiner pool evicted
                self.assertIsNone(c_shared.sock)
                self.assertEqual(_KEEPALIVE_POOL.evict_all(), 0)
                self.assertEqual(ref.evict_calls, 1)

                # Stale window/hotkey transient state cleared
                self.assertEqual(daemon._origin_win, ForegroundWindow())
                self.assertLess(daemon._last_trigger_ts, 0.0)
                self.assertLess(daemon._clipboard_busy_until, 0.0)
                self.assertFalse(daemon._recorder_lost_stop_absorbed)
                self.assertFalse(daemon._auto_stop_absorbed)

                # Zero HUD / toast noise on idle power_resume
                self.assertEqual(plat.hud_calls, [])
                self.assertIn("power_resume", "".join(log_buf))

                # While actively recording via tap_toggle, power_resume preserves _origin_win,
                # clears debounce & evicts pools, and asynchronously triggers drain=False stop.
                active_win = ForegroundWindow(hwnd=777, process="Ghostty", title="active")
                r_start = daemon.handle_trigger("toggle", window=active_win)
                self.assertTrue(r_start["ok"])
                rec_seq = int(r_start["seq_id"])
                daemon._last_trigger_ts = 555.0
                with mock.patch("sys.stderr"):
                    daemon._on_platform_event({"event": "power_resume", "ts_ms": 50000})
                self.assertLess(daemon._last_trigger_ts, 0.0)
                self.assertEqual(ref.evict_calls, 2)
                with daemon._queue_cv:
                    drained = daemon._queue_cv.wait_for(
                        lambda: (
                            not daemon._recording_active
                            and daemon.state == "idle"
                            and daemon._raw_pending_count_locked() == 0
                            and daemon.last_result.get("seq_id") == rec_seq
                        ),
                        timeout=3.0,
                    )
                self.assertTrue(drained, "tap_toggle power_resume auto-finish did not drain to idle")
                self.assertEqual(plat.stop_drains, [False])
                self.assertEqual(daemon._origin_win, active_win)
            finally:
                c_shared.close()
                p_shared.close()
                daemon.close()

    def test_daemon_ptt_sleep_wake_sequence_stops_recording_and_evicts_pools(self) -> None:
        class _PttWakePlatform:
            def __init__(self) -> None:
                self.rec_started = 0
                self.rec_stopped = 0
                self.hud_calls: list[tuple[str, str]] = []
                self.last_audio_error = ""

            def start_event_listener(self, cb: object, *, stop_evt: object = None) -> None:
                self._cb = cb

            def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
                return True

            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(hwnd=101, process="WindowsTerminal.exe", title="codex")

            def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
                return hint if (hint and hint.process) else self.get_foreground_window()

            def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: object = None) -> None:
                _ = (runtime_dir, loopback, seq_id)
                self.rec_started += 1

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                _ = drain
                self.rec_stopped += 1
                return b"", "mock_mic"

            def cancel_recording(self) -> None:
                pass

            def beep(self, kind: str) -> None:
                _ = kind

            def hud(self, state: str, text: str = "", *_a: object, **_kw: object) -> None:
                self.hud_calls.append((state, text))

            def close(self, *, deadline: float | None = None) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            plat = _PttWakePlatform()
            cfg = Config()
            cfg.asr.provider = "openai"
            cfg.refiner.provider = "off"
            cfg.hotkey.trigger_mode = "ptt"
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td, "XDG_RUNTIME_DIR": str(rt_dir), "OPENAI_API_KEY": "sk-dummy-test"},
                runtime_dir=rt_dir,
                platform=plat,
            )
            c_shared, p_shared = _make_paired_conn("api.openai.com", 443)
            try:
                _KEEPALIVE_POOL.release("https", "api.openai.com", 443, c_shared, proxy_key="")
                # User holds PTT -> starts recording
                daemon._on_platform_event({"event": "ptt_start", "hwnd": 101, "process": "WindowsTerminal.exe", "title": "codex"})
                self.assertEqual(plat.rec_started, 1)
                self.assertTrue(daemon._recording_active)

                # System sleeps & wakes while PTT was held -> shim emits ptt_stop BEFORE power_resume
                hud_before_resume = len(plat.hud_calls)
                with mock.patch("sys.stderr"):
                    daemon._on_platform_event({"event": "ptt_stop", "hwnd": 101, "process": "WindowsTerminal.exe", "title": "codex"})
                    # Wait deterministically for the async empty-audio worker and its commit HUD callback
                    # to finish before snapshotting hud_after_stop so power_resume's zero-HUD contract is race-free.
                    with daemon._queue_cv:
                        drained = daemon._queue_cv.wait_for(
                            lambda: (
                                daemon.state == "idle"
                                and daemon._raw_pending_count_locked() == 0
                                and bool(daemon.last_result)
                            ),
                            timeout=3.0,
                        )
                    self.assertTrue(drained, "ptt_stop async empty-audio worker did not drain to idle")
                    with daemon._hud_lock:
                        pass
                    hud_after_stop = len(plat.hud_calls)
                    daemon._on_platform_event({"event": "power_resume", "ts_ms": 99000})

                self.assertEqual(plat.rec_stopped, 1)
                self.assertFalse(daemon._recording_active)
                self.assertIsNone(c_shared.sock)
                self.assertEqual(_KEEPALIVE_POOL.evict_all(), 0)
                # power_resume itself emits zero extra HUD/toast calls
                self.assertEqual(len(plat.hud_calls), hud_after_stop)
                self.assertGreaterEqual(hud_after_stop, hud_before_resume)
            finally:
                c_shared.close()
                p_shared.close()
                daemon.close()

    @staticmethod
    def _build_test_wav(*, voiced: bool, duration_sec: float = 0.6) -> bytes:
        import array
        import math
        from agent_voice_input.audio_proc import pack_pcm16_mono_wav

        sr = 16000
        n = int(sr * duration_sec)
        samples = array.array("h")
        if voiced:
            for i in range(n):
                val = int(round(10000.0 * math.sin(2.0 * math.pi * 440.0 * i / sr)))
                samples.append(val)
        else:
            samples.extend([0] * n)
        if sys.byteorder != "little":
            samples.byteswap()
        return pack_pcm16_mono_wav(samples.tobytes(), sample_rate=sr)

    def test_daemon_tap_toggle_power_resume_auto_finishes_voiced_audio_and_copies_on_window_switch(
        self,
    ) -> None:
        from agent_voice_input.asr_base import AsrResult
        from agent_voice_input.platform_common import PasteOutcome

        origin_win = ForegroundWindow(hwnd=101, process="Ghostty", title="origin-term")
        other_win = ForegroundWindow(hwnd=202, process="Notes", title="switched-after-wake")
        voiced_wav = self._build_test_wav(voiced=True, duration_sec=0.6)

        class _WakeVoicedPlatform:
            def __init__(self) -> None:
                self.current_win = origin_win
                self.stop_drains: list[bool] = []
                self.deliveries: list[tuple[str, ForegroundWindow, ForegroundWindow]] = []
                self.hud_calls: list[tuple[str, str]] = []
                self.last_audio_error = ""

            def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
                del window
                return True

            def get_foreground_window(self) -> ForegroundWindow:
                return self.current_win

            def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
                return hint if (hint and hint.process) else self.current_win

            def start_recording(
                self,
                runtime_dir: Path,
                *,
                loopback: bool = False,
                seq_id: int | None = None,
                cancel_token: object = None,
            ) -> None:
                del runtime_dir, loopback, seq_id, cancel_token

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                self.stop_drains.append(bool(drain))
                return voiced_wav, "mock_mic"

            def cancel_recording(self) -> None:
                pass

            def deliver_text(
                self,
                text: str,
                origin_window: ForegroundWindow,
                **_kw: object,
            ) -> PasteOutcome:
                cur = self.current_win
                self.deliveries.append((text, origin_window, cur))
                if cur.hwnd != origin_window.hwnd:
                    return PasteOutcome(
                        pasted=False,
                        clipboard=True,
                        reason="focus_changed",
                        fg_process=cur.process,
                    )
                return PasteOutcome(
                    pasted=True,
                    clipboard=True,
                    reason="ok",
                    fg_process=cur.process,
                )

            def beep(self, kind: str) -> None:
                del kind

            def hud(self, state: str, text: str = "", *_a: object, **_kw: object) -> None:
                self.hud_calls.append((state, text))

            def close(self, *, deadline: float | None = None) -> None:
                del deadline

        class _StubAsr:
            provider_name = "stub-asr"

            def __init__(self) -> None:
                self.calls = 0

            def transcribe(self, wav_bytes: bytes, **_kw: object) -> AsrResult:
                del wav_bytes
                self.calls += 1
                return AsrResult(
                    text="hello before sleep",
                    provider="stub-asr",
                    model="m-asr",
                    latency_ms=10,
                )

        class _StubRefiner(BaseRefiner):
            provider_name = "stub-ref"

            def __init__(self) -> None:
                self.calls = 0

            def refine(self, asr_input: object, *_args: object, **_kw: object) -> RefinerResult:
                self.calls += 1
                raw = getattr(asr_input, "text", str(asr_input))
                return RefinerResult(
                    text=f"Refined: {raw}",
                    provider="stub-ref",
                    model="m-ref",
                    latency_ms=10,
                )

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            plat = _WakeVoicedPlatform()
            asr = _StubAsr()
            ref = _StubRefiner()
            cfg = Config()
            cfg.asr.provider = "openai"
            cfg.refiner.provider = "openai"
            cfg.refiner.include_git_status = False
            cfg.hotkey.trigger_mode = "tap_toggle"
            cfg.hotkey.debounce_ms = 0
            cfg.audio.tail_drain_sec = 0.0
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td, "XDG_RUNTIME_DIR": str(rt_dir), "OPENAI_API_KEY": "sk-dummy-test"},
                runtime_dir=rt_dir,
                platform=plat,
                asr_provider=asr,
                refiner=ref,
                paste_settle_sec=0.0,
            )
            try:
                r_start = daemon.handle_trigger("toggle", window=origin_win)
                self.assertTrue(r_start["ok"])
                rec_seq = int(r_start["seq_id"])

                # User wakes on another window (or lock screen) before power_resume arrives
                plat.current_win = other_win
                with mock.patch("sys.stderr"):
                    daemon._on_platform_event({"event": "power_resume", "ts_ms": 60000})

                with daemon._queue_cv:
                    drained = daemon._queue_cv.wait_for(
                        lambda: (
                            not daemon._recording_active
                            and daemon.state == "idle"
                            and daemon._raw_pending_count_locked() == 0
                            and daemon.last_result.get("seq_id") == rec_seq
                        ),
                        timeout=4.0,
                    )
                self.assertTrue(drained, "power_resume voiced auto-finish did not complete")
                with daemon._hud_lock:
                    pass
                self.assertEqual(plat.stop_drains, [False])
                self.assertEqual(asr.calls, 1)
                self.assertEqual(ref.calls, 1)
                self.assertEqual(len(plat.deliveries), 1)
                delivered_text, delivered_origin, delivered_cur = plat.deliveries[0]
                self.assertEqual(delivered_text, "Refined: hello before sleep")
                self.assertEqual(delivered_origin.hwnd, origin_win.hwnd)
                self.assertEqual(delivered_cur.hwnd, other_win.hwnd)
                self.assertEqual(daemon.last_result.get("delivery_status"), "copied")
                self.assertEqual(daemon.last_result.get("paste_reason"), "focus_changed")
                self.assertTrue(any(st == "copied" for st, _ in plat.hud_calls))
            finally:
                daemon.close()

    def test_daemon_tap_toggle_power_resume_discards_silence_without_calling_asr(self) -> None:
        from agent_voice_input.asr_base import AsrResult

        silent_wav = self._build_test_wav(voiced=False, duration_sec=0.6)

        class _WakeSilencePlatform:
            def __init__(self) -> None:
                self.stop_drains: list[bool] = []
                self.hud_calls: list[tuple[str, str]] = []
                self.beeps: list[str] = []
                self.last_audio_error = ""

            def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
                del window
                return True

            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(hwnd=111, process="Ghostty", title="term")

            def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
                return hint if (hint and hint.process) else self.get_foreground_window()

            def start_recording(
                self,
                runtime_dir: Path,
                *,
                loopback: bool = False,
                seq_id: int | None = None,
                cancel_token: object = None,
            ) -> None:
                del runtime_dir, loopback, seq_id, cancel_token

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                self.stop_drains.append(bool(drain))
                return silent_wav, "mock_mic"

            def cancel_recording(self) -> None:
                pass

            def beep(self, kind: str) -> None:
                self.beeps.append(kind)

            def hud(self, state: str, text: str = "", *_a: object, **_kw: object) -> None:
                self.hud_calls.append((state, text))

            def close(self, *, deadline: float | None = None) -> None:
                del deadline

        class _NoCallAsr:
            provider_name = "stub-asr"

            def __init__(self) -> None:
                self.calls = 0

            def transcribe(self, wav_bytes: bytes, **_kw: object) -> AsrResult:
                del wav_bytes
                self.calls += 1
                return AsrResult(
                    text="should-not-run",
                    provider="stub-asr",
                    model="m-asr",
                    latency_ms=10,
                )

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            plat = _WakeSilencePlatform()
            asr = _NoCallAsr()
            cfg = Config()
            cfg.asr.provider = "openai"
            cfg.refiner.provider = "off"
            cfg.hotkey.trigger_mode = "tap_toggle"
            cfg.hotkey.debounce_ms = 0
            cfg.audio.tail_drain_sec = 0.0
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td, "XDG_RUNTIME_DIR": str(rt_dir), "OPENAI_API_KEY": "sk-dummy-test"},
                runtime_dir=rt_dir,
                platform=plat,
                asr_provider=asr,
                paste_settle_sec=0.0,
            )
            try:
                r_start = daemon.handle_trigger("toggle")
                self.assertTrue(r_start["ok"])
                rec_seq = int(r_start["seq_id"])

                with mock.patch("sys.stderr"):
                    daemon._on_platform_event({"event": "power_resume", "ts_ms": 61000})

                with daemon._queue_cv:
                    drained = daemon._queue_cv.wait_for(
                        lambda: (
                            not daemon._recording_active
                            and daemon.state == "idle"
                            and daemon._raw_pending_count_locked() == 0
                            and daemon.last_result.get("seq_id") == rec_seq
                        ),
                        timeout=4.0,
                    )
                self.assertTrue(drained, "power_resume silent auto-finish did not drain to idle")
                with daemon._hud_lock:
                    pass
                self.assertEqual(plat.stop_drains, [False])
                self.assertEqual(asr.calls, 0)
                self.assertEqual(daemon.last_result.get("skipped_reason"), "silence")
                # Normal audio-gate feedback applies on silence (empty toast + stop/error beeps, zero ASR/delivery)
                self.assertTrue(any(st == "empty" for st, _ in plat.hud_calls))
                self.assertIn("stop", plat.beeps)
            finally:
                daemon.close()

    def test_daemon_tap_toggle_power_resume_and_recorder_lost_race_submits_once_and_never_blocks_event_thread(
        self,
    ) -> None:
        from agent_voice_input.asr_base import AsrResult
        from agent_voice_input.platform_common import PasteOutcome

        voiced_wav = self._build_test_wav(voiced=True, duration_sec=0.6)

        class _GatedWakePlatform:
            def __init__(self) -> None:
                self.stop_drains: list[bool] = []
                self.deliveries: list[str] = []
                self.gate_start = False
                self.start_entered = threading.Event()
                self.release_start = threading.Event()
                self.release_start.set()
                self.stop_entered = threading.Event()
                self.release_stop = threading.Event()
                self.hud_calls: list[tuple[str, str]] = []
                self.last_audio_error = ""

            def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
                del window
                return True

            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(hwnd=303, process="Ghostty", title="race-term")

            def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
                return hint if (hint and hint.process) else self.get_foreground_window()

            def start_recording(
                self,
                runtime_dir: Path,
                *,
                loopback: bool = False,
                seq_id: int | None = None,
                cancel_token: object = None,
            ) -> None:
                del runtime_dir, loopback, seq_id, cancel_token
                if self.gate_start:
                    self.start_entered.set()
                    self.release_start.wait(timeout=8.0)

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                self.stop_drains.append(bool(drain))
                self.stop_entered.set()
                self.release_stop.wait(timeout=8.0)
                return voiced_wav, "mock_mic"

            def cancel_recording(self) -> None:
                pass

            def deliver_text(
                self,
                text: str,
                origin_window: ForegroundWindow,
                **_kw: object,
            ) -> PasteOutcome:
                del origin_window
                self.deliveries.append(text)
                return PasteOutcome(pasted=True, clipboard=True, reason="ok", fg_process="Ghostty")

            def beep(self, kind: str) -> None:
                del kind

            def hud(self, state: str, text: str = "", *_a: object, **_kw: object) -> None:
                self.hud_calls.append((state, text))

            def close(self, *, deadline: float | None = None) -> None:
                self.release_start.set()
                self.release_stop.set()
                del deadline

        class _CountingAsr:
            provider_name = "stub-asr"

            def __init__(self) -> None:
                self.calls = 0

            def transcribe(self, wav_bytes: bytes, **_kw: object) -> AsrResult:
                del wav_bytes
                self.calls += 1
                return AsrResult(
                    text="single submission",
                    provider="stub-asr",
                    model="m-asr",
                    latency_ms=10,
                )

        def _sync_capture_lane(d: VoiceInputDaemon) -> None:
            ok, resp, err = d._enqueue_capture_cmd(
                "trigger",
                {"action": "toggle", "expected_seq_id": 999999},
                wait=True,
            )
            self.assertTrue(ok, err)
            assert resp is not None
            self.assertEqual(resp.get("ignored"), "stale_seq")

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            plat = _GatedWakePlatform()
            asr = _CountingAsr()
            cfg = Config()
            cfg.asr.provider = "openai"
            cfg.refiner.provider = "off"
            cfg.hotkey.trigger_mode = "tap_toggle"
            cfg.hotkey.debounce_ms = 0
            cfg.audio.tail_drain_sec = 0.0
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td, "XDG_RUNTIME_DIR": str(rt_dir), "OPENAI_API_KEY": "sk-dummy-test"},
                runtime_dir=rt_dir,
                platform=plat,
                asr_provider=asr,
                paste_settle_sec=0.0,
            )
            try:
                # Case A: power_resume enqueues async stop (never blocks event thread even while
                # stop_recording(drain=False) is blocked), and concurrent recorder_lost is ignored.
                r1 = daemon.handle_trigger("toggle")
                self.assertTrue(r1["ok"])
                seq1 = int(r1["seq_id"])

                t0 = time.monotonic()
                with mock.patch("sys.stderr"):
                    daemon._on_platform_event({"event": "power_resume", "ts_ms": 70000})
                elapsed = time.monotonic() - t0
                # Returned strictly before release_stop was set -> deterministic non-blocking proof.
                self.assertFalse(plat.release_stop.is_set())
                self.assertLess(elapsed, 3.5, f"power_resume blocked event thread for {elapsed:.3f}s")
                self.assertTrue(plat.stop_entered.wait(timeout=5.0), "capture lane did not enter stop_recording")
                daemon._on_recorder_lost_async(seq_id=seq1)
                plat.release_stop.set()
                _sync_capture_lane(daemon)

                with daemon._queue_cv:
                    drained1 = daemon._queue_cv.wait_for(
                        lambda: (
                            not daemon._recording_active
                            and daemon.state == "idle"
                            and daemon._raw_pending_count_locked() == 0
                            and daemon.last_result.get("seq_id") == seq1
                        ),
                        timeout=4.0,
                    )
                self.assertTrue(drained1, "Case A did not drain")
                self.assertEqual(plat.stop_drains, [False])
                self.assertEqual(asr.calls, 1)
                self.assertEqual(len(plat.deliveries), 1)

                # Case B: TRUE dual-enqueue race — park capture lane inside start_recording so BOTH
                # recorder_lost(seq2) and power_resume toggle(expected_seq_id=seq2) are simultaneously
                # queued in _capture_q BEFORE either executes.
                daemon._auto_stop_ts = -1e9
                daemon._recorder_lost_ts = -1e9
                plat.stop_drains.clear()
                plat.deliveries.clear()
                plat.stop_entered.clear()
                plat.release_stop.set()
                plat.gate_start = True
                plat.start_entered.clear()
                plat.release_start.clear()
                asr.calls = 0

                start_res_b: list[dict[str, object]] = []
                th_b = threading.Thread(target=lambda: start_res_b.append(daemon.handle_trigger("toggle")))
                th_b.start()
                self.assertTrue(plat.start_entered.wait(timeout=3.0), "Case B did not enter start_recording")
                with daemon._lock:
                    self.assertTrue(daemon._recording_active)
                    seq2 = daemon._recording_seq_id

                daemon._on_recorder_lost_async(seq_id=seq2)
                t1 = time.monotonic()
                with mock.patch("sys.stderr"):
                    res_pr_b = daemon._handle_power_resume({"event": "power_resume", "ts_ms": 75000})
                # Returned strictly while start_recording is still gated -> deterministic non-blocking proof.
                self.assertFalse(plat.release_start.is_set())
                self.assertLess(time.monotonic() - t1, 3.5)
                self.assertEqual(res_pr_b.get("auto_finish_seq"), seq2)
                with daemon._capture_cv:
                    self.assertEqual(
                        len(daemon._capture_q),
                        2,
                        "Expected both recorder_lost and power_resume stop queued before execution",
                    )

                plat.release_start.set()
                th_b.join(timeout=4.0)
                self.assertFalse(th_b.is_alive())
                self.assertTrue(start_res_b and start_res_b[0]["ok"])
                _sync_capture_lane(daemon)

                with daemon._queue_cv:
                    drained2 = daemon._queue_cv.wait_for(
                        lambda: (
                            not daemon._recording_active
                            and daemon.state == "idle"
                            and daemon._raw_pending_count_locked() == 0
                            and daemon.last_result.get("seq_id") == seq2
                        ),
                        timeout=4.0,
                    )
                self.assertTrue(drained2, "Case B did not drain")
                self.assertEqual(plat.stop_drains, [False])
                self.assertEqual(asr.calls, 1)
                self.assertEqual(len(plat.deliveries), 1)

                # Case C: TRUE dual-enqueue race with max_duration + power_resume, PLUS stale-seq guard
                # ensuring an older power_resume stop delayed into a newer recording never stops seq4.
                daemon._auto_stop_ts = -1e9
                daemon._recorder_lost_ts = -1e9
                plat.stop_drains.clear()
                plat.deliveries.clear()
                plat.start_entered.clear()
                plat.release_start.clear()
                asr.calls = 0

                start_res_c: list[dict[str, object]] = []
                th_c = threading.Thread(target=lambda: start_res_c.append(daemon.handle_trigger("toggle")))
                th_c.start()
                self.assertTrue(plat.start_entered.wait(timeout=3.0), "Case C did not enter start_recording")
                with daemon._lock:
                    seq3 = daemon._recording_seq_id

                daemon._on_max_duration_timeout_async(seq3)
                with mock.patch("sys.stderr"):
                    res_pr_c = daemon._handle_power_resume({"event": "power_resume", "ts_ms": 76000})
                self.assertEqual(res_pr_c.get("auto_finish_seq"), seq3)
                with daemon._capture_cv:
                    self.assertEqual(len(daemon._capture_q), 2)

                plat.release_start.set()
                th_c.join(timeout=4.0)
                self.assertFalse(th_c.is_alive())
                _sync_capture_lane(daemon)
                with daemon._queue_cv:
                    drained3 = daemon._queue_cv.wait_for(
                        lambda: (
                            not daemon._recording_active
                            and daemon.state == "idle"
                            and daemon._raw_pending_count_locked() == 0
                            and daemon.last_result.get("seq_id") == seq3
                        ),
                        timeout=4.0,
                    )
                self.assertTrue(drained3, "Case C did not drain")
                self.assertEqual(len(plat.stop_drains), 1)
                self.assertEqual(asr.calls, 1)
                self.assertEqual(len(plat.deliveries), 1)

                # Delayed stale power_resume stop for seq3 arriving after seq4 has started MUST be ignored
                daemon._auto_stop_ts = -1e9
                plat.gate_start = False
                plat.stop_drains.clear()
                r4 = daemon.handle_trigger("toggle")
                self.assertTrue(r4["ok"])
                seq4 = int(r4["seq_id"])
                self.assertNotEqual(seq4, seq3)
                stale_resp = daemon._enqueue_trigger_cmd(
                    "toggle",
                    expected_seq_id=seq3,
                    stop_reason="power_resume",
                    wait=True,
                )
                self.assertEqual(stale_resp.get("ignored"), "stale_seq")
                self.assertTrue(daemon._recording_active)
                self.assertEqual(daemon._recording_seq_id, seq4)
                self.assertEqual(plat.stop_drains, [])
                daemon.handle_cancel(silent_hud=True)
            finally:
                plat.release_start.set()
                plat.release_stop.set()
                daemon.close()

    def test_daemon_power_resume_does_not_stop_new_recording_started_during_evict(self) -> None:
        evict_entered = threading.Event()
        release_evict = threading.Event()

        class _EvictRacePlatform:
            def __init__(self) -> None:
                self.stop_drains: list[bool] = []
                self.last_audio_error = ""

            def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
                del window
                return True

            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(hwnd=401, process="Ghostty", title="new-rec")

            def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
                return hint if (hint and hint.process) else self.get_foreground_window()

            def start_recording(
                self,
                runtime_dir: Path,
                *,
                loopback: bool = False,
                seq_id: int | None = None,
                cancel_token: object = None,
            ) -> None:
                del runtime_dir, loopback, seq_id, cancel_token

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                self.stop_drains.append(bool(drain))
                return b"", "mock_mic"

            def cancel_recording(self) -> None:
                pass

            def beep(self, kind: str) -> None:
                del kind

            def hud(self, state: str, text: str = "", *_a: object, **_kw: object) -> None:
                del state, text

            def close(self, *, deadline: float | None = None) -> None:
                del deadline

        class _BlockingEvictRefiner(BaseRefiner):
            provider_name = "blocking-evict"

            def refine(self, asr_input: object, *_args: object, **_kw: object) -> RefinerResult:
                return RefinerResult(text=str(asr_input), provider="blocking-evict", model="m", latency_ms=1)

            def evict_connections(self) -> int:
                evict_entered.set()
                release_evict.wait(timeout=5.0)
                return 1

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            plat = _EvictRacePlatform()
            ref = _BlockingEvictRefiner()
            cfg = Config()
            cfg.asr.provider = "openai"
            cfg.refiner.provider = "off"
            cfg.hotkey.trigger_mode = "tap_toggle"
            cfg.hotkey.debounce_ms = 0
            cfg.audio.tail_drain_sec = 0.0
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td, "XDG_RUNTIME_DIR": str(rt_dir), "OPENAI_API_KEY": "sk-dummy-test"},
                runtime_dir=rt_dir,
                platform=plat,
                refiner=ref,
                paste_settle_sec=0.0,
            )
            pr_res: list[dict[str, object]] = []
            try:
                # 1. Start power_resume while daemon is idle; park inside evict_connections()
                def _run_pr() -> None:
                    with mock.patch("sys.stderr"):
                        pr_res.append(daemon._handle_power_resume({"event": "power_resume", "ts_ms": 80000}))

                th_pr = threading.Thread(target=_run_pr)
                th_pr.start()
                self.assertTrue(evict_entered.wait(timeout=3.0), "power_resume did not enter evict_connections")

                # 2. User starts a fresh recording via IPC while evict_connections() is still running
                r_new = daemon.handle_trigger("toggle")
                self.assertTrue(r_new["ok"])
                new_seq = int(r_new["seq_id"])

                # 3. Finish evict_connections() and sync capture lane
                release_evict.set()
                th_pr.join(timeout=4.0)
                self.assertFalse(th_pr.is_alive())
                self.assertEqual(len(pr_res), 1)
                self.assertNotIn("auto_finish_seq", pr_res[0])

                ok_sync, resp_sync, err_sync = daemon._enqueue_capture_cmd(
                    "trigger",
                    {"action": "toggle", "expected_seq_id": 999999},
                    wait=True,
                )
                self.assertTrue(ok_sync, err_sync)
                assert resp_sync is not None
                self.assertEqual(resp_sync.get("ignored"), "stale_seq")

                # Fresh recording MUST remain active and untouched
                self.assertTrue(daemon._recording_active)
                self.assertEqual(daemon._recording_seq_id, new_seq)
                self.assertEqual(plat.stop_drains, [])
                daemon.handle_cancel(silent_hud=True)
            finally:
                release_evict.set()
                daemon.close()

    def test_daemon_power_resume_preserves_auto_stop_and_recorder_lost_absorb_windows(self) -> None:
        evict_entered = threading.Event()
        release_evict = threading.Event()
        block_evict = [False]

        class _AbsorbPlatform:
            def __init__(self) -> None:
                self.stop_calls = 0
                self.start_calls = 0
                self.last_audio_error = ""

            def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
                del window
                return True

            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(hwnd=501, process="Ghostty", title="absorb-term")

            def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
                return hint if (hint and hint.process) else self.get_foreground_window()

            def start_recording(
                self,
                runtime_dir: Path,
                *,
                loopback: bool = False,
                seq_id: int | None = None,
                cancel_token: object = None,
            ) -> None:
                del runtime_dir, loopback, seq_id, cancel_token
                self.start_calls += 1

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                del drain
                self.stop_calls += 1
                return b"", "mock_mic"

            def cancel_recording(self) -> None:
                pass

            def beep(self, kind: str) -> None:
                del kind

            def hud(self, state: str, text: str = "", *_a: object, **_kw: object) -> None:
                del state, text

            def close(self, *, deadline: float | None = None) -> None:
                del deadline

        class _ToggleEvictRefiner(BaseRefiner):
            provider_name = "toggle-evict"

            def refine(self, asr_input: object, *_args: object, **_kw: object) -> RefinerResult:
                return RefinerResult(text=str(asr_input), provider="toggle-evict", model="m", latency_ms=1)

            def evict_connections(self) -> int:
                if block_evict[0]:
                    evict_entered.set()
                    release_evict.wait(timeout=5.0)
                return 1

        now_box = [1000.0]
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            plat = _AbsorbPlatform()
            ref = _ToggleEvictRefiner()
            cfg = Config()
            cfg.asr.provider = "openai"
            cfg.refiner.provider = "off"
            cfg.hotkey.trigger_mode = "tap_toggle"
            cfg.hotkey.debounce_ms = 0
            cfg.audio.tail_drain_sec = 0.0
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td, "XDG_RUNTIME_DIR": str(rt_dir), "OPENAI_API_KEY": "sk-dummy-test"},
                runtime_dir=rt_dir,
                platform=plat,
                refiner=ref,
                clock_fn=lambda: now_box[0],
                paste_settle_sec=0.0,
            )
            try:
                # 1. max_duration finishes while power_resume is inside evict_connections() ->
                #    1.5s auto-stop absorb window MUST survive power_resume!
                r1 = daemon.handle_trigger("toggle")
                self.assertTrue(r1["ok"])
                seq1 = int(r1["seq_id"])

                block_evict[0] = True
                evict_entered.clear()
                release_evict.clear()
                th_pr1 = threading.Thread(
                    target=lambda: daemon._handle_power_resume({"event": "power_resume", "ts_ms": 81000})
                )
                with mock.patch("sys.stderr"):
                    th_pr1.start()
                    self.assertTrue(evict_entered.wait(timeout=3.0))
                    daemon._on_max_duration_timeout(seq1)
                    release_evict.set()
                    th_pr1.join(timeout=4.0)
                self.assertFalse(th_pr1.is_alive())
                # Sync capture lane so the queued power_resume stop (stale_seq) finishes first
                daemon._enqueue_capture_cmd("trigger", {"action": "toggle", "expected_seq_id": 999999}, wait=True)

                now_box[0] += 0.3
                r_tap1 = daemon.handle_trigger("toggle")
                self.assertEqual(r_tap1.get("ignored"), "already_stopped")
                self.assertFalse(daemon._recording_active)
                self.assertEqual(plat.start_calls, 1)

                # 2. recorder_lost finishes while power_resume is inside evict_connections() ->
                #    1.5s recorder_lost absorb window MUST survive power_resume!
                now_box[0] += 5.0
                r2 = daemon.handle_trigger("toggle")
                self.assertTrue(r2["ok"])
                seq2 = int(r2["seq_id"])

                evict_entered.clear()
                release_evict.clear()
                th_pr2 = threading.Thread(
                    target=lambda: daemon._handle_power_resume({"event": "power_resume", "ts_ms": 82000})
                )
                with mock.patch("sys.stderr"):
                    th_pr2.start()
                    self.assertTrue(evict_entered.wait(timeout=3.0))
                    daemon._on_recorder_lost(seq_id=seq2)
                    release_evict.set()
                    th_pr2.join(timeout=4.0)
                self.assertFalse(th_pr2.is_alive())
                daemon._enqueue_capture_cmd("trigger", {"action": "toggle", "expected_seq_id": 999999}, wait=True)

                now_box[0] += 0.3
                r_tap2 = daemon.handle_trigger("toggle")
                self.assertEqual(r_tap2.get("ignored"), "already_stopped")
                self.assertFalse(daemon._recording_active)
                self.assertEqual(plat.start_calls, 2)

                # 3. max_duration finished JUST BEFORE power_resume arrived (within 1.5s) ->
                #    first-lock cleanup MUST preserve the active unexpired 1.5s absorb window!
                now_box[0] += 5.0
                block_evict[0] = False
                r3 = daemon.handle_trigger("toggle")
                self.assertTrue(r3["ok"])
                seq3 = int(r3["seq_id"])
                daemon._on_max_duration_timeout(seq3)
                now_box[0] += 0.2
                with mock.patch("sys.stderr"):
                    daemon._handle_power_resume({"event": "power_resume", "ts_ms": 83000})
                now_box[0] += 0.2
                r_tap3 = daemon.handle_trigger("toggle")
                self.assertEqual(r_tap3.get("ignored"), "already_stopped")
                self.assertFalse(daemon._recording_active)
                self.assertEqual(plat.start_calls, 3)
            finally:
                release_evict.set()
                daemon.close()

    def test_power_resume_bridge_contracts_in_win_and_mac_shims(self) -> None:
        for win_path in list_win_shim_sources():
            win_bytes = win_path.read_bytes()
            self.assertFalse(win_bytes.startswith(b"\xef\xbb\xbf"), f"{win_path.name} must not have UTF-8 BOM")
            self.assertTrue(all(b < 0x80 for b in win_bytes), f"{win_path.name} must stay strictly 7-bit ASCII")

        win_txt = read_win_shim_source()
        for token in (
            "WM_POWERBROADCAST",
            "PBT_APMRESUMEAUTOMATIC",
            "PBT_APMRESUMESUSPEND",
            "RegisterSuspendResumeNotification",
            "UnregisterSuspendResumeNotification",
            "DEVICE_NOTIFY_WINDOW_HANDLE",
            "WTS_SESSION_UNLOCK",
            "IsSessionUnlockWParam",
            "OnSessionUnlock",
            "ScheduleHookReinstallRetry",
            "StopHookRetryTimer",
            "PowerBroadcastWindow",
            "ReinstallKeyboardHook",
            "ResetForPowerResume",
            "PowerResumeDebouncer",
            "RunPowerResumeSelfCheck",
            'event = "power_resume"',
        ):
            self.assertIn(token, win_txt)

        mac_txt = read_mac_shim_source()
        for token in (
            "NSWorkspace.didWakeNotification",
            "resetForPowerResume",
            "refreshAfterWake",
            "PowerResumeDebouncer",
            '"event": "power_resume"',
        ):
            self.assertIn(token, mac_txt)
        # Ensure self-check exits BEFORE registering NSWorkspace.didWakeNotification (headless safety)
        self.assertLess(
            mac_txt.index('if mode == "self-check" { Foundation.exit(runSelfCheck('),
            mac_txt.index("NSWorkspace.didWakeNotification"),
        )
        # Ensure macOS wake observer checks debounce BEFORE resetting hotkey engine
        wake_idx = mac_txt.index("NSWorkspace.didWakeNotification")
        wake_block = mac_txt[wake_idx : wake_idx + 400]
        self.assertLess(
            wake_block.index("powerResumeDebouncer.shouldEmit"),
            wake_block.index("engine.resetForPowerResume()"),
        )

    @unittest.skipIf(os.name == "nt", "POSIX-only: 0600 log mode assertions and symlink backup test")
    def test_daemon_log_rotation_threshold_permissions_diagnose_and_error_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td)
            log_path = rt_dir / "daemon.log"
            backup_path = rt_dir / "daemon.log.1"

            # Below threshold -> no rotation
            log_path.write_text("line-1\n", encoding="utf-8")
            os.chmod(log_path, 0o600)
            self.assertFalse(rotate_daemon_log_if_needed(log_path, max_bytes=256, rebind_stdio=False))
            self.assertFalse(backup_path.exists())

            # Exceed threshold -> rotates to daemon.log.1 with 0600, creates empty 0600 daemon.log
            payload1 = ("INFO first batch line\n" * 20)
            log_path.write_text(payload1, encoding="utf-8")
            os.chmod(log_path, 0o644)
            self.assertTrue(rotate_daemon_log_if_needed(log_path, max_bytes=256, rebind_stdio=False))
            self.assertTrue(log_path.is_file())
            self.assertTrue(backup_path.is_file())
            self.assertEqual(stat.S_IMODE(os.lstat(log_path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.lstat(backup_path).st_mode), 0o600)
            self.assertEqual(log_path.read_text(encoding="utf-8"), "")
            self.assertEqual(backup_path.read_text(encoding="utf-8"), payload1)

            # diagnose tail falls back to daemon.log.1 seamlessly right after rotation while daemon.log is empty
            tail = read_redacted_log_tail(log_path, -1, env={"HOME": td})
            self.assertIn("INFO first batch line", tail)

            # Second rotation replaces daemon.log.1 (keeps only 1 historical backup)
            payload2 = ("INFO second batch line\n" * 20)
            log_path.write_text(payload2, encoding="utf-8")
            self.assertTrue(rotate_daemon_log_if_needed(log_path, max_bytes=256, rebind_stdio=False))
            self.assertEqual(backup_path.read_text(encoding="utf-8"), payload2)
            self.assertFalse((rt_dir / "daemon.log.2").exists())

            # Symlink safety: refuse to rotate when backup is a symlink
            victim = rt_dir / "victim.txt"
            victim.write_text("keep-me", encoding="utf-8")
            backup_path.unlink()
            backup_path.symlink_to(victim)
            log_path.write_text(payload2, encoding="utf-8")
            self.assertFalse(rotate_daemon_log_if_needed(log_path, max_bytes=256, rebind_stdio=False))
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep-me")
            backup_path.unlink()

            # Error resilience 1: os.open ENOSPC leaves original daemon.log intact and rotation recovers later
            log_path.write_text(payload2, encoding="utf-8")
            with mock.patch(
                "agent_voice_input.control_ipc.os.open",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ):
                self.assertFalse(rotate_daemon_log_if_needed(log_path, max_bytes=256, rebind_stdio=False))
            self.assertTrue(log_path.is_file())
            self.assertEqual(log_path.read_text(encoding="utf-8"), payload2)
            self.assertEqual(list(rt_dir.glob(".daemon.log.rotate.*.tmp")), [])

            # Error resilience 2: second os.replace (tmp -> log_path) ENOSPC rolls back backup -> log_path cleanly
            real_replace = os.replace
            replace_calls = [0]

            def _fail_second_replace(src: object, dst: object) -> None:
                replace_calls[0] += 1
                if replace_calls[0] == 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_replace(src, dst)

            with mock.patch("agent_voice_input.control_ipc.os.replace", side_effect=_fail_second_replace):
                self.assertFalse(rotate_daemon_log_if_needed(log_path, max_bytes=256, rebind_stdio=False))
            self.assertTrue(log_path.is_file())
            self.assertEqual(log_path.read_text(encoding="utf-8"), payload2)
            self.assertEqual(list(rt_dir.glob(".daemon.log.rotate.*.tmp")), [])

            # Once ENOSPC clears, subsequent writes & rotation succeed normally
            with open(log_path, "a", encoding="utf-8") as af:
                af.write("recovered-after-enospc\n")
            self.assertTrue(rotate_daemon_log_if_needed(log_path, max_bytes=256, rebind_stdio=False))
            self.assertIn("recovered-after-enospc", backup_path.read_text(encoding="utf-8"))
            self.assertEqual(log_path.read_text(encoding="utf-8"), "")

            # Subprocess verification: real stdout/stderr fd redirected to daemon.log rebinds cleanly on rotation
            sub_log = rt_dir / "sub_daemon.log"
            sub_code = (
                "import sys; from pathlib import Path; "
                "from agent_voice_input.daemon import rotate_daemon_log_if_needed; "
                "p = Path(sys.argv[1]); "
                "print('OLD_LINE_' * 40, file=sys.stderr, flush=True); "
                "rotated = rotate_daemon_log_if_needed(p, max_bytes=128, rebind_stdio=True); "
                "assert rotated is True; "
                "print('NEW_AFTER_ROTATE', file=sys.stderr, flush=True)"
            )
            with open(sub_log, "ab") as lf:
                proc = subprocess.run(
                    [sys.executable, "-c", sub_code, str(sub_log)],
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=lf,
                    env={"PYTHONPATH": str(SRC_DIR)},
                    timeout=10,
                    check=False,
                )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("OLD_LINE_", (rt_dir / "sub_daemon.log.1").read_text(encoding="utf-8"))
            self.assertIn("NEW_AFTER_ROTATE", sub_log.read_text(encoding="utf-8"))
            self.assertNotIn("OLD_LINE_", sub_log.read_text(encoding="utf-8"))

            # Subprocess partial-dup2 failure self-heal: 2nd dup2 (stderr) fails on rotation,
            # then next rotate_daemon_log_if_needed call self-heals stderr back onto primary log
            heal_log = rt_dir / "sub_heal.log"
            heal_code = (
                "import errno, os, sys; from pathlib import Path; from unittest import mock; "
                "from agent_voice_input.daemon import rotate_daemon_log_if_needed; "
                "p = Path(sys.argv[1]); "
                "print('BEFORE_PARTIAL_' * 20, file=sys.stderr, flush=True); "
                "real_dup2 = os.dup2; calls = [0]\n"
                "def _fail_second_dup2(fd, fd2):\n"
                "    calls[0] += 1\n"
                "    if calls[0] == 2:\n"
                "        raise OSError(errno.EBADF, 'simulated partial dup2 failure')\n"
                "    return real_dup2(fd, fd2)\n"
                "with mock.patch('agent_voice_input.control_ipc.os.dup2', side_effect=_fail_second_dup2):\n"
                "    ok1 = rotate_daemon_log_if_needed(p, max_bytes=128, rebind_stdio=True)\n"
                "assert ok1 is False\n"
                "print('STILL_ON_BACKUP', file=sys.stderr, flush=True)\n"
                "ok2 = rotate_daemon_log_if_needed(p, max_bytes=128, rebind_stdio=True)\n"
                "assert ok2 is False\n"
                "print('HEALED_ON_PRIMARY', file=sys.stderr, flush=True)\n"
            )
            with open(heal_log, "ab") as hf:
                proc_h = subprocess.run(
                    [sys.executable, "-c", heal_code, str(heal_log)],
                    stdin=subprocess.DEVNULL,
                    stdout=hf,
                    stderr=hf,
                    env={"PYTHONPATH": str(SRC_DIR)},
                    timeout=10,
                    check=False,
                )
            self.assertEqual(proc_h.returncode, 0)
            self.assertIn("STILL_ON_BACKUP", (rt_dir / "sub_heal.log.1").read_text(encoding="utf-8"))
            self.assertIn("HEALED_ON_PRIMARY", heal_log.read_text(encoding="utf-8"))
            self.assertNotIn("HEALED_ON_PRIMARY", (rt_dir / "sub_heal.log.1").read_text(encoding="utf-8"))


class SessionTrackerShortcutAndBoundedCacheTests(unittest.TestCase):
    def test_session_tracker_o1_unchanged_shortcut_zero_rehash_and_compaction_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            proj = root / "proj"
            home.mkdir()
            rt.mkdir()
            proj.mkdir()

            sid = "aaaa1111-2222-4333-8444-555566667777"
            cl_dir = home / ".claude" / "projects" / "-tmp-proj"
            cl_dir.mkdir(parents=True)
            jsonl_path = cl_dir / f"{sid}.jsonl"

            # Build a sizable (~120 KiB) multi-turn Claude transcript
            pad = "x" * 1000
            lines = [
                json.dumps(
                    {
                        "type": "user",
                        "isSidechain": False,
                        "cwd": str(proj),
                        "message": {"role": "user", "content": f"turn-{i} {pad}"},
                    }
                )
                for i in range(110)
            ]
            jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=root / "empty_proc",
                env={"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)},
                cold_start_fallback="off",
            )
            match = SessionMatch(
                cli="claude",
                session_id=sid,
                jsonl_path=str(jsonl_path),
                cwd=str(proj),
                matched_by="title_tag",
            )

            snap1 = tracker.sync_session(match=match, include_git_info=False)
            assert snap1 is not None
            self.assertEqual(len(snap1.clean_turns), 110)
            self.assertEqual(snap1.byte_offset, jsonl_path.stat().st_size)

            # 2nd and 3rd syncs on unchanged file MUST short-circuit in O(1) with ZERO prefix hashing!
            with (
                mock.patch.object(
                    tracker, "_verify_consumed_prefix", wraps=tracker._verify_consumed_prefix
                ) as spy_verify,
                mock.patch(
                    "agent_voice_input.session_ctx._hash_file_prefix",
                    wraps=__import__("agent_voice_input.session_ctx", fromlist=["_hash_file_prefix"])._hash_file_prefix,
                ) as spy_hash,
            ):
                snap2 = tracker.sync_session(match=match, include_git_info=False)
                snap3 = tracker.sync_session(match=match, include_git_info=False)
                self.assertEqual(spy_verify.call_count, 0)
                self.assertEqual(spy_hash.call_count, 0)
            assert snap2 is not None and snap3 is not None
            self.assertEqual(snap2.byte_offset, snap1.byte_offset)
            self.assertEqual(len(snap3.clean_turns), 110)

            # Appending a new line breaks O(1) shortcut, verifies prefix once, and returns to O(1) after
            with open(jsonl_path, "ab") as f:
                f.write(
                    (
                        json.dumps(
                            {
                                "type": "user",
                                "isSidechain": False,
                                "cwd": str(proj),
                                "message": {"role": "user", "content": "turn-110-appended"},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            snap_app = tracker.sync_session(match=match, include_git_info=False)
            assert snap_app is not None
            self.assertEqual(len(snap_app.clean_turns), 111)
            self.assertEqual(snap_app.clean_turns[-1], ("user", "turn-110-appended"))

            with mock.patch.object(
                tracker, "_verify_consumed_prefix", wraps=tracker._verify_consumed_prefix
            ) as spy_verify_after:
                snap_app_again = tracker.sync_session(match=match, include_git_info=False)
                self.assertEqual(spy_verify_after.call_count, 0)
            assert snap_app_again is not None
            self.assertEqual(len(snap_app_again.clean_turns), 111)

            # Compaction / truncation (shorter rewrite) still resets cleanly
            compacted = (
                json.dumps(
                    {
                        "type": "user",
                        "isSidechain": False,
                        "cwd": str(proj),
                        "message": {"role": "user", "content": "post-compaction-turn"},
                    }
                )
                + "\n"
            )
            jsonl_path.write_text(compacted, encoding="utf-8")
            snap_comp = tracker.sync_session(match=match, include_git_info=False)
            assert snap_comp is not None
            self.assertGreater(snap_comp.generation, snap_app.generation)
            self.assertEqual(list(snap_comp.clean_turns), [("user", "post-compaction-turn")])

            # Same-length in-place overwrite after coarse tick still detects corruption & resets
            old_bytes = jsonl_path.read_bytes()
            new_bytes = old_bytes.replace(b"post-compaction-turn", b"overwritten-same-len")
            self.assertEqual(len(new_bytes), len(old_bytes))
            st_pre = os.stat(jsonl_path)
            with open(jsonl_path, "r+b") as f:
                f.seek(0)
                f.write(new_bytes)
            os.utime(jsonl_path, ns=(st_pre.st_atime_ns, st_pre.st_mtime_ns + 1_000_000))
            snap_ow = tracker.sync_session(match=match, include_git_info=False)
            assert snap_ow is not None
            self.assertGreater(snap_ow.generation, snap_comp.generation)
            self.assertEqual(list(snap_ow.clean_turns), [("user", "overwritten-same-len")])

    def test_session_tracker_bounded_states_and_workspace_caches_lru_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            home.mkdir()
            rt.mkdir()
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=root / "empty_proc",
                env={"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)},
                cold_start_fallback="off",
                max_states=4,
                max_workspace_cache=3,
                git_cache_ttl_sec=60.0,
                repo_files_cache_ttl_sec=60.0,
            )

            matches: list[SessionMatch] = []
            for idx in range(7):
                sid = f"0000000{idx}-1111-4222-8333-444455556666"
                p = root / f"s{idx}.jsonl"
                p.write_text(
                    json.dumps(
                        {
                            "type": "user",
                            "isSidechain": False,
                            "message": {"role": "user", "content": f"hello-{idx}"},
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                matches.append(
                    SessionMatch(
                        cli="claude",
                        session_id=sid,
                        jsonl_path=str(p),
                        cwd=str(root / f"ws{idx}"),
                        matched_by="title_tag",
                    )
                )

            # Sync s0..s3 (fills capacity 4)
            for idx in range(4):
                tracker.sync_session(match=matches[idx], include_git_info=False)
            self.assertEqual(len(tracker._states), 4)

            # Touch s0 via get_state so s1 becomes the LRU victim; pin s1 to verify active-pin protection
            self.assertIsNotNone(tracker.get_state(matches[0].session_key))
            with tracker._lock:
                tracker._pin_state_locked(matches[1].session_key)

            # Sync s4, s5 -> evicts s2 and s3, NEVER evicting pinned s1 or recently touched s0
            tracker.sync_session(match=matches[4], include_git_info=False)
            tracker.sync_session(match=matches[5], include_git_info=False)
            self.assertEqual(len(tracker._states), 4)
            self.assertIn(matches[1].session_key, tracker._states)
            self.assertIn(matches[0].session_key, tracker._states)
            self.assertNotIn(matches[2].session_key, tracker._states)
            self.assertNotIn(matches[3].session_key, tracker._states)

            # Sync s6 while s1 is pinned -> capacity remains 4, s1 stays protected, s0 evicted
            tracker.sync_session(match=matches[6], include_git_info=False)
            self.assertEqual(len(tracker._states), 4)
            self.assertIn(matches[1].session_key, tracker._states)
            self.assertNotIn(matches[0].session_key, tracker._states)

            # Unpin s1 and sync s0 again -> now s1 can be evicted normally
            with tracker._lock:
                tracker._unpin_state_locked(matches[1].session_key)
            tracker.sync_session(match=matches[0], include_git_info=False)
            self.assertEqual(len(tracker._states), 4)
            self.assertNotIn(matches[1].session_key, tracker._states)

            # Workspace caches (_git_cache, _repo_cache, _shallow_cache) stay bounded at max_workspace_cache=3
            with (
                mock.patch(
                    "agent_voice_input.session_ctx.read_git_status_summary",
                    side_effect=lambda cwd, **_kw: (f"status:{cwd}", [Path(cwd).name]),
                ),
                mock.patch(
                    "agent_voice_input.session_ctx.read_repo_structure",
                    side_effect=lambda cwd, **_kw: ([f"src/{Path(cwd).name}.py"], [f"skill-{Path(cwd).name}"]),
                ),
                mock.patch(
                    "agent_voice_input.session_ctx.read_workspace_shallow_files",
                    side_effect=lambda cwd, **_kw: [f"{Path(cwd).name}.md"],
                ),
            ):
                for idx in range(6):
                    ws = str(root / f"ws{idx}")
                    tracker._get_git_info(ws)
                    tracker._get_repo_files(ws)
                    tracker._get_shallow_files(ws)
                self.assertEqual(len(tracker._git_cache), 3)
                self.assertEqual(len(tracker._repo_cache), 3)
                self.assertEqual(len(tracker._shallow_cache), 3)
                self.assertNotIn(str(root / "ws0"), tracker._git_cache)
                self.assertIn(str(root / "ws5"), tracker._git_cache)

    def test_session_tracker_mid_scan_stat_change_does_not_cache_verified_stat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            home.mkdir()
            rt.mkdir()
            sid = "bbbb1111-2222-4333-8444-555566667777"
            p = root / f"{sid}.jsonl"
            p.write_text(
                json.dumps(
                    {
                        "type": "user",
                        "isSidechain": False,
                        "message": {"role": "user", "content": "mid-scan-turn"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=root / "empty_proc",
                env={"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)},
                cold_start_fallback="off",
            )
            match = SessionMatch(
                cli="claude",
                session_id=sid,
                jsonl_path=str(p),
                cwd=str(root),
                matched_by="title_tag",
            )

            # Simulate concurrent equal-length rewrite mid-scan: post_stat.st_mtime_ns != pre_stat.st_mtime_ns
            orig_fstat = os.fstat
            fstat_calls = [0]

            class _MutatedStat:
                def __init__(self, real_st: os.stat_result, bump_ns: int) -> None:
                    self.st_dev = real_st.st_dev
                    self.st_ino = real_st.st_ino
                    self.st_size = real_st.st_size
                    self.st_mtime_ns = real_st.st_mtime_ns + bump_ns
                    self.st_ctime_ns = real_st.st_ctime_ns + bump_ns

            def _mid_scan_fstat(fd: int) -> object:
                fstat_calls[0] += 1
                real_st = orig_fstat(fd)
                return _MutatedStat(real_st, 1_000_000 if fstat_calls[0] >= 2 else 0)

            with mock.patch("agent_voice_input.session_ctx.os.fstat", side_effect=_mid_scan_fstat):
                snap1 = tracker.sync_session(match=match, include_git_info=False)
            assert snap1 is not None
            st_obj = tracker.get_state(match.session_key)
            assert st_obj is not None
            # Mid-scan stat divergence MUST NOT mark verified_stat
            self.assertIsNone(st_obj.verified_stat)

            # Therefore next sync MUST verify consumed prefix instead of O(1) short-circuiting!
            with mock.patch.object(
                tracker, "_verify_consumed_prefix", wraps=tracker._verify_consumed_prefix
            ) as spy_verify:
                snap2 = tracker.sync_session(match=match, include_git_info=False)
                self.assertEqual(spy_verify.call_count, 1)
            assert snap2 is not None
            # After clean unchanged verification, verified_stat is now populated and 3rd sync short-circuits O(1)
            self.assertIsNotNone(st_obj.verified_stat)
            with mock.patch.object(
                tracker, "_verify_consumed_prefix", wraps=tracker._verify_consumed_prefix
            ) as spy_verify2:
                tracker.sync_session(match=match, include_git_info=False)
                self.assertEqual(spy_verify2.call_count, 0)

    def test_remote_etag_request_pins_state_against_lru_eviction_and_falls_back_if_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            home.mkdir()
            rt.mkdir()
            host_cfg = RemoteHostConfig(name="devbox", ssh_target="devbox", timeout_ms=400)
            remote_cfg = RemoteConfig(hosts=(host_cfg,))

            class _FakeRemoteManager:
                def __init__(self) -> None:
                    self.calls: list[dict[str, object]] = []
                    self.hook: object = None

                def fetch_with_budget(
                    self,
                    hcfg: RemoteHostConfig,
                    req_dict: dict[str, object],
                    *,
                    cache_key: tuple[object, ...],
                    budget_ms: int,
                    allow_start_if_missing: bool = True,
                    allow_half_open: bool = False,
                    is_cancelled: object = None,
                    on_result: object = None,
                ) -> dict[str, object]:
                    _ = (hcfg, cache_key, budget_ms, allow_start_if_missing, allow_half_open, is_cancelled, on_result)
                    self.calls.append(dict(req_dict))
                    if callable(self.hook):
                        self.hook(req_dict)
                    if req_dict.get("etag"):
                        return {
                            "ok": True,
                            "cli": "claude",
                            "session_id": "rem-1111",
                            "not_modified": True,
                            "etag": str(req_dict["etag"]),
                            "cwd": "/srv/app",
                        }
                    return {
                        "ok": True,
                        "cli": "claude",
                        "session_id": "rem-1111",
                        "etag": "etag-v2",
                        "cwd": "/srv/app",
                        "turns": [["user", "recovered remote turn"]],
                    }

                def update_config(self, *_a: object, **_kw: object) -> None:
                    pass

                def close(self) -> None:
                    pass

            fake_mgr = _FakeRemoteManager()
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=root / "empty_proc",
                env={"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)},
                remote_cfg=remote_cfg,
                remote_manager=fake_mgr,  # type: ignore[arg-type]
                cold_start_fallback="off",
                max_states=2,
            )

            # Seed remote session with ETag and 2 turns
            rem_state = tracker._apply_remote_probe_response(
                host_cfg,
                {
                    "ok": True,
                    "cli": "claude",
                    "session_id": "rem-1111",
                    "etag": "etag-v1",
                    "cwd": "/srv/app",
                    "turns": [["user", "remote turn 1"], ["assistant", "remote reply 1"]],
                },
            )
            assert rem_state is not None
            rem_key = rem_state.session_key

            # Prepare 3 local sessions to flood LRU (> max_states=2) WHILE ETag probe is in flight
            local_matches: list[SessionMatch] = []
            for idx in range(3):
                lp = root / f"flood_{idx}.jsonl"
                lp.write_text(
                    json.dumps(
                        {
                            "type": "user",
                            "isSidechain": False,
                            "message": {"role": "user", "content": f"flood-{idx}"},
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                local_matches.append(
                    SessionMatch(
                        cli="claude",
                        session_id=f"9999000{idx}-1111-4222-8333-444455556666",
                        jsonl_path=str(lp),
                        cwd=str(root),
                        matched_by="title_tag",
                    )
                )

            def _flood_during_etag(_req: dict[str, object]) -> None:
                for lm in local_matches:
                    tracker.sync_session(match=lm, include_git_info=False)

            fake_mgr.hook = _flood_during_etag
            rem_match = SessionMatch(
                cli="claude",
                session_id="rem-1111",
                jsonl_path="",
                cwd="/srv/app",
                matched_by="remote",
                origin="remote",
                host_name="devbox",
                remote_title="claude [claude:#rem-1111]",
            )
            snap = tracker._sync_remote_match(rem_match, include_git_info=False)
            assert snap is not None
            self.assertEqual(snap.clean_turns, (("user", "remote turn 1"), ("assistant", "remote reply 1")))
            self.assertEqual(len(fake_mgr.calls), 1)
            self.assertEqual(fake_mgr.calls[0]["etag"], "etag-v1")
            # Pin refcount must be cleanly released in finally
            self.assertEqual(tracker._active_state_refs, {})

            # Extreme fallback: if local cached state somehow disappears before not_modified applies,
            # _sync_remote_match retries unconditionally without etag and recovers turns
            fake_mgr.calls.clear()

            def _drop_state_once(req: dict[str, object]) -> None:
                if req.get("etag"):
                    with tracker._lock:
                        tracker._states.pop(rem_key, None)

            fake_mgr.hook = _drop_state_once
            snap_fb = tracker._sync_remote_match(rem_match, include_git_info=False)
            assert snap_fb is not None
            self.assertEqual(snap_fb.clean_turns, (("user", "recovered remote turn"),))
            self.assertEqual(len(fake_mgr.calls), 2)
            self.assertEqual(fake_mgr.calls[0]["etag"], "etag-v1")
            self.assertEqual(fake_mgr.calls[1]["etag"], "")
            self.assertEqual(tracker._active_state_refs, {})

            # Prefetch-with-ETag -> local state evicted BEFORE sync -> sync rebuilds etag=""
            # yet consumes cached prefetched not_modified -> MUST still trigger unconditional refetch!
            with tracker._lock:
                tracker._states.pop(rem_key, None)
            fake_mgr.calls.clear()
            served_cached_nm = [False]
            orig_fetch = fake_mgr.fetch_with_budget

            def _fetch_serving_stale_prefetch_nm(
                hcfg: RemoteHostConfig,
                req_dict: dict[str, object],
                *,
                cache_key: tuple[object, ...],
                budget_ms: int,
                allow_start_if_missing: bool = True,
                allow_half_open: bool = False,
                is_cancelled: object = None,
                on_result: object = None,
            ) -> dict[str, object]:
                if not served_cached_nm[0]:
                    served_cached_nm[0] = True
                    fake_mgr.calls.append(dict(req_dict))
                    return {
                        "ok": True,
                        "cli": "claude",
                        "session_id": "rem-1111",
                        "not_modified": True,
                        "etag": "etag-v2",
                        "cwd": "/srv/app",
                    }
                return orig_fetch(
                    hcfg,
                    req_dict,
                    cache_key=cache_key,
                    budget_ms=budget_ms,
                    allow_start_if_missing=allow_start_if_missing,
                    allow_half_open=allow_half_open,
                    is_cancelled=is_cancelled,
                    on_result=on_result,
                )

            fake_mgr.hook = None
            with mock.patch.object(fake_mgr, "fetch_with_budget", side_effect=_fetch_serving_stale_prefetch_nm):
                snap_prefetch_fb = tracker._sync_remote_match(rem_match, include_git_info=False)
            assert snap_prefetch_fb is not None
            self.assertEqual(snap_prefetch_fb.clean_turns, (("user", "recovered remote turn"),))
            self.assertEqual(len(fake_mgr.calls), 2)
            self.assertEqual(fake_mgr.calls[0]["etag"], "")
            self.assertEqual(fake_mgr.calls[1]["etag"], "")
            self.assertEqual(tracker._active_state_refs, {})


class TransportExceptionSanitizationTests(unittest.TestCase):
    def tearDown(self) -> None:
        _KEEPALIVE_POOL.evict_all()

    def test_sanitize_transport_exception_text_hierarchy_and_urlerror_unwrapping(self) -> None:
        cases = (
            (
                http.client.RemoteDisconnected("RemoteSecretLine123"),
                "remote end closed connection without response",
                "RemoteSecretLine123",
                "transient",
                "transport_eof",
            ),
            (
                http.client.BadStatusLine("HTTP/1.1 200 SampleSecretText"),
                "malformed HTTP status line",
                "SampleSecretText",
                "transient",
                "transport_eof",
            ),
            (
                http.client.UnknownProtocol("LEAK/9.9"),
                "unsupported HTTP protocol version",
                "LEAK/9.9",
                "transient",
                "transport_http",
            ),
            (
                http.client.UnknownTransferEncoding("leak-enc"),
                "unsupported HTTP transfer encoding",
                "leak-enc",
                "transient",
                "transport_http",
            ),
        )
        for exc, expected_msg, secret, expected_rkind, expected_reason in cases:
            for variant in (
                exc,
                urllib.error.URLError(exc),
                urllib.error.URLError(urllib.error.URLError(exc)),
            ):
                with self.subTest(exc=type(exc).__name__, wrapped=type(variant).__name__):
                    sanitized = sanitize_transport_exception_text(variant)
                    self.assertEqual(sanitized, expected_msg)
                    self.assertNotIn(secret, sanitized)
                    self.assertEqual(classify_transport_error(variant), expected_rkind)
                    self.assertEqual(classify_transport_reason(variant), expected_reason)

        # String-reason URLError retains controlled rejection phrase for retry classification
        scheme_err = urllib.error.URLError("Redirection to scheme 'file' is not allowed")
        self.assertIn("is not allowed", sanitize_transport_exception_text(scheme_err))
        self.assertEqual(classify_transport_error(scheme_err), "never")

        # Malformed HTTP protocol exceptions stay "transient" even if upstream status line embeds "is not allowed"
        for proto_exc in (
            http.client.BadStatusLine("HTTP/1.1 200 is not allowed"),
            http.client.RemoteDisconnected("is not allowed"),
            http.client.UnknownProtocol("is not allowed"),
            http.client.UnknownTransferEncoding("is not allowed"),
        ):
            for variant in (
                proto_exc,
                urllib.error.URLError(proto_exc),
                urllib.error.URLError(urllib.error.URLError(proto_exc)),
            ):
                with self.subTest(
                    keyword_poison=type(proto_exc).__name__, wrapped=type(variant).__name__
                ):
                    self.assertEqual(classify_transport_error(variant), "transient")
                    self.assertNotIn("is not allowed", sanitize_transport_exception_text(variant))

        # Non-protocol exceptions keep diagnostic text with proxy userinfo redacted
        os_err = OSError("connect failed via http://alice:ProxyPw9988@proxy.local:3128")
        os_text = sanitize_transport_exception_text(os_err)
        self.assertNotIn("ProxyPw9988", os_text)
        self.assertIn("[REDACTED]", os_text)

    def test_urllib_http_transport_sanitizes_malformed_protocol_and_non_http_redirect(self) -> None:
        raw_responses: list[bytes] = []

        def _serve_raw(srv_sock: socket.socket, payloads: list[bytes]) -> None:
            for payload in payloads:
                try:
                    conn, _ = srv_sock.accept()
                except OSError:
                    break
                with conn:
                    conn.settimeout(2.0)
                    try:
                        conn.recv(4096)
                    except OSError:
                        pass
                    if payload:
                        try:
                            conn.sendall(payload)
                        except OSError:
                            pass

        raw_responses.extend(
            [
                b"GARBAGE SampleSecretText\r\n\r\n",
                b"Access is not allowed on this gateway\r\n\r\n",
                b"HTTP/9.9 200 OK\r\nContent-Length: 0\r\n\r\n",
                b"",
                (
                    b"HTTP/1.1 302 UpstreamReasonSecret\r\n"
                    b"Location: file:///secret/path/private.txt\r\n"
                    b"Content-Length: 0\r\n\r\n"
                ),
                (
                    b"HTTP/1.1 302 UpstreamReasonSecret\r\n"
                    b"Location: file://[private-location]/abc\r\n"
                    b"Content-Length: 0\r\n\r\n"
                ),
            ]
        )

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        port = srv.getsockname()[1]
        srv.settimeout(5.0)
        th = threading.Thread(target=_serve_raw, args=(srv, raw_responses), daemon=True)
        th.start()
        clean_env: dict[str, str] = {"NO_PROXY": "*"}
        try:
            # 1. Malformed status line -> BadStatusLine sanitized
            with self.assertRaises(HttpTransportError) as cm_bad:
                urllib_http_transport(
                    HttpRequest(f"http://127.0.0.1:{port}/bad", "GET", {}, b"", 3.0),
                    env=clean_env,
                )
            self.assertEqual(cm_bad.exception.retry_kind, "transient")
            self.assertEqual(cm_bad.exception.reason, "transport_eof")
            self.assertIn("malformed HTTP status line", str(cm_bad.exception))
            self.assertNotIn("SampleSecretText", str(cm_bad.exception))

            # 1b. Malformed status line containing "is not allowed" -> still transient and sanitized
            with self.assertRaises(HttpTransportError) as cm_bad_kw:
                urllib_http_transport(
                    HttpRequest(f"http://127.0.0.1:{port}/bad-kw", "GET", {}, b"", 3.0),
                    env=clean_env,
                )
            self.assertEqual(cm_bad_kw.exception.retry_kind, "transient")
            self.assertEqual(cm_bad_kw.exception.reason, "transport_eof")
            self.assertIn("malformed HTTP status line", str(cm_bad_kw.exception))
            self.assertNotIn("is not allowed", str(cm_bad_kw.exception))

            # 2. Unknown HTTP protocol version over real socket -> UnknownProtocol sanitized
            with self.assertRaises(HttpTransportError) as cm_proto:
                urllib_http_transport(
                    HttpRequest(f"http://127.0.0.1:{port}/proto", "GET", {}, b"", 3.0),
                    env=clean_env,
                )
            self.assertEqual(cm_proto.exception.retry_kind, "transient")
            self.assertEqual(cm_proto.exception.reason, "transport_http")
            self.assertIn("unsupported HTTP protocol version", str(cm_proto.exception))
            self.assertNotIn("HTTP/9.9", str(cm_proto.exception))

            # 3. Abrupt EOF -> RemoteDisconnected sanitized distinctly from BadStatusLine
            with self.assertRaises(HttpTransportError) as cm_eof:
                urllib_http_transport(
                    HttpRequest(f"http://127.0.0.1:{port}/eof", "GET", {}, b"", 3.0),
                    env=clean_env,
                )
            self.assertEqual(cm_eof.exception.retry_kind, "transient")
            self.assertEqual(cm_eof.exception.reason, "transport_eof")
            self.assertIn("remote end closed connection without response", str(cm_eof.exception))

            # 4. Non-HTTP redirect -> scheme-only message, retains "is not allowed" -> retry_kind="never"
            with self.assertRaises(HttpTransportError) as cm_redir:
                urllib_http_transport(
                    HttpRequest(f"http://127.0.0.1:{port}/redir", "GET", {}, b"", 3.0),
                    env=clean_env,
                )
            self.assertEqual(cm_redir.exception.retry_kind, "never")
            self.assertIn("Redirection to scheme 'file' is not allowed", str(cm_redir.exception))
            self.assertNotIn("UpstreamReasonSecret", str(cm_redir.exception))
            self.assertNotIn("/secret/path", str(cm_redir.exception))
            self.assertNotIn("private.txt", str(cm_redir.exception))

            # 4b. Malformed Location triggering urlparse ValueError -> fixed URLError without raw Location
            with self.assertRaises(HttpTransportError) as cm_redir_bad:
                urllib_http_transport(
                    HttpRequest(f"http://127.0.0.1:{port}/redir-bad", "GET", {}, b"", 3.0),
                    env=clean_env,
                )
            self.assertEqual(cm_redir_bad.exception.retry_kind, "never")
            self.assertIn("is not allowed", str(cm_redir_bad.exception))
            self.assertNotIn("UpstreamReasonSecret", str(cm_redir_bad.exception))
            self.assertNotIn("private-location", str(cm_redir_bad.exception))
            self.assertNotIn("/abc", str(cm_redir_bad.exception))
        finally:
            srv.close()
            th.join(timeout=3.0)

        # 5. UnknownProtocol("LEAK/9.9") and UnknownTransferEncoding("leak-enc") via _execute_keepalive
        for exc_obj, expected_text, secret_tok in (
            (http.client.UnknownProtocol("LEAK/9.9"), "unsupported HTTP protocol version", "LEAK/9.9"),
            (
                http.client.UnknownTransferEncoding("leak-enc"),
                "unsupported HTTP transfer encoding",
                "leak-enc",
            ),
        ):
            with mock.patch(
                "agent_voice_input.http_transport._execute_keepalive",
                side_effect=exc_obj,
            ):
                with self.assertRaises(HttpTransportError) as cm_enc:
                    urllib_http_transport(
                        HttpRequest("https://api.example.com/v1/test", "POST", {}, b"{}", 3.0),
                        env=clean_env,
                    )
            self.assertEqual(cm_enc.exception.retry_kind, "transient")
            self.assertEqual(cm_enc.exception.reason, "transport_http")
            self.assertIn(expected_text, str(cm_enc.exception))
            self.assertNotIn(secret_tok, str(cm_enc.exception))

        # 6. Cancellation takes precedence over protocol error text
        ctok = CancelToken()

        def _cancel_then_bad_status(*args: object, **kwargs: object) -> object:
            del args, kwargs
            ctok.cancel("user_cancel")
            raise http.client.BadStatusLine("HTTP/1.1 200 SampleSecretText")

        with mock.patch(
            "agent_voice_input.http_transport._execute_keepalive",
            side_effect=_cancel_then_bad_status,
        ):
            with self.assertRaises(HttpTransportError) as cm_can:
                urllib_http_transport(
                    HttpRequest(
                        "https://api.example.com/v1/test",
                        "POST",
                        {},
                        b"{}",
                        3.0,
                        cancel_token=ctok,
                    ),
                    env=clean_env,
                )
        self.assertEqual(cm_can.exception.retry_kind, "never")
        self.assertEqual(str(cm_can.exception), "HTTP request cancelled")

    def test_refiner_responses_sanitizes_protocol_errors_direct_proxy_and_probe(self) -> None:
        auth_target = _ResponsesAuthTarget(
            url="https://api.openai.com/v1/responses",
            bearer_token="sk-test",
            identity_key="id-1",
        )

        class _PhaseFailConn:
            def __init__(
                self,
                *,
                header_exc: BaseException | None = None,
                body_exc: BaseException | None = None,
                proxy_raw: str = "",
                proxy_route: object = None,
            ) -> None:
                self.sock = None
                self._aborted = False
                self._avi_proxy_raw = proxy_raw
                self._avi_proxy_route = proxy_route
                self._header_exc = header_exc
                self._body_exc = body_exc

            def connect(self) -> None:
                pass

            def request(self, *args: object, **kwargs: object) -> None:
                del args, kwargs

            def getresponse(self) -> object:
                if self._header_exc is not None:
                    raise self._header_exc
                body_exc = self._body_exc

                class _FakeResp:
                    status = 200
                    headers = {"content-type": "text/event-stream"}
                    chunked = False
                    length = 0
                    will_close = True

                    def readline(self, *args: object, **kwargs: object) -> bytes:
                        del args, kwargs
                        assert body_exc is not None
                        raise body_exc

                    def close(self) -> None:
                        pass

                return _FakeResp()

            def close(self) -> None:
                pass

        protocol_cases = (
            (
                http.client.BadStatusLine("HTTP/1.1 200 SampleSecretText"),
                "malformed HTTP status line",
                "SampleSecretText",
                "transport_eof",
            ),
            (
                http.client.RemoteDisconnected("RemoteSecretLine123"),
                "remote end closed connection without response",
                "RemoteSecretLine123",
                "transport_eof",
            ),
            (
                http.client.UnknownProtocol("LEAK/9.9"),
                "unsupported HTTP protocol version",
                "LEAK/9.9",
                "transport_http",
            ),
            (
                http.client.UnknownTransferEncoding("leak-enc"),
                "unsupported HTTP transfer encoding",
                "leak-enc",
                "transport_http",
            ),
        )

        # 1. Direct (no proxy) and proxied paths in both header and body phases
        proxy_secret = "ProxySecret_7744!"
        proxy_url = f"http://alice:{proxy_secret}@proxy.corp.local:3128"
        for use_proxy in (False, True):
            env = {"OPENAI_API_KEY": "sk-test"}
            if use_proxy:
                env["HTTPS_PROXY"] = proxy_url
            ref = OpenAIResponsesRefiner(Config(), env=env)
            try:
                route = (
                    ref._pool._resolve_proxy_route("https", "api.openai.com", 443)[0]
                    if use_proxy
                    else None
                )
                for phase in ("header", "body"):
                    for exc, expected_msg, secret, expected_reason in protocol_cases:
                        with self.subTest(
                            use_proxy=use_proxy, phase=phase, exc=type(exc).__name__
                        ):
                            conn = _PhaseFailConn(
                                header_exc=(exc if phase == "header" else None),
                                body_exc=(exc if phase == "body" else None),
                                proxy_raw=(proxy_url if use_proxy else ""),
                                proxy_route=route,
                            )
                            with mock.patch.object(
                                ref, "_acquire_conn", return_value=(conn, False)
                            ):
                                with self.assertRaises(HttpTransportError) as cm:
                                    ref._execute_streaming_attempt(
                                        auth_target=auth_target,
                                        session_uuid="sess-1",
                                        body_bytes=b"{}",
                                        req_timeout=2.0,
                                        wall_deadline=None,
                                        secrets=(),
                                        eff_cancelled=lambda: False,
                                        measure_init=False,
                                        t_init_start=0.0,
                                    )
                            self.assertEqual(cm.exception.retry_kind, "transient")
                            self.assertEqual(cm.exception.reason, expected_reason)
                            self.assertEqual(str(cm.exception), expected_msg)
                            self.assertNotIn(secret, str(cm.exception))
                            self.assertNotIn(proxy_secret, str(cm.exception))
            finally:
                ref.close()

        # 2. Direct reused-connection stale retry on RemoteDisconnected/BadStatusLine is preserved
        ref_stale = OpenAIResponsesRefiner(Config(), env={"OPENAI_API_KEY": "sk-test"})
        try:
            attempts = [0]

            class _OkConn(_PhaseFailConn):
                def getresponse(self) -> object:
                    class _OkResp:
                        status = 200
                        headers = {"content-type": "text/event-stream"}
                        chunked = False
                        length = 0
                        will_close = True

                        def __init__(self) -> None:
                            self._lines = iter(
                                [
                                    b'data: {"type":"response.output_text.delta","delta":"cleaned"}\n',
                                    b"\n",
                                    b'data: {"type":"response.completed","response":{"status":"completed"}}\n',
                                    b"\n",
                                    b"",
                                ]
                            )

                        def readline(self, *args: object, **kwargs: object) -> bytes:
                            del args, kwargs
                            return next(self._lines, b"")

                        def close(self) -> None:
                            pass

                    return _OkResp()

            def _acq_stale(*args: object, **kwargs: object) -> tuple[object, bool]:
                del args, kwargs
                attempts[0] += 1
                if attempts[0] == 1:
                    return (
                        _PhaseFailConn(
                            header_exc=http.client.RemoteDisconnected("StaleSecretDrop")
                        ),
                        True,
                    )
                return _OkConn(), False

            with mock.patch.object(ref_stale, "_acquire_conn", side_effect=_acq_stale):
                out_txt, _, _ = ref_stale._execute_streaming_attempt(
                    auth_target=auth_target,
                    session_uuid="sess-stale",
                    body_bytes=b"{}",
                    req_timeout=2.0,
                    wall_deadline=None,
                    secrets=(),
                    eff_cancelled=lambda: False,
                    measure_init=False,
                    t_init_start=0.0,
                )
            self.assertEqual(out_txt, "cleaned")
            self.assertEqual(attempts[0], 2)
        finally:
            ref_stale.close()

        # 3. Direct refine() + probe_live_inference() never leak raw status line text
        cfg = Config()
        cfg.refiner.provider = "openai"
        cfg.refiner.max_retries = 1
        ref_e2e = OpenAIResponsesRefiner(
            cfg,
            env={"OPENAI_API_KEY": "sk-test"},
            sleep_fn=lambda _: None,
        )
        try:
            bad_calls = [0]

            def _acq_bad(*args: object, **kwargs: object) -> tuple[object, bool]:
                del args, kwargs
                bad_calls[0] += 1
                return (
                    _PhaseFailConn(
                        header_exc=http.client.BadStatusLine("HTTP/1.1 200 SampleSecretText")
                    ),
                    False,
                )

            with mock.patch.object(ref_e2e, "_acquire_conn", side_effect=_acq_bad):
                res = ref_e2e.refine("hello world")
            # Transient classification preserved -> 1 initial + 1 retry = 2 calls
            self.assertEqual(bad_calls[0], 2)
            self.assertEqual(res.used_fallback, "asr_draft")
            self.assertEqual(res.retries, 1)
            self.assertIn("malformed HTTP status line", res.warning)
            self.assertNotIn("SampleSecretText", res.warning)

            # probe_live_inference fallback handler also sanitizes raw protocol errors
            with mock.patch.object(
                ref_e2e,
                "_execute_streaming_attempt",
                side_effect=http.client.UnknownProtocol("LEAK/9.9"),
            ):
                status, _, detail = ref_e2e.probe_live_inference(timeout_sec=3.0)
            self.assertEqual(status, "FAIL")
            self.assertIn("unsupported HTTP protocol version", detail)
            self.assertNotIn("LEAK/9.9", detail)
        finally:
            ref_e2e.close()


class SleepHibernateResilienceTests(unittest.TestCase):
    """Offline tests covering the 9 sleep/Modern Standby/hibernate wake resilience fixes."""

    def test_transport_dns_and_windows_wsa_transient_classification(self) -> None:
        import socket as _sock
        import ssl as _ssl
        import urllib.error

        from agent_voice_input.http_transport import (
            classify_transport_error,
            classify_transport_reason,
        )

        # Wake-from-sleep DNS errors on Windows (11001), macOS (8), Linux (EAI_AGAIN/EAI_NONAME)
        for err in (
            _sock.gaierror(11001, "getaddrinfo failed"),
            _sock.gaierror(8, "nodename nor servname provided, or not known"),
            _sock.gaierror(getattr(_sock, "EAI_AGAIN", 2), "Temporary failure in name resolution"),
            urllib.error.URLError(_sock.gaierror(11001, "getaddrinfo failed")),
        ):
            self.assertEqual(classify_transport_error(err), "transient", f"expected transient for {err!r}")
            self.assertEqual(classify_transport_reason(err), "transport_dns")

        # Windows Winsock unreachable errnos (10050/10051/10064/10065)
        for wsa_code in (10050, 10051, 10064, 10065):
            os_err = OSError(wsa_code, f"WinError {wsa_code}")
            self.assertEqual(classify_transport_error(os_err), "transient", f"WSA {wsa_code}")
            self.assertEqual(classify_transport_reason(os_err), "transport_unreachable")
            self.assertEqual(
                classify_transport_error(urllib.error.URLError(os_err)), "transient"
            )

        # Windows WSAETIMEDOUT (10060)
        wsa_to = OSError(10060, "WinError 10060")
        self.assertEqual(classify_transport_error(wsa_to), "transient")
        self.assertEqual(classify_transport_reason(wsa_to), "transport_timeout")

        # Permanent TLS / URL errors remain "never"
        self.assertEqual(
            classify_transport_error(_ssl.SSLCertVerificationError(1, "cert verify failed")),
            "never",
        )
        self.assertEqual(classify_transport_error(http.client.InvalidURL("bad")), "never")

    def test_codex_cli_and_agy_worker_dual_clock_sleep_eviction_and_fast_evict(self) -> None:
        from agent_voice_input.refiner_agy import AgyRefiner
        from agent_voice_input.refiner_codex_cli import CodexCliRefiner

        class _FakeWorker:
            def __init__(
                self,
                *,
                bin_path: str,
                workdir: Path,
                mono: float,
                wall: float,
                codex: bool,
            ) -> None:
                self.handshake_done = True
                self.codex_bin = bin_path
                self.empty_dir = workdir
                self.agy_bin = bin_path
                self.workdir = workdir
                self.epoch = 1
                self.last_active_mono = mono
                self.last_active_wall = wall
                self.stop_calls: list[bool] = []
                self.abort_calls = 0
                self._alive = True
                self.config_fresh_for_next_thread = False
                self._codex = codex
                self.stop_entered = threading.Event()
                self.stop_release: threading.Event | None = None
                self.stop_released_cleanly: bool | None = None
                self.stop_done = threading.Event()

            def is_alive(self) -> bool:
                return self._alive

            def drain_idle_events(self) -> bool:
                return self._alive

            def clear_stderr(self) -> None:
                pass

            def abort(self) -> None:
                self.abort_calls += 1

            def stop(self, *, fast: bool = False) -> bool:
                self.stop_calls.append(bool(fast))
                self.stop_entered.set()
                if self.stop_release is not None:
                    self.stop_released_cleanly = self.stop_release.wait(timeout=8.0)
                self._alive = False
                self.stop_done.set()
                return True

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            mono_now = [1000.0]
            wall_now = [1700000000.0]

            # 1. CodexCliRefiner (shared by text & audio_mode=True single-hop)
            for audio_mode in (False, True):
                cfg = Config()
                cfg.refiner.provider = "codex-cli"
                ref = CodexCliRefiner(
                    cfg,
                    env={"HOME": td},
                    runtime_dir=td_path / f"rt_codex_{int(audio_mode)}",
                    clock_fn=lambda: mono_now[0],
                    wall_clock_fn=lambda: wall_now[0],
                    idle_ttl_sec=3600.0,
                    audio_mode=audio_mode,
                )
                try:
                    w = _FakeWorker(
                        bin_path="/usr/bin/codex",
                        workdir=td_path,
                        mono=1000.0,
                        wall=1700000000.0,
                        codex=True,
                    )
                    # Normal 10s progress -> fresh
                    mono_now[0] = 1010.0
                    wall_now[0] = 1700000010.0
                    self.assertFalse(ref._is_worker_stale(w))  # type: ignore[arg-type]

                    # Sleep/hibernate drift: wall jumped +25s while mono moved +1s -> stale
                    mono_now[0] = 1011.0
                    wall_now[0] = 1700000035.0
                    self.assertTrue(ref._is_worker_stale(w))  # type: ignore[arg-type]

                    # Reverse wall-clock jump >= 15s -> stale
                    mono_now[0] = 1010.0
                    wall_now[0] = 1699999980.0
                    self.assertTrue(ref._is_worker_stale(w))  # type: ignore[arg-type]

                    # Monotonic regression -> stale
                    mono_now[0] = 999.0
                    wall_now[0] = 1700000000.0
                    self.assertTrue(ref._is_worker_stale(w))  # type: ignore[arg-type]

                    # Wall-clock TTL expiry (e.g. 2h hibernate where both clocks moved) -> stale
                    mono_now[0] = 5000.0
                    wall_now[0] = 1700004000.0
                    self.assertTrue(ref._is_worker_stale(w))  # type: ignore[arg-type]

                    # Reuse path discards stale worker with fast=True and attempts cold spawn
                    mono_now[0] = 1002.0
                    wall_now[0] = 1700000060.0
                    ref._worker = w  # type: ignore[assignment]

                    class _SpawnProbe(RuntimeError):
                        pass

                    with mock.patch.object(ref, "_spawn_worker", side_effect=_SpawnProbe("cold_spawn")):
                        with self.assertRaises(_SpawnProbe):
                            ref._run_app_server_session(
                                codex_bin="/usr/bin/codex",
                                empty_dir=td_path,
                                timeout_sec=5.0,
                                turn_text_builder=None,
                            )
                    self.assertEqual(w.stop_calls, [True])
                    self.assertIsNone(ref._worker)

                    # P1-2: evict_connections() returns immediately on a slow-stopping worker
                    # (never blocking the hotkey event thread) and close() converges the bg thread.
                    w2 = _FakeWorker(
                        bin_path="/usr/bin/codex",
                        workdir=td_path,
                        mono=1002.0,
                        wall=1700000060.0,
                        codex=True,
                    )
                    w2.stop_release = threading.Event()
                    ref._worker = w2  # type: ignore[assignment]
                    ref._worker_busy = False
                    ref._worker_is_prewarm = False
                    self.assertEqual(ref.evict_connections(), 1)
                    # Returned before w2.stop_release was set -> strictly non-blocking eviction.
                    self.assertFalse(w2.stop_done.is_set())
                    self.assertIsNone(ref._worker)
                    self.assertTrue(w2.stop_entered.wait(timeout=2.0))
                    self.assertFalse(w2.stop_done.is_set())
                    self.assertEqual(w2.stop_calls, [True])
                    self.assertEqual(w2.abort_calls, 0)

                    # Also verify prewarming worker calls abort() + stop(fast=True) asynchronously.
                    w_pw = _FakeWorker(
                        bin_path="/usr/bin/codex",
                        workdir=td_path,
                        mono=1002.0,
                        wall=1700000060.0,
                        codex=True,
                    )
                    ref._worker = w_pw  # type: ignore[assignment]
                    ref._worker_busy = True
                    ref._worker_is_prewarm = True
                    self.assertEqual(ref.evict_connections(), 1)
                    self.assertTrue(w_pw.stop_done.wait(timeout=2.0))
                    self.assertEqual(w_pw.abort_calls, 1)
                    self.assertEqual(w_pw.stop_calls, [True])

                    # P2-3: Run close() on a dedicated thread and prove it stays blocked until w2.stop_release is set.
                    close_started = threading.Event()
                    close_done = threading.Event()
                    w2_done_on_close_return: list[bool] = []

                    def _run_codex_close() -> None:
                        close_started.set()
                        ref.close()
                        w2_done_on_close_return.append(w2.stop_done.is_set())
                        close_done.set()

                    close_th = threading.Thread(target=_run_codex_close, daemon=True)
                    close_th.start()
                    self.assertTrue(close_started.wait(timeout=2.0))
                    dl_closed = time.monotonic() + 2.0
                    while time.monotonic() < dl_closed and not ref._closed:
                        time.sleep(0.005)
                    self.assertTrue(ref._closed)
                    self.assertFalse(close_done.is_set())
                    self.assertFalse(w2.stop_done.is_set())
                    w2.stop_release.set()
                    self.assertTrue(close_done.wait(timeout=2.0))
                    close_th.join(timeout=2.0)
                    self.assertTrue(w2.stop_released_cleanly)
                    self.assertTrue(w2.stop_done.is_set())
                    self.assertEqual(w2_done_on_close_return, [True])
                    self.assertEqual(len(ref._bg_stop_threads), 0)

                    # Closed refiner evict_connections() falls back to bounded inline reap.
                    w_closed = _FakeWorker(
                        bin_path="/usr/bin/codex",
                        workdir=td_path,
                        mono=1002.0,
                        wall=1700000060.0,
                        codex=True,
                    )
                    ref._worker = w_closed  # type: ignore[assignment]
                    ref._worker_busy = False
                    ref._worker_is_prewarm = False
                    self.assertEqual(ref.evict_connections(), 1)
                    self.assertEqual(w_closed.stop_calls, [True])
                finally:
                    ref.close()

            # 2. AgyRefiner dual-clock drift + fast evict
            cfg_agy = Config()
            cfg_agy.refiner.provider = "agy"
            agy = AgyRefiner(
                cfg_agy,
                env={"HOME": td},
                runtime_dir=td_path / "rt_agy",
                clock_fn=lambda: mono_now[0],
                wall_clock_fn=lambda: wall_now[0],
                idle_ttl_sec=3600.0,
            )
            try:
                mono_now[0] = 2000.0
                wall_now[0] = 1700010000.0
                aw = _FakeWorker(
                    bin_path="/usr/bin/agy",
                    workdir=td_path,
                    mono=2000.0,
                    wall=1700010000.0,
                    codex=False,
                )
                mono_now[0] = 2005.0
                wall_now[0] = 1700010005.0
                self.assertFalse(agy._is_worker_stale(aw))  # type: ignore[arg-type]

                # Sleep drift: wall jumped +40s while mono only +1s
                mono_now[0] = 2006.0
                wall_now[0] = 1700010045.0
                self.assertTrue(agy._is_worker_stale(aw))  # type: ignore[arg-type]

                # Monotonic regression -> stale
                mono_now[0] = 1999.0
                self.assertTrue(agy._is_worker_stale(aw))  # type: ignore[arg-type]

                # TTL expiry -> stale
                mono_now[0] = 6000.0
                wall_now[0] = 1700014000.0
                self.assertTrue(agy._is_worker_stale(aw))  # type: ignore[arg-type]

                # Reuse path discards stale worker with fast=True and triggers cold spawn
                mono_now[0] = 2006.0
                wall_now[0] = 1700010045.0
                agy._worker = aw  # type: ignore[assignment]

                class _AgySpawnProbe(RuntimeError):
                    pass

                with mock.patch.object(agy, "_spawn_worker", side_effect=_AgySpawnProbe("cold_agy")):
                    with self.assertRaises(_AgySpawnProbe):
                        agy._run_acp_session(
                            agy_bin="/usr/bin/agy",
                            workdir=td_path,
                            timeout_sec=5.0,
                            prompt_text=None,
                        )
                self.assertEqual(aw.stop_calls, [True])
                self.assertIsNone(agy._worker)

                # P1-2: evict_connections() returns immediately on a slow-stopping agy worker
                # and close() converges the background reaper thread cleanly.
                aw2 = _FakeWorker(
                    bin_path="/usr/bin/agy",
                    workdir=td_path,
                    mono=2006.0,
                    wall=1700010045.0,
                    codex=False,
                )
                aw2.stop_release = threading.Event()
                agy._worker = aw2  # type: ignore[assignment]
                agy._worker_busy = False
                agy._worker_is_prewarm = False
                self.assertEqual(agy.evict_connections(), 1)
                # Returned before aw2.stop_release was set -> strictly non-blocking eviction.
                self.assertFalse(aw2.stop_done.is_set())
                self.assertIsNone(agy._worker)
                self.assertTrue(aw2.stop_entered.wait(timeout=2.0))
                self.assertFalse(aw2.stop_done.is_set())
                self.assertEqual(aw2.stop_calls, [True])
                self.assertEqual(aw2.abort_calls, 0)

                agy_close_started = threading.Event()
                agy_close_done = threading.Event()
                aw2_done_on_close_return: list[bool] = []

                def _run_agy_close() -> None:
                    agy_close_started.set()
                    agy.close()
                    aw2_done_on_close_return.append(aw2.stop_done.is_set())
                    agy_close_done.set()

                agy_close_th = threading.Thread(target=_run_agy_close, daemon=True)
                agy_close_th.start()
                self.assertTrue(agy_close_started.wait(timeout=2.0))
                dl_agy_closed = time.monotonic() + 2.0
                while time.monotonic() < dl_agy_closed and not agy._closed:
                    time.sleep(0.005)
                self.assertTrue(agy._closed)
                self.assertFalse(agy_close_done.is_set())
                self.assertFalse(aw2.stop_done.is_set())
                aw2.stop_release.set()
                self.assertTrue(agy_close_done.wait(timeout=2.0))
                agy_close_th.join(timeout=2.0)
                self.assertTrue(aw2.stop_released_cleanly)
                self.assertTrue(aw2.stop_done.is_set())
                self.assertEqual(aw2_done_on_close_return, [True])
                self.assertEqual(len(agy._bg_stop_threads), 0)

                # Closed refiner evict_connections() reaps inline without spawning a thread.
                aw_closed = _FakeWorker(
                    bin_path="/usr/bin/agy",
                    workdir=td_path,
                    mono=2006.0,
                    wall=1700010045.0,
                    codex=False,
                )
                agy._worker = aw_closed  # type: ignore[assignment]
                agy._worker_busy = False
                agy._worker_is_prewarm = False
                self.assertEqual(agy.evict_connections(), 1)
                self.assertEqual(aw_closed.stop_calls, [True])
            finally:
                agy.close()

    def test_shim_respawn_exhausted_then_daemon_idle_slow_recovery(self) -> None:
        from agent_voice_input.platform_common import JsonlShimMixin

        # Default respawn schedule extends through 15s and 30s slow retries
        self.assertGreaterEqual(len(JsonlShimMixin._shim_respawn_delays), 7)
        self.assertEqual(JsonlShimMixin._shim_respawn_delays[-2:], (15.0, 30.0))

        class _FakeProc:
            def poll(self) -> int | None:
                return None

        class _RecoverableShimPlatform(JsonlShimMixin):
            _shim_respawn_delays = (0.005, 0.005)

            def __init__(self) -> None:
                self.cfg = Config()
                self.env = {}
                self._init_shim_bridge()
                self._on_event = lambda _msg: None
                self.ensure_calls = 0
                self.allow_recover = False
                self.recovered_evt = threading.Event()
                self.exhausted_evt = threading.Event()

            def _ensure_shim(
                self,
                *,
                ignore_cooldown: bool = False,
                stop_evt: threading.Event | None = None,
            ) -> bool:
                _ = ignore_cooldown
                if self._is_respawn_stopped(stop_evt):
                    return False
                self.ensure_calls += 1
                if not self.allow_recover:
                    if self.ensure_calls % len(self._shim_respawn_delays) == 0:
                        self.exhausted_evt.set()
                    return False
                with self._shim_lock:
                    self._shim = _FakeProc()  # type: ignore[assignment]
                    self._spawned_shim = self._shim
                    self._spawned_ready = True
                self.recovered_evt.set()
                return True

            def start_event_listener(
                self, cb: object, *, stop_evt: threading.Event | None = None
            ) -> None:
                self._listener_stop_evt = stop_evt
                self._on_event = cb  # type: ignore[assignment]

            def close(self, *, deadline: float | None = None) -> None:
                _ = deadline
                self._closed = True
                self._close_evt.set()
                self._respawn_stop_evt.set()

        def _wait_respawn_idle(target_plat: JsonlShimMixin) -> None:
            dl = time.monotonic() + 3.0
            while time.monotonic() < dl:
                with target_plat._shim_lock:
                    if not target_plat._respawn_scheduled:
                        return
                time.sleep(0.01)
            self.fail("background respawn did not become idle in time")

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            now_box = [100.0]
            plat = _RecoverableShimPlatform()
            cfg = Config()
            cfg.asr.provider = "openai"
            cfg.refiner.provider = "off"
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td, "XDG_RUNTIME_DIR": str(rt_dir), "OPENAI_API_KEY": "sk-dummy"},
                runtime_dir=rt_dir,
                platform=plat,  # type: ignore[arg-type]
                clock_fn=lambda: now_box[0],
            )
            try:
                plat.start_event_listener(lambda _m: None, stop_evt=daemon._stop_evt)

                # 1. Exhaust initial burst retries while bridge cannot come back yet
                plat._schedule_respawn_if_needed()
                self.assertTrue(plat.exhausted_evt.wait(timeout=3.0))
                _wait_respawn_idle(plat)
                self.assertFalse(plat.is_shim_ok())
                self.assertEqual(plat.ensure_calls, 2)

                # 2. First idle recovery check triggers another recovery pass while STILL dead;
                #    keep allow_recover=False so we can genuinely test the 30s throttle on a dead shim.
                plat.exhausted_evt.clear()
                self.assertTrue(daemon._maybe_recover_shim())
                self.assertTrue(plat.exhausted_evt.wait(timeout=3.0))
                _wait_respawn_idle(plat)
                self.assertFalse(plat.is_shim_ok())
                self.assertEqual(plat.ensure_calls, 4)

                # Throttled within 30s WHILE SHIM IS STILL DEAD (deleting throttle fails this)
                now_box[0] = 110.0
                self.assertFalse(daemon._maybe_recover_shim())
                self.assertFalse(plat._respawn_scheduled)
                self.assertEqual(plat.ensure_calls, 4)

                # After 30s while still dead -> triggers slow recovery and restores bridge
                now_box[0] = 135.0
                plat.allow_recover = True
                self.assertTrue(daemon._maybe_recover_shim())
                self.assertTrue(plat.recovered_evt.wait(timeout=3.0))
                _wait_respawn_idle(plat)
                self.assertTrue(plat.is_shim_ok())

                # After 30s when shim is healthy -> no-op returns False
                now_box[0] = 170.0
                self.assertFalse(daemon._maybe_recover_shim())

                # When shim is disabled -> no-op returns False
                plat._shim = None
                plat._shim_disabled = True
                now_box[0] = 210.0
                self.assertFalse(daemon._maybe_recover_shim())
                plat._shim_disabled = False

                # 3. P2-1: Shutdown window blocks in-flight background respawn BEFORE platform.close()
                plat._shim = None
                # Generous delay so busy CI preemption cannot elapse before begin_shutdown();
                # begin_shutdown() wakes _respawn_stop_evt immediately (<1ms).
                plat._shim_respawn_delays = (5.0, 5.0)
                plat.allow_recover = True
                calls_before_stop = plat.ensure_calls
                plat._schedule_respawn_if_needed()
                self.assertTrue(plat._respawn_scheduled)
                # Simulate daemon shutdown start (stop_evt + begin_shutdown) while platform._closed is still False
                daemon._stop_evt.set()
                plat.begin_shutdown()
                _wait_respawn_idle(plat)
                self.assertFalse(plat._closed)
                self.assertEqual(plat.ensure_calls, calls_before_stop)
                self.assertFalse(plat.is_shim_ok())
                self.assertFalse(daemon._maybe_recover_shim(force=True))

                # Also verify stop_evt alone (without begin_shutdown) suppresses respawn
                plat._respawn_stop_evt.clear()
                plat._schedule_respawn_if_needed()
                self.assertFalse(plat._respawn_scheduled)
                self.assertEqual(plat.ensure_calls, calls_before_stop)
            finally:
                daemon.close()

    def test_responses_oauth_transient_refresh_retry_budget_and_cancel(self) -> None:
        import errno
        import http.client
        import socket
        import ssl

        from agent_voice_input import _os_compat, http_transport as ht_mod
        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.openai_oauth import (
            REQUIRED_SCOPE,
            _is_retryable_pre_send_network_error,
            _write_store,
        )
        from agent_voice_input.refiner_core import _RefinerAttemptError
        from agent_voice_input.refiner_responses import OpenAIResponsesRefiner

        # 0. Unit-verify openai_oauth pre-send network classifier directly
        self.assertTrue(_is_retryable_pre_send_network_error(socket.gaierror(8, "nodename nor servname")))
        self.assertTrue(_is_retryable_pre_send_network_error(ConnectionRefusedError("refused")))
        self.assertTrue(_is_retryable_pre_send_network_error(OSError(10051, "WSAENETUNREACH")))
        self.assertFalse(_is_retryable_pre_send_network_error(ssl.SSLCertVerificationError("bad cert")))
        self.assertFalse(_is_retryable_pre_send_network_error(http.client.RemoteDisconnected("eof")))
        self.assertFalse(_is_retryable_pre_send_network_error(TimeoutError("ambiguous read/write timeout")))

        class _FakeHeaders:
            def __init__(self, pairs: dict[str, str]) -> None:
                self._pairs = pairs

            def items(self) -> list[tuple[str, str]]:
                return list(self._pairs.items())

            def get(self, key: str, default: str | None = None) -> str | None:
                for k, v in self._pairs.items():
                    if k.lower() == key.lower():
                        return v
                return default

        class _FakeHttpResp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self.headers = _FakeHeaders({"Content-Type": "application/json", "Content-Length": str(len(body))})
                self._buf = body
                self.length = len(body)
                self.chunked = False
                self._closed = False

            def getcode(self) -> int:
                return self.status

            def read(self, amt: int | None = None) -> bytes:
                if amt is None or amt < 0:
                    out = self._buf
                    self._buf = b""
                else:
                    out = self._buf[:amt]
                    self._buf = self._buf[amt:]
                self.length = len(self._buf)
                return out

            def read1(self, n: int = -1) -> bytes:
                return self.read(None if n < 0 else n)

            def isclosed(self) -> bool:
                return self._closed or len(self._buf) == 0

            def close(self) -> None:
                self._closed = True

        def _seed_expired_store(app_home: Path) -> None:
            auth_dir = app_home / "auth"
            auth_dir.mkdir(parents=True, exist_ok=True)
            _os_compat.chmod_private(auth_dir, 0o700, is_dir=True)
            now_s = int(time.time())
            store: dict[str, object] = {
                "version": 1,
                "active_profile": "default",
                "profiles": {
                    "default": {
                        "client_id": "oaiapp_resilience_1234",
                        "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                        "status": "connected",
                        "access_token": "tok-old",
                        "refresh_token": "rt-old",
                        "token_type": "Bearer",
                        "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
                        "expires_at": now_s - 300,
                        "earliest_refresh_at": now_s - 600,
                        "obtained_at": now_s - 3600,
                        "refreshed_at": now_s - 3600,
                        "account_sub": "sub-resilience-001",
                        "account_email": "wake@example.com",
                    }
                },
            }
            _write_store(auth_dir, store)

        ok_token_body = json.dumps(
            {
                "access_token": "tok-new",
                "refresh_token": "rt-new",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
            }
        ).encode("utf-8")

        def _run_scenario(
            actions: list[tuple[str, object]],
            *,
            timeout_sec: float = 10.0,
            max_retries: int = 2,
            cancel_on_first_sleep: bool = False,
            attempt_side_effect: object = None,
        ) -> tuple[object, dict[str, int], list[float]]:
            counts = {"connect": 0, "post": 0}
            sleeps: list[float] = []
            now_box = [100.0]
            tok = CancelToken()
            idx_box = [0]

            class _ScriptedConn:
                def __init__(self, action: tuple[str, object]) -> None:
                    self._action = action
                    self.sock = None
                    self._aborted = False

                def connect(self) -> None:
                    counts["connect"] += 1
                    stage, payload = self._action
                    if stage == "connect_err":
                        raise payload  # type: ignore[misc]

                def request(
                    self, method: str, target: str, body: bytes | None = None, headers: object = None
                ) -> None:
                    _ = (target, body, headers)
                    if method.upper() == "POST":
                        counts["post"] += 1

                def getresponse(self) -> _FakeHttpResp:
                    stage, payload = self._action
                    if stage == "resp_err":
                        raise payload  # type: ignore[misc]
                    status_i, raw_b = payload  # type: ignore[misc]
                    return _FakeHttpResp(int(status_i), bytes(raw_b))

                def close(self) -> None:
                    pass

            def _fake_acquire(*args: object, **kwargs: object) -> tuple[_ScriptedConn, bool]:
                _ = (args, kwargs)
                i = min(idx_box[0], len(actions) - 1)
                idx_box[0] += 1
                return _ScriptedConn(actions[i]), False

            def _fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                if cancel_on_first_sleep:
                    tok.cancel("cancelled")
                else:
                    now_box[0] += sec

            with tempfile.TemporaryDirectory() as td:
                app_home = Path(td) / "app_home"
                _seed_expired_store(app_home)
                cfg = Config()
                cfg.refiner.provider = "chatgpt"
                cfg.refiner.max_retries = max_retries
                cfg.refiner.timeout_sec = timeout_sec
                ref = OpenAIResponsesRefiner(
                    cfg,
                    env={"HOME": td, "AGENT_VOICE_INPUT_HOME": str(app_home)},
                    clock_fn=lambda: now_box[0],
                    sleep_fn=_fake_sleep,
                    rand_fn=lambda: 0.5,
                )
                try:
                    eff_attempt = (
                        attempt_side_effect
                        if attempt_side_effect is not None
                        else (lambda **_kw: ("Cleaned output.", (10, 0, 5, 0), 12))
                    )
                    with (
                        mock.patch.object(ht_mod._KEEPALIVE_POOL, "acquire", side_effect=_fake_acquire),
                        mock.patch.object(ht_mod._KEEPALIVE_POOL, "release"),
                        mock.patch.object(ref, "_execute_streaming_attempt", side_effect=eff_attempt),
                    ):
                        res = ref.refine("raw draft", cancel_token=tok)
                    return res, counts, sleeps
                finally:
                    ref.close()

        # 1. Pre-send DNS gaierror x2 then HTTP 200 -> 3 connects, 1 POST, retries == 2
        res_dns_ok, cnt_dns_ok, slp_dns_ok = _run_scenario(
            [
                ("connect_err", socket.gaierror(8, "nodename nor servname")),
                ("connect_err", socket.gaierror(8, "nodename nor servname")),
                ("resp_ok", (200, ok_token_body)),
            ]
        )
        self.assertEqual(res_dns_ok.text, "Cleaned output.")
        self.assertEqual(res_dns_ok.used_fallback, "")
        self.assertEqual(cnt_dns_ok, {"connect": 3, "post": 1})
        self.assertEqual(len(slp_dns_ok), 2)
        self.assertEqual(res_dns_ok.retries, 2)

        # 2. Pre-send ConnectionRefusedError x1 + 1 inference retry -> retries sums both (1 + 1 == 2)
        inf_calls = [0]

        def _flaky_inference(**_kw: object) -> tuple[str, tuple[int, int, int, int], int]:
            inf_calls[0] += 1
            if inf_calls[0] == 1:
                raise _RefinerAttemptError("transient 503", retry_kind="transient")
            return ("Recovered after both.", (10, 0, 5, 0), 12)

        res_sum, cnt_sum, _ = _run_scenario(
            [
                ("connect_err", ConnectionRefusedError("ECONNREFUSED")),
                ("resp_ok", (200, ok_token_body)),
            ],
            attempt_side_effect=_flaky_inference,
        )
        self.assertEqual(res_sum.text, "Recovered after both.")
        self.assertEqual(cnt_sum, {"connect": 2, "post": 1})
        self.assertEqual(res_sum.retries, 2)

        # 3. Exhausted pre-send DNS errors -> 3 connects, 0 POSTs, retries == 2
        res_dns_ex, cnt_dns_ex, slp_dns_ex = _run_scenario(
            [("connect_err", socket.gaierror(8, "offline"))] * 3
        )
        self.assertEqual(res_dns_ex.used_fallback, "asr_draft")
        self.assertEqual(cnt_dns_ex, {"connect": 3, "post": 0})
        self.assertEqual(len(slp_dns_ex), 2)
        self.assertEqual(res_dns_ex.retries, 2)

        # 4. P1-1: Post-send RemoteDisconnected MUST NEVER replay refresh_token (1 connect, 1 POST, 0 retries)
        res_rd, cnt_rd, slp_rd = _run_scenario(
            [("resp_err", http.client.RemoteDisconnected("closed after POST"))] * 3
        )
        self.assertEqual(res_rd.used_fallback, "asr_draft")
        self.assertEqual(cnt_rd, {"connect": 1, "post": 1})
        self.assertEqual(slp_rd, [])
        self.assertEqual(res_rd.retries, 0)

        # 5. P1-1: Permanent TLS SSLCertVerificationError MUST NEVER retry (1 connect, 0 POSTs, 0 retries)
        res_tls, cnt_tls, slp_tls = _run_scenario(
            [("connect_err", ssl.SSLCertVerificationError("certificate verify failed"))] * 3
        )
        self.assertEqual(res_tls.used_fallback, "asr_draft")
        self.assertEqual(cnt_tls, {"connect": 1, "post": 0})
        self.assertEqual(slp_tls, [])
        self.assertEqual(res_tls.retries, 0)

        # 6. Pre-send ENETUNREACH with tiny remaining budget -> fails fast with 0 retries
        res_budget, cnt_budget, slp_budget = _run_scenario(
            [("connect_err", OSError(errno.ENETUNREACH, "Network is unreachable"))] * 3,
            timeout_sec=0.04,
        )
        self.assertEqual(res_budget.used_fallback, "asr_draft")
        self.assertEqual(cnt_budget, {"connect": 1, "post": 0})
        self.assertEqual(slp_budget, [])
        self.assertEqual(res_budget.retries, 0)

        # 7. Cancel during pre-send backoff aborts immediately with 0 retries recorded
        res_can, cnt_can, _ = _run_scenario(
            [("connect_err", socket.gaierror(8, "offline"))] * 3,
            cancel_on_first_sleep=True,
        )
        self.assertEqual(res_can.used_fallback, "cancelled")
        self.assertEqual(cnt_can, {"connect": 1, "post": 0})
        self.assertEqual(res_can.retries, 0)

        # 8. Non-transient OAuth invalid_grant HTTP 400 -> 1 POST, 0 retries
        res_reauth, cnt_reauth, slp_reauth = _run_scenario(
            [("resp_ok", (400, b'{"error":"invalid_grant"}'))]
        )
        self.assertEqual(res_reauth.used_fallback, "asr_draft")
        self.assertEqual(cnt_reauth, {"connect": 1, "post": 1})
        self.assertEqual(slp_reauth, [])
        self.assertEqual(res_reauth.retries, 0)

    def test_macos_wake_hal_unavailable_snapshot_does_not_abort_recording(self) -> None:
        from agent_voice_input.platform_macos import MacOSPlatform, _MacRecSession

        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td}, cache_dir=Path(td) / "c")
            try:
                # Seed last trusted CoreAudio snapshot and an active recording session
                plat._update_audio_status_cache(
                    {
                        "hal_ok": True,
                        "has_input": True,
                        "input_count": 1,
                        "default_uid": "usb-mic-01",
                        "default_name": "USB Mic",
                        "alive_uids": ["usb-mic-01"],
                    },
                    from_event=True,
                )
                session = _MacRecSession(
                    1,
                    plat._ff_rec,
                    Path(td),
                    active_uid="usb-mic-01",
                    active_name="USB Mic",
                    daemon_seq_id=7,
                )
                session.active = True
                session.aborted = False
                session.busy = False
                with plat._rec_cond:
                    plat._cur_session = session

                lost_calls: list[int | None] = []
                plat.set_recorder_lost_callback(lambda *, seq_id=None: lost_calls.append(seq_id))

                # P1-3: Wake-time hal_ok=False snapshot MUST be ignored (no false disconnect, cache intact)
                plat._on_shim_internal_event(
                    {
                        "event": "audio_devices_changed",
                        "hal_ok": False,
                        "has_input": False,
                        "input_count": 0,
                        "default_uid": "",
                        "default_name": "",
                        "alive_uids": [],
                    }
                )
                self.assertTrue(session.active)
                self.assertEqual(session.force_lost_reason, "")
                self.assertEqual(plat.last_audio_error, "")
                self.assertEqual(lost_calls, [])
                self.assertTrue(plat._has_audio_input)
                self.assertEqual(plat._alive_input_uids, {"usb-mic-01"})

                # Confirmed HAL enumeration (hal_ok=True, has_input=False) still aborts active recording
                plat._on_shim_internal_event(
                    {
                        "event": "audio_devices_changed",
                        "hal_ok": True,
                        "has_input": False,
                        "input_count": 0,
                        "default_uid": "",
                        "default_name": "",
                        "alive_uids": [],
                    }
                )
                self.assertFalse(session.active)
                self.assertEqual(session.force_lost_reason, "coreaudio_device_disconnected")
                self.assertEqual(plat.last_audio_error, "coreaudio_device_disconnected")
                self.assertEqual(lost_calls, [7])
            finally:
                plat.close()

        # Verify Swift monitor source guards hal_ok=false / list_complete=false with stateless
        # enumeration, non-stacking listener refresh, and bounded wake/start re-probing.
        swift_src = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "agent_voice_input"
            / "mac_shim"
            / "AudioMonitor.swift"
        ).read_text(encoding="utf-8")
        self.assertIn("evaluateAudioInputSnapshot", swift_src)
        self.assertNotIn("strictKnownInputIds", swift_src)
        self.assertNotIn("lastKnownInputDevIds", swift_src)
        self.assertIn('"list_complete": listComplete', swift_src)
        self.assertIn("hadIncompleteRead", swift_src)
        self.assertIn("if !halOk || !listComplete", swift_src)
        self.assertIn("AudioPropertyRead", swift_src)
        self.assertIn("DefaultDeviceQueryResult", swift_src)
        self.assertIn("forceRebindAlive", swift_src)
        self.assertIn("performWakeRefreshAttemptOnQueue", swift_src)
        self.assertIn("kAudioHardwareBadObjectError", swift_src)
        self.assertIn("kAudioHardwareUnknownPropertyError", swift_src)
        self.assertIn("[1.0, 2.0]", swift_src)
        self_check_src = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "agent_voice_input"
            / "mac_shim"
            / "SelfCheck.swift"
        ).read_text(encoding="utf-8")
        self.assertIn("runAudioMonitorSelfCheck", self_check_src)
        self.assertIn("audio_monitor_checks", self_check_src)

    def test_macos_bridge_restart_incomplete_ready_snapshot_never_disconnects_or_allows_unsafe_respawn(self) -> None:
        from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder
        from agent_voice_input.platform_macos import (
            MacOSPlatform,
            _MacRecSession,
            _is_unique_audio_device_name,
        )

        # 1) _is_unique_audio_device_name must refuse incomplete or HAL-error snapshots even when
        #    uid_names contains only a single remaining entry or default_name_unique=True.
        self.assertFalse(
            _is_unique_audio_device_name(
                {
                    "hal_ok": True,
                    "list_complete": False,
                    "default_uid": "usb-1",
                    "default_name": "USB Mic",
                    "default_name_unique": True,
                    "uid_names": {"usb-1": "USB Mic"},
                },
                "usb-1",
                "USB Mic",
            )
        )
        self.assertFalse(
            _is_unique_audio_device_name(
                {
                    "hal_ok": False,
                    "list_complete": True,
                    "default_uid": "usb-1",
                    "default_name": "USB Mic",
                    "default_name_unique": True,
                    "uid_names": {"usb-1": "USB Mic"},
                },
                "usb-1",
                "USB Mic",
            )
        )
        self.assertTrue(
            _is_unique_audio_device_name(
                {
                    "hal_ok": True,
                    "default_uid": "usb-1",
                    "default_name": "USB Mic",
                    "uid_names": {"usb-1": "USB Mic"},
                },
                "usb-1",
                "USB Mic",
            )
        )

        # 2) Bridge restart during active USB mic recording: ready.audio_status delivered through
        #    JsonlShimMixin._shim_reader with hal_ok=True, list_complete=False (only built-in visible,
        #    active USB mic temporarily missing) MUST NOT trigger coreaudio_device_disconnected.
        #    A subsequent complete snapshot (list_complete=True) without the USB mic MUST trigger it.
        class _FakeRestartProc:
            def __init__(self, lines: list[str]) -> None:
                self.stdout = io.StringIO("".join(lines))
                self.stdin = io.StringIO()
                self.stderr = None

            def poll(self) -> int:
                return 0

            def terminate(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                _ = timeout
                return 0

            def kill(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td}, cache_dir=Path(td) / "c")
            try:
                plat._update_audio_status_cache(
                    {
                        "hal_ok": True,
                        "list_complete": True,
                        "has_input": True,
                        "input_count": 2,
                        "default_uid": "usb-mic-01",
                        "default_name": "USB Mic",
                        "alive_uids": ["builtin-mic", "usb-mic-01"],
                        "uid_names": {"builtin-mic": "Built-in Mic", "usb-mic-01": "USB Mic"},
                    },
                    from_event=True,
                )
                session = _MacRecSession(
                    1,
                    plat._ff_rec,
                    Path(td),
                    active_uid="usb-mic-01",
                    active_name="USB Mic",
                    active_name_unique=True,
                    daemon_seq_id=19,
                )
                session.active = True
                session.aborted = False
                session.busy = False
                with plat._rec_cond:
                    plat._cur_session = session

                lost_calls: list[int | None] = []
                plat.set_recorder_lost_callback(lambda *, seq_id=None: lost_calls.append(seq_id))

                ready_line = json.dumps(
                    {
                        "event": "ready",
                        "caps": ["paste_clip"],
                        "audio_status": {
                            "hal_ok": True,
                            "list_complete": False,
                            "has_input": True,
                            "input_count": 1,
                            "default_uid": "builtin-mic",
                            "default_name": "Built-in Mic",
                            "default_name_unique": False,
                            "alive_uids": ["builtin-mic"],
                            "uid_names": {"builtin-mic": "Built-in Mic"},
                        },
                    }
                ) + "\n"
                proc = _FakeRestartProc([ready_line])
                with plat._shim_lock:
                    plat._shim = proc  # type: ignore[assignment]
                plat._shim_reader(proc)  # type: ignore[arg-type]

                self.assertTrue(session.active)
                self.assertEqual(session.force_lost_reason, "")
                self.assertEqual(plat.last_audio_error, "")
                self.assertEqual(lost_calls, [])
                with plat._audio_cache_lock:
                    self.assertTrue(plat._hal_ok)
                    self.assertFalse(plat._list_complete)
                    self.assertTrue(plat._has_audio_input)
                    self.assertFalse(plat._default_input_name_unique)

                # Once a complete snapshot confirms usb-mic-01 is truly gone, disconnect fires normally.
                plat._on_shim_internal_event(
                    {
                        "event": "audio_devices_changed",
                        "hal_ok": True,
                        "list_complete": True,
                        "has_input": True,
                        "input_count": 1,
                        "default_uid": "builtin-mic",
                        "default_name": "Built-in Mic",
                        "default_name_unique": True,
                        "alive_uids": ["builtin-mic"],
                        "uid_names": {"builtin-mic": "Built-in Mic"},
                    }
                )
                self.assertFalse(session.active)
                self.assertEqual(session.force_lost_reason, "coreaudio_device_disconnected")
                self.assertEqual(plat.last_audio_error, "coreaudio_device_disconnected")
                self.assertEqual(lost_calls, [19])
            finally:
                plat.close()

        # 3) Active query with list_complete=False still allows start_recording() (never blocks
        #    healthy mic), marks active_name_unique=False, and blocks unsafe :name FFmpeg respawn.
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            spawns: list[tuple[str, str]] = []
            ok_pcm_src = "import os, time; os.write(1, b'\\x01\\x00' * 320); time.sleep(2.0)"
            cur_st: dict[str, object] = {
                "hal_ok": True,
                "list_complete": False,
                "has_input": True,
                "input_count": 1,
                "default_uid": "usb-1",
                "default_name": "USB Mic",
                "default_name_unique": False,
                "alive_uids": ["usb-1"],
                "uid_names": {"usb-1": "USB Mic"},
                "mic_auth": "authorized",
                "has_graphic_session": True,
            }
            plat2 = MacOSPlatform(Config(), env={"HOME": td}, cache_dir=Path(td) / "c2")
            plat2._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda fmt, src: (spawns.append((fmt, src)) or [sys.executable, "-c", ok_pcm_src])
            )
            plat2._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat2._shim_rpc = lambda payload, timeout_sec=0.8, **_kw: (  # type: ignore[method-assign]
                {"ok": True, "reply": True, "audio_status": dict(cur_st)}
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )
            try:
                # 3a) Live query returns list_complete=False -> recording starts, active_name_unique=False
                plat2.start_recording(rt)
                self.assertEqual(len(spawns), 1)
                self.assertIsNotNone(plat2._cur_session)
                assert plat2._cur_session is not None
                self.assertFalse(plat2._cur_session.active_name_unique)
                plat2.cancel_recording()

                # 3b) Cached fallback with list_complete=False still allows start_recording()
                plat2._shim_rpc = lambda payload, timeout_sec=0.8, **_kw: None  # type: ignore[method-assign]
                plat2.start_recording(rt)
                self.assertEqual(len(spawns), 2)
                self.assertIsNotNone(plat2._cur_session)
                assert plat2._cur_session is not None
                self.assertFalse(plat2._cur_session.active_name_unique)
                plat2.cancel_recording()

                # 3c) Session started under complete list (active_name_unique=True), then FFmpeg exits
                #     unexpectedly while live query returns list_complete=False with a single "USB Mic"
                #     entry -> MUST refuse :USB Mic respawn and notify recorder lost.
                cur_st["list_complete"] = True
                cur_st["default_name_unique"] = True
                plat2._shim_rpc = lambda payload, timeout_sec=0.8, **_kw: (  # type: ignore[method-assign]
                    {"ok": True, "reply": True, "audio_status": dict(cur_st)}
                    if payload.get("cmd") == "audio_status"
                    else {"ok": True}
                )
                plat2.start_recording(rt)
                self.assertEqual(len(spawns), 3)
                assert plat2._cur_session is not None
                self.assertTrue(plat2._cur_session.active_name_unique)
                active_sess = plat2._cur_session
                # Simulate incomplete enumeration when FFmpeg exits unexpectedly
                cur_st["list_complete"] = False
                cur_st["default_name_unique"] = True  # even if spoofed True, Python must reject
                lost_events: list[int | None] = []
                plat2.set_recorder_lost_callback(lambda *, seq_id=None: lost_events.append(seq_id))
                plat2._on_ffmpeg_unexpected_exit(active_sess)
                self.assertEqual(len(spawns), 3, "Incomplete snapshot must block unsafe :name FFmpeg respawn")
                self.assertFalse(active_sess.active)
                self.assertEqual(len(lost_events), 1)
            finally:
                plat2.close()

    def test_committed_delivery_reuses_live_shim_after_begin_shutdown_and_blocks_respawn(self) -> None:
        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.platform_common import ForegroundWindow
        from agent_voice_input.platform_macos import MacOSPlatform

        class _LiveFakeProc:
            def __init__(self) -> None:
                self.alive = True
                self.terminated = False
                self.stdin = io.StringIO()
                self.stdout = None
                self.stderr = None
                self._shim_instance_id = 7

            def poll(self) -> int | None:
                return None if self.alive else 1

            def terminate(self) -> None:
                self.terminated = True
                self.alive = False

            def wait(self, timeout: float | None = None) -> int:
                _ = timeout
                self.alive = False
                return 0

            def kill(self) -> None:
                self.alive = False

        class _InlineReplyWriter:
            def __init__(self, proc: _LiveFakeProc, plat: MacOSPlatform) -> None:
                self.proc = proc
                self._plat = plat
                self.is_open = True
                self.rpc_cmds: list[str] = []

            def write_sync(
                self,
                line: str,
                deadline: float,
                *,
                cancel_token: CancelToken | None = None,
            ) -> tuple[str, str]:
                _ = (deadline, cancel_token)
                req = json.loads(line)
                self.rpc_cmds.append(str(req.get("cmd") or ""))
                sid = int(req.get("seq_id") or 0)
                with self._plat._shim_lock:
                    entry = self._plat._pending.get(sid)
                if entry is not None:
                    entry[1].put(
                        {
                            "seq_id": sid,
                            "ok": True,
                            "clipboard": True,
                            "reason": "clipboard_only",
                            "clipboard_seq": 42,
                        }
                    )
                return "sent", ""

            def close_nonblocking(self) -> None:
                self.is_open = False

            def close(self, *, send_quit: bool = False, timeout_sec: float = 0.0) -> bool:
                _ = (send_quit, timeout_sec)
                self.is_open = False
                return True

        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td}, cache_dir=Path(td) / "c")
            try:
                stop_evt = threading.Event()
                proc = _LiveFakeProc()
                writer = _InlineReplyWriter(proc, plat)
                plat._listener_stop_evt = stop_evt
                plat._on_event = lambda _m: None
                with plat._shim_lock:
                    plat._shim = proc  # type: ignore[assignment]
                    plat._shim_writer = writer  # type: ignore[assignment]
                    plat._spawned_shim = proc  # type: ignore[assignment]
                    plat._spawned_ready = True
                    plat._shim_instance_id = 7
                    plat._shim_caps = frozenset({"paste_clip"})
                    plat._ready.set()

                spawn_calls = 0

                def _fail_if_spawned(*_a: object, **_kw: object) -> list[str]:
                    nonlocal spawn_calls
                    spawn_calls += 1
                    raise AssertionError("must not spawn new shim after begin_shutdown()")

                tok = CancelToken()

                def _before_commit() -> bool:
                    return tok.is_committed() or ((not stop_evt.is_set()) and tok.try_commit())

                def _fake_osascript(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
                    # Shutdown begins mid-JXA AFTER commit; JXA then returns focus_changed -> clipboard fallback.
                    stop_evt.set()
                    plat.begin_shutdown()
                    return subprocess.CompletedProcess(args=["osascript"], returncode=0, stdout="focus_changed\n", stderr="")

                ghostty_win = ForegroundWindow(
                    hwnd=101,
                    title="ghostty",
                    process="Ghostty",
                    bundle_id="com.mitchellh.ghostty",
                    surface_id="surf-1",
                )
                with (
                    mock.patch.object(plat, "_build_shim_cmd", side_effect=_fail_if_spawned),
                    mock.patch.object(plat, "_run_osascript", side_effect=_fake_osascript),
                ):
                    out = plat.deliver_text(
                        "committed dictation text",
                        seq_id=1,
                        target_hwnd=101,
                        origin_window=ghostty_win,
                        suppress_beep=True,
                        is_cancelled=lambda: (not tok.is_committed() and stop_evt.is_set()) or tok.is_cancelled(),
                        before_commit=_before_commit,
                    )

                self.assertTrue(tok.is_committed())
                self.assertFalse(out.pasted)
                self.assertTrue(out.clipboard)
                self.assertEqual(out.reason, "focus_changed")
                self.assertEqual(out.clipboard_seq, 42)
                self.assertEqual(writer.rpc_cmds, ["paste_cmd_v"])
                self.assertEqual(spawn_calls, 0)

                # Once the live shim exits during shutdown, neither deadline nor sync _ensure_shim
                # nor clipboard RPC may respawn a new bridge subprocess.
                proc.alive = False
                writer.is_open = False
                with mock.patch.object(plat, "_build_shim_cmd", side_effect=_fail_if_spawned):
                    self.assertFalse(plat._ensure_shim(deadline=time.monotonic() + 0.3))
                    self.assertFalse(plat._ensure_shim())
                    clip_ok, clip_reason, *_rest = plat._copy_via_shim_clip("after shim exit")
                    self.assertFalse(clip_ok)
                    self.assertEqual(clip_reason, "paste_not_sent")
                self.assertEqual(spawn_calls, 0)
            finally:
                plat.close()

    def test_codex_cli_dns_transient_tokens_and_precedence(self) -> None:
        from agent_voice_input.refiner_codex_cli import (
            _codex_error_from_rpc_error,
            _codex_error_from_turn_failed,
        )

        # Wake-time DNS / unreachable messages paired with generic auth wording stay transient (not auth_error)
        for msg in (
            "authentication failed: dns lookup failed for chatgpt.com",
            "token refresh failed: temporary failure in name resolution",
            "authentication failed: network is unreachable",
            "auth request failed: host unreachable",
            "invalid token check failed: dial tcp: no such host",
            "authentication failed: broken pipe",
        ):
            turn_err = _codex_error_from_turn_failed({"error": {"message": msg}})
            self.assertEqual(turn_err.source, "status", f"turn_failed {msg!r}")
            self.assertFalse(turn_err.persistent, f"turn_failed {msg!r}")
            rpc_err = _codex_error_from_rpc_error("turn/start", {"code": -32000, "message": msg})
            self.assertEqual(rpc_err.source, "status", f"rpc_error {msg!r}")
            self.assertFalse(rpc_err.persistent, f"rpc_error {msg!r}")

        # P2-2: Plain-text (unstructured) permanent errors mixed with "dns" MUST NOT be preempted
        for msg, exp_source, exp_persistent, exp_substr in (
            ("dns context: quota exceeded", "usage_limit", True, ""),
            ("dns gateway 401 unauthorized", "auth", True, ""),
            ("dns proxy: request entity too large", "config", False, "oversized"),
            ("dns proxy: audio payload too large", "config", False, "oversized"),
            ("dns proxy: HTTP 413", "config", False, "oversized"),
            ("dns node: model does not support audio input", "no_audio_model", True, ""),
        ):
            t_err = _codex_error_from_turn_failed({"error": {"message": msg}}, require_audio=True)
            self.assertEqual(t_err.source, exp_source, f"plain turn_failed {msg!r}")
            self.assertEqual(t_err.persistent, exp_persistent, f"plain turn_failed {msg!r}")
            if exp_substr:
                self.assertIn(exp_substr, str(t_err).lower(), f"plain turn_failed {msg!r}")

            r_err = _codex_error_from_rpc_error("turn/start", {"code": -32000, "message": msg})
            self.assertEqual(r_err.source, exp_source, f"plain rpc_error {msg!r}")
            self.assertEqual(r_err.persistent, exp_persistent, f"plain rpc_error {msg!r}")
            if exp_substr:
                self.assertIn(exp_substr, str(r_err).lower(), f"plain rpc_error {msg!r}")

        # Structured usage_limit / 401 / 413 / no_audio_model precedence MUST NOT be broken by DNS tokens
        ul_err = _codex_error_from_turn_failed(
            {"error": {"codexErrorInfo": "usageLimitExceeded", "message": "dns context: quota exceeded"}}
        )
        self.assertEqual(ul_err.source, "usage_limit")
        self.assertTrue(ul_err.persistent)

        auth_401 = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 401}},
                    "message": "dns gateway 401 unauthorized",
                }
            }
        )
        self.assertEqual(auth_401.source, "auth")
        self.assertTrue(auth_401.persistent)

        ov_413 = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 413}},
                    "message": "dns proxy: request entity too large",
                }
            },
            require_audio=True,
        )
        self.assertEqual(ov_413.source, "config")
        self.assertIn("oversized", str(ov_413).lower())

        no_aud_400 = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                    "message": "dns node: model does not support audio input",
                }
            },
            require_audio=True,
        )
        self.assertEqual(no_aud_400.source, "no_audio_model")

        rpc_ul = _codex_error_from_rpc_error(
            "turn/start", {"code": -32000, "message": "ChatGPT usage limit reached (dns hint)"}
        )
        self.assertEqual(rpc_ul.source, "usage_limit")

        # P2-2: account/read MUST prioritize HTTP 401 and structured auth errors over transient tokens.
        acct_401 = _codex_error_from_rpc_error(
            "account/read", {"code": -32000, "message": "dns gateway 401 unauthorized"}
        )
        self.assertEqual(acct_401.source, "auth")
        self.assertTrue(acct_401.persistent)

        acct_struct_auth = _codex_error_from_rpc_error(
            "account/read",
            {"code": -32000, "message": "dns lookup failed", "data": {"codexErrorInfo": "unauthorized"}},
        )
        self.assertEqual(acct_struct_auth.source, "auth")
        self.assertTrue(acct_struct_auth.persistent)

        acct_generic_dns = _codex_error_from_rpc_error(
            "account/read",
            {"code": -32000, "message": "authentication failed: dns lookup failed"},
        )
        self.assertEqual(acct_generic_dns.source, "status")
        self.assertFalse(acct_generic_dns.persistent)

        # P2-2: Transient upstream 503 mentioning "quota" (e.g. quota service timeout) MUST stay transient.
        for quota_503_msg in (
            "HTTP 503 Service Unavailable: quota service timeout",
            "quota service temporarily unavailable",
        ):
            t_503 = _codex_error_from_turn_failed({"error": {"message": quota_503_msg}})
            self.assertEqual(t_503.source, "status", f"turn_failed {quota_503_msg!r}")
            self.assertFalse(t_503.persistent, f"turn_failed {quota_503_msg!r}")
            r_503 = _codex_error_from_rpc_error("turn/start", {"code": -32000, "message": quota_503_msg})
            self.assertEqual(r_503.source, "status", f"rpc_error {quota_503_msg!r}")
            self.assertFalse(r_503.persistent, f"rpc_error {quota_503_msg!r}")

        # Structured 429 with non-exhaustion quota service wording stays transient; explicit exhaustion stays usage_limit.
        t_429_busy = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}},
                    "message": "quota service busy, retry later",
                }
            }
        )
        self.assertEqual(t_429_busy.source, "status")
        self.assertFalse(t_429_busy.persistent)
        r_429_ex = _codex_error_from_rpc_error(
            "turn/start",
            {
                "code": 429,
                "message": "insufficient_quota for this account",
            },
        )
        self.assertEqual(r_429_ex.source, "usage_limit")
        self.assertTrue(r_429_ex.persistent)

        # Reverse-word-order exhaustion phrases ("You exceeded your current quota") MUST classify as usage_limit
        # across plain-text, mixed DNS/connection, and structured HTTP 429 in both RPC and turn_failed paths.
        quota_exhausted_msgs = (
            "HTTP 429 Too Many Requests: You exceeded your current quota, please check your plan and billing details.",
            "dns connection error: HTTP 429 Too Many Requests: You exceeded your current quota",
            "account exceeded its current quota; billing required",
            "exceeded current quota on organization",
        )
        for qmsg in quota_exhausted_msgs:
            t_q = _codex_error_from_turn_failed({"error": {"message": qmsg}})
            self.assertEqual(t_q.source, "usage_limit", f"plain turn_failed {qmsg!r}")
            self.assertTrue(t_q.persistent, f"plain turn_failed {qmsg!r}")
            r_q = _codex_error_from_rpc_error("turn/start", {"code": -32000, "message": qmsg})
            self.assertEqual(r_q.source, "usage_limit", f"plain rpc_error {qmsg!r}")
            self.assertTrue(r_q.persistent, f"plain rpc_error {qmsg!r}")

        t_429_rev = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}},
                    "message": "You exceeded your current quota, please check your plan and billing details.",
                }
            }
        )
        self.assertEqual(t_429_rev.source, "usage_limit")
        self.assertTrue(t_429_rev.persistent)
        r_429_rev = _codex_error_from_rpc_error(
            "turn/start",
            {
                "code": -32000,
                "message": "You exceeded your current quota, please check your plan and billing details.",
                "data": {"httpStatusCode": 429},
            },
        )
        self.assertEqual(r_429_rev.source, "usage_limit")
        self.assertTrue(r_429_rev.persistent)

    def test_shim_transient_oserror_preserves_recovery_and_respawn_thread_rollback(self) -> None:
        import errno
        import io
        from agent_voice_input.platform_common import JsonlShimMixin

        class _BlockingStdout:
            def __init__(self, lines: list[str], *, hold_open: bool = False) -> None:
                self._lines = list(lines)
                self._hold_open = hold_open
                self._closed_evt = threading.Event()

            def readline(self) -> str:
                if self._lines:
                    return self._lines.pop(0)
                if self._hold_open:
                    self._closed_evt.wait(timeout=5.0)
                return ""

            def close(self) -> None:
                self._closed_evt.set()

        class _FakeProc:
            def __init__(self, lines: list[str] | None = None, *, hold_open: bool = True) -> None:
                self._rc: int | None = None
                self.stdin = io.StringIO()
                self.stdout = _BlockingStdout(lines or ['{"event":"ready"}\n'], hold_open=hold_open)
                self.stderr = io.StringIO()

            def poll(self) -> int | None:
                return self._rc

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                self._rc = 0
                return 0

            def terminate(self) -> None:
                self._rc = 0
                self.stdout.close()

            def kill(self) -> None:
                self._rc = -9
                self.stdout.close()

        class _GracefulShimPlatform(JsonlShimMixin):
            _shim_graceful = True
            _shim_label = "mac_shim"
            _shim_ready_timeout = 1.0
            _shim_backoff_base = 0.01
            _shim_backoff_cap = 0.05
            _shim_respawn_delays = (0.0,)

            def __init__(self) -> None:
                self.cfg = Config()
                self.env = {}
                self._init_shim_bridge()
                self.spawn_outcomes: list[object] = []
                self.spawn_calls = 0

            def _build_shim_cmd(self, *, stop_evt: threading.Event | None = None) -> list[str] | None:
                del stop_evt
                return ["fake-shim"]

            def _spawn_shim_transport(
                self,
                cmd: list[str],
                *,
                handshake_timeout_sec: float | None = None,
                stop_evt: threading.Event | None = None,
            ):
                del cmd, handshake_timeout_sec, stop_evt
                self.spawn_calls += 1
                outcome = self.spawn_outcomes.pop(0) if self.spawn_outcomes else _FakeProc()
                if callable(outcome):
                    outcome = outcome()
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome, None

            def close(self) -> None:
                self._closed = True
                self._close_evt.set()
                self._respawn_stop_evt.set()

        # 1) Already-ready bridge hit by transient resource OSErrors stays recoverable (not disabled)
        plat = _GracefulShimPlatform()
        try:
            plat._shim_ever_ready = True
            for err_no in (errno.EAGAIN, errno.ENOMEM, errno.EMFILE, errno.ENFILE):
                plat.spawn_outcomes = [OSError(err_no, f"transient-{err_no}")]
                self.assertFalse(plat._ensure_shim(ignore_cooldown=True))
                self.assertFalse(plat._shim_disabled, f"errno {err_no} must not permanently disable shim")
                self.assertIn(f"transient-{err_no}", plat.last_shim_error)

            # Subsequent attempt succeeds once resource pressure clears
            live_proc = _FakeProc(hold_open=True)
            plat.spawn_outcomes = [live_proc]
            self.assertTrue(plat._ensure_shim(ignore_cooldown=True))
            self.assertFalse(plat._shim_disabled)
            live_proc.terminate()
            plat._shim = None

            # Shutdown / stop_evt set MID-spawn right before transient OSError exits cleanly without disabling
            stop_ev = threading.Event()

            def _stop_mid_spawn() -> BaseException:
                stop_ev.set()
                return OSError(errno.EAGAIN, "during-stop")

            plat.spawn_outcomes = [_stop_mid_spawn]
            self.assertFalse(plat._ensure_shim(ignore_cooldown=True, stop_evt=stop_ev))
            self.assertFalse(plat._shim_disabled)

            # Deterministic ENOENT still disables even after _shim_ever_ready=True
            plat.spawn_outcomes = [OSError(errno.ENOENT, "binary missing")]
            self.assertFalse(plat._ensure_shim(ignore_cooldown=True))
            self.assertTrue(plat._shim_disabled)
        finally:
            plat.close()

        # 1b) Real MacOSPlatform command-preparation transient OSError (e.g. EMFILE reading Swift sources)
        #     keeps already-ready bridge recoverable instead of permanently disabling hotkey/HUD.
        from agent_voice_input import platform_macos as mac_mod

        with tempfile.TemporaryDirectory(prefix="avi-mac-prep-emfile-") as td_mac:
            cache_mac = Path(td_mac) / "cache"
            cache_mac.mkdir(mode=0o700)
            mac_plat = mac_mod.MacOSPlatform(
                Config(), env={"HOME": td_mac}, cache_dir=cache_mac
            )
            try:
                mac_plat._shim_ever_ready = True
                orig_rb = Path.read_bytes

                def _emfile_swift_read(self_p: Path) -> bytes:
                    if self_p.suffix == ".swift":
                        raise OSError(errno.EMFILE, "Too many open files")
                    return orig_rb(self_p)

                with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_emfile_swift_read):
                    self.assertFalse(mac_plat._ensure_shim(ignore_cooldown=True))
                self.assertFalse(mac_plat._shim_disabled)
                self.assertIn("Too many open files", mac_plat.last_shim_error)

                # Cache-dir ensure_secure_dir wrapping os.open EMFILE inside ConfigError stays recoverable
                from agent_voice_input import config as cfg_mod

                fail_cnt_before = mac_plat._shim_fail_count
                with mock.patch.object(
                    cfg_mod._os_compat,
                    "verify_private_dir",
                    side_effect=OSError(errno.EMFILE, "Too many open files in cache dir"),
                ):
                    self.assertFalse(mac_plat._ensure_shim(ignore_cooldown=True))
                self.assertFalse(mac_plat._shim_disabled)
                self.assertEqual(mac_plat._shim_fail_count, fail_cnt_before + 1)

                # Cache miss + xcode-select -p hitting EMFILE stays recoverable when already ready
                fail_cnt_before = mac_plat._shim_fail_count
                with (
                    mock.patch.object(mac_mod, "resolve_swiftc_bin", return_value="/usr/bin/swiftc"),
                    mock.patch.object(mac_mod.shutil, "which", return_value="/usr/bin/xcode-select"),
                    mock.patch.object(
                        mac_mod.subprocess,
                        "run",
                        side_effect=OSError(errno.EMFILE, "Too many open files in xcode-select"),
                    ),
                ):
                    self.assertFalse(mac_plat._ensure_shim(ignore_cooldown=True))
                self.assertFalse(mac_plat._shim_disabled)
                self.assertEqual(mac_plat._shim_fail_count, fail_cnt_before + 1)

                # Deterministic CLT missing (xcode-select rc=2) still disables fail-fast
                mac_det = mac_mod.MacOSPlatform(
                    Config(), env={"HOME": td_mac}, cache_dir=cache_mac
                )
                try:
                    mac_det._shim_ever_ready = True
                    with (
                        mock.patch.object(mac_mod, "resolve_swiftc_bin", return_value="/usr/bin/swiftc"),
                        mock.patch.object(mac_mod.shutil, "which", return_value="/usr/bin/xcode-select"),
                        mock.patch.object(
                            mac_mod.subprocess,
                            "run",
                            return_value=subprocess.CompletedProcess(["xcode-select"], 2, "", ""),
                        ),
                    ):
                        self.assertFalse(mac_det._ensure_shim(ignore_cooldown=True))
                    self.assertTrue(mac_det._shim_disabled)
                finally:
                    mac_det.close()

                # Once EMFILE clears, subsequent retry reaches spawn and succeeds
                fake_bin = cache_mac / "mac_shim-arm64-fake"
                fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                live_mac = _FakeProc(hold_open=True)
                with (
                    mock.patch.object(mac_mod, "compile_mac_shim", return_value=(fake_bin, "")),
                    mock.patch.object(mac_plat, "_spawn_shim_transport", return_value=(live_mac, None)),
                ):
                    self.assertTrue(mac_plat._ensure_shim(ignore_cooldown=True))
                self.assertFalse(mac_plat._shim_disabled)
                live_mac.terminate()
                mac_plat._shim = None

                # First-time startup (never ready) + EMFILE reading Swift sources still disables fail-fast
                mac_first = mac_mod.MacOSPlatform(
                    Config(), env={"HOME": td_mac}, cache_dir=cache_mac
                )
                try:
                    with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_emfile_swift_read):
                        self.assertFalse(mac_first._ensure_shim(ignore_cooldown=True))
                    self.assertTrue(mac_first._shim_disabled)
                finally:
                    mac_first.close()
            finally:
                mac_plat.close()

        # 2) First-time startup (never ready) keeps fail-fast disable semantics on OSError
        plat_first = _GracefulShimPlatform()
        try:
            plat_first.spawn_outcomes = [OSError(errno.EAGAIN, "first-time-fail")]
            self.assertFalse(plat_first._ensure_shim(ignore_cooldown=True))
            self.assertTrue(plat_first._shim_disabled)
        finally:
            plat_first.close()

        # 3) _respawn_scheduled rollback when Thread.start() fails across all 3 trigger paths
        plat_th = _GracefulShimPlatform()
        try:
            plat_th._on_event = lambda _e: None
            orig_start = threading.Thread.start

            # Path A: _schedule_respawn_if_needed()
            with mock.patch.object(
                threading.Thread, "start", side_effect=RuntimeError("can't start new thread")
            ):
                plat_th._schedule_respawn_if_needed()
            self.assertFalse(plat_th._respawn_scheduled)

            # Recovery works on next attempt once thread creation succeeds
            started_evt = threading.Event()

            def _fake_bg_once() -> None:
                with plat_th._shim_lock:
                    plat_th._respawn_scheduled = False
                started_evt.set()

            with mock.patch.object(plat_th, "_respawn_shim_bg", side_effect=_fake_bg_once):
                plat_th._schedule_respawn_if_needed()
                self.assertTrue(started_evt.wait(timeout=2.0))
            self.assertFalse(plat_th._respawn_scheduled)

            # Path B: _respawn_shim_bg() finally (restart_again=True when shim already gone)
            with mock.patch.object(plat_th, "_ensure_shim", return_value=True), mock.patch.object(
                threading.Thread, "start", side_effect=OSError(errno.EAGAIN, "thread limit")
            ):
                plat_th._respawn_scheduled = True
                plat_th._shim = None
                plat_th._respawn_shim_bg()
            self.assertFalse(plat_th._respawn_scheduled)

            # Path C: _shim_reader() finally (need_respawn=True on EOF after ready)
            eof_proc = _FakeProc(['{"event":"ready"}\n'], hold_open=False)
            plat_th._shim = eof_proc  # type: ignore[assignment]
            plat_th._spawned_shim = eof_proc  # type: ignore[assignment]

            def _fail_respawn_start(th_self: threading.Thread) -> None:
                if getattr(th_self, "_target", None) == plat_th._respawn_shim_bg:
                    raise RuntimeError("thread exhausted")
                orig_start(th_self)

            with mock.patch.object(threading.Thread, "start", autospec=True, side_effect=_fail_respawn_start):
                plat_th._shim_reader(eof_proc, proc_ready=threading.Event())  # type: ignore[arg-type]
            self.assertFalse(plat_th._respawn_scheduled)
            plat_th._event_q.put(None)
            ev_w = plat_th._event_worker
            if ev_w is not None:
                ev_w.join(timeout=2.0)
        finally:
            plat_th.close()

    def test_macos_single_ps_snapshot_and_zero_turn_prior_budget_and_cancel(self) -> None:
        from agent_voice_input import _os_compat, session_ctx as sc, session_discovery, session_registry
        from agent_voice_input.cancel import CancelToken, OperationCancelled
        from agent_voice_input.session_registry import write_session_registry_entry

        def _write_claude_jsonl(path: Path, sid: str, cwd: str) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": sid,
                        "cwd": cwd,
                        "message": {"role": "user", "content": "check AlphaToken123"},
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": sid,
                        "cwd": cwd,
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "done AlphaToken123"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

        def _write_codex_jsonl(path: Path, sid: str, cwd: str) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": cwd}})
                + "\n",
                encoding="utf-8",
            )

        with (
            tempfile.TemporaryDirectory(prefix="avi-mac-ps-snap-") as td,
            mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True),
        ):
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            repo = root / "repo"
            nonproc = root / "nonproc"
            home.mkdir()
            repo.mkdir()
            rt.mkdir(mode=0o700)

            now_wall = time.time()
            cl_sids = [f"aa00000{i}-1111-4111-8111-11111111111{i}" for i in range(1, 4)]
            cl_pids = [71001, 71002, 71003]
            for sid, pid in zip(cl_sids, cl_pids):
                tp = home / ".claude" / "projects" / "repo" / f"{sid}.jsonl"
                _write_claude_jsonl(tp, sid, str(repo))
                write_session_registry_entry(
                    rt, cli="claude", session_id=sid, jsonl_path=str(tp), cwd=str(repo), agent_pid=pid
                )

            cx_sid = "bb000001-2222-4222-8222-222222222221"
            cx_tp = home / ".codex" / "sessions" / "2026" / f"rollout-2026-{cx_sid}.jsonl"
            _write_codex_jsonl(cx_tp, cx_sid, str(repo))
            write_session_registry_entry(
                rt, cli="codex", session_id=cx_sid, jsonl_path=str(cx_tp), cwd=str(repo), agent_pid=71004
            )
            # Zombie + non-CLI entries in the same ps snapshot must classify as dead without spawning ps -p
            dead_z_sid = "cc000001-3333-4333-8333-333333333331"
            dead_z_tp = home / ".claude" / "projects" / "repo" / f"{dead_z_sid}.jsonl"
            _write_claude_jsonl(dead_z_tp, dead_z_sid, str(repo))
            write_session_registry_entry(
                rt, cli="claude", session_id=dead_z_sid, jsonl_path=str(dead_z_tp), cwd=str(repo), agent_pid=71005
            )

            darwin_rows = [
                (71001, 1, "S+", "/dev/ttys001", ["claude"]),
                (71002, 1, "S+", "/dev/ttys002", ["claude"]),
                (71003, 1, "S+", "/dev/ttys003", ["claude"]),
                (71004, 1, "S+", "/dev/ttys004", ["codex"]),
                (71005, 1, "Z+", "/dev/ttys005", ["claude"]),
                (71006, 1, "S+", "/dev/ttys006", ["-zsh"]),
            ]

            ps_u_calls = [0]

            def _fake_darwin_ps(*_a: object, **_kw: object):
                ps_u_calls[0] += 1
                return list(darwin_rows)

            orig_is_dir = Path.is_dir

            def _fake_is_dir(self_p: Path) -> bool:
                if self_p == Path("/proc"):
                    return False
                return orig_is_dir(self_p)

            # Part 1: Real Darwin routing reuses a SINGLE `ps -u` snapshot across claimed-claude,
            # title-hint lookup, non-tmux fallback, and same-round resolve_zero_turn_prior (0 `ps -p`).
            tracker = sc.SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=Path("/proc"),
                env={"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)},
                cold_start_fallback="auto",
            )
            try:
                with (
                    mock.patch.object(sc.sys, "platform", "darwin"),
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(Path, "is_dir", autospec=True, side_effect=_fake_is_dir),
                    mock.patch.object(tracker, "_probe_tmux", return_value=sc.TmuxServerSnapshot()),
                    mock.patch.object(tracker, "_list_darwin_user_ps_rows", side_effect=_fake_darwin_ps),
                    mock.patch.object(
                        session_registry,
                        "ps_proc_info",
                        side_effect=AssertionError("must not spawn per-PID ps -p when darwin snapshot exists"),
                    ),
                ):
                    # 1a) Explicit title hint hit -> single ps -u, 0 ps -p
                    hit_cx = tracker.resolve_session(window_title=f"codex [#{cx_sid[:8]}]")
                    self.assertIsNotNone(hit_cx)
                    assert hit_cx is not None
                    self.assertEqual(hit_cx.session_id, cx_sid)
                    self.assertEqual(ps_u_calls[0], 1)

                    # 1b) Non-tmux fallback (no title hint, no window_pid) -> single ps -u, 0 ps -p
                    ps_u_calls[0] = 0
                    with mock.patch.object(
                        sc, "_query_pids_open_files_and_cwds", return_value=({}, {})
                    ):
                        tracker.resolve_session(window_title="", window_cwd=str(repo))
                    self.assertEqual(ps_u_calls[0], 1)

                    # 1c) Genuine zero-turn resolve_session -> real RouteEvidence -> same-round
                    #     resolve_zero_turn_prior reuses TLS cache + known_cli_by_pid with 0 extra ps calls
                    ps_u_calls[0] = 0
                    zt_tty_rows = (
                        {79999},
                        [(79999, "claude")],
                        False,
                        {79999: now_wall - 2.0},
                        {79999: ["claude"]},
                        [(79999, 1, "claude", now_wall - 2.0, ["claude"])],
                    )
                    with (
                        mock.patch.object(session_registry, "_list_tty_processes_detailed", return_value=zt_tty_rows),
                        mock.patch.object(
                            session_registry, "_query_pids_open_files_and_cwds", return_value=({}, {79999: str(repo)})
                        ),
                        mock.patch.object(session_registry, "_find_storage_session_for_cli", return_value=None),
                    ):
                        zt_match = tracker.resolve_session(window_title="claude", window_tty="/dev/ttys009")
                    self.assertIsNone(zt_match)
                    self.assertEqual(ps_u_calls[0], 1)
                    real_ev_zt = tracker.last_route_evidence
                    self.assertEqual(real_ev_zt.zero_turn_cli, "claude")
                    self.assertEqual(real_ev_zt.zero_turn_pid, 79999)

                    prior_cand = {
                        "cli": "claude",
                        "session_id": "dd000001-4444-4444-8444-444444444441",
                        "cwd": str(repo),
                        "jsonl_mtime": now_wall - 60.0,
                        "total_chars": 2400,
                        "turn_count": 2,
                        "tail_turns": [("user", "ReusablePriorToken " + ("x" * 1200))],
                        "hotword_counts": (("ReusablePriorToken", 4),),
                    }
                    ps_u_calls[0] = 0
                    with mock.patch.object(tracker, "_get_prior_candidates_cached", return_value=[prior_cand]):
                        chunk_same, _ = tracker.resolve_zero_turn_prior(
                            str(repo), route_evidence=real_ev_zt, deadline=time.monotonic() + 2.5
                        )
                    self.assertIn("ReusablePriorToken", chunk_same)
                    self.assertEqual(ps_u_calls[0], 0)

                    # 1d) Standalone resolve_zero_turn_prior on Darwin takes 1 ps -u snapshot and 0 ps -p
                    tracker._reset_tls_resolve_state()
                    tracker._pending_priors.clear()
                    with mock.patch.object(tracker, "_get_prior_candidates_cached", return_value=[prior_cand]):
                        chunk_solo, _ = tracker.resolve_zero_turn_prior(
                            str(repo), route_evidence=real_ev_zt, record_pending=False, deadline=time.monotonic() + 2.5
                        )
                    self.assertIn("ReusablePriorToken", chunk_solo)
                    self.assertEqual(ps_u_calls[0], 1)

                # Part 1e (P2-4): Failed `ps -u` snapshot (returns None) MUST NOT run a second time
                # in the same no-window/no-title resolve_session or across a real zero-turn
                # resolve_session -> resolve_zero_turn_prior chain (even with an uncached new PID).
                fail_ps_u_calls = [0]

                def _failing_darwin_ps(*_a: object, **_kw: object):
                    fail_ps_u_calls[0] += 1
                    return None

                with (
                    mock.patch.object(sc.sys, "platform", "darwin"),
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(Path, "is_dir", autospec=True, side_effect=_fake_is_dir),
                    mock.patch.object(tracker, "_probe_tmux", return_value=sc.TmuxServerSnapshot()),
                    mock.patch.object(tracker, "_list_darwin_user_ps_rows", side_effect=_failing_darwin_ps),
                    mock.patch.object(session_registry, "ps_proc_info", return_value=None),
                ):
                    tracker.resolve_session(window_title="", window_cwd=str(repo))
                    self.assertEqual(fail_ps_u_calls[0], 1, "failed ps -u must not re-run in same resolve_session")

                # Real zero-turn resolve_session -> add uncached PID -> same-round resolve_zero_turn_prior
                fail_ps_u_calls[0] = 0
                ps_p_fallback_pids: list[int] = []

                def _tracking_ps_p(pid: int, *, timeout_sec: float = 1.0):
                    del timeout_sec
                    ps_p_fallback_pids.append(pid)
                    return ("claude", 1, "/dev/ttys012", ["claude"], True)

                zt_fail_tty_rows = (
                    {79998},
                    [(79998, "claude")],
                    False,
                    {79998: now_wall - 2.0},
                    {79998: ["claude"]},
                    [(79998, 1, "claude", now_wall - 2.0, ["claude"])],
                )
                with (
                    mock.patch.object(sc.sys, "platform", "darwin"),
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(Path, "is_dir", autospec=True, side_effect=_fake_is_dir),
                    mock.patch.object(tracker, "_probe_tmux", return_value=sc.TmuxServerSnapshot()),
                    mock.patch.object(tracker, "_find_tty_ssh_target", return_value=None),
                    mock.patch.object(tracker, "_list_darwin_user_ps_rows", side_effect=_failing_darwin_ps),
                    mock.patch.object(session_registry, "ps_proc_info", side_effect=_tracking_ps_p),
                    mock.patch.object(session_registry, "_list_tty_processes_detailed", return_value=zt_fail_tty_rows),
                    mock.patch.object(
                        session_registry, "_query_pids_open_files_and_cwds", return_value=({}, {79998: str(repo)})
                    ),
                    mock.patch.object(session_registry, "_find_storage_session_for_cli", return_value=None),
                ):
                    self.assertIsNone(tracker.resolve_session(window_title="claude", window_tty="/dev/ttys011"))
                    self.assertEqual(fail_ps_u_calls[0], 1)
                    ev_after_fail = tracker.last_route_evidence
                    self.assertEqual(ev_after_fail.zero_turn_pid, 79998)

                    # Add a brand-new uncached Claude registry entry before resolve_zero_turn_prior
                    new_cl_sid = "aa000099-1111-4111-8111-111111111199"
                    new_cl_tp = home / ".claude" / "projects" / "repo" / f"{new_cl_sid}.jsonl"
                    _write_claude_jsonl(new_cl_tp, new_cl_sid, str(repo))
                    write_session_registry_entry(
                        rt, cli="claude", session_id=new_cl_sid, jsonl_path=str(new_cl_tp), cwd=str(repo), agent_pid=71999
                    )
                    ps_p_fallback_pids.clear()
                    with mock.patch.object(tracker, "_get_prior_candidates_cached", return_value=[prior_cand]):
                        tracker.resolve_zero_turn_prior(
                            str(repo),
                            route_evidence=ev_after_fail,
                            record_pending=False,
                            deadline=time.monotonic() + 2.5,
                        )
                    self.assertEqual(fail_ps_u_calls[0], 1, "failed ps -u must not re-run in same-round zero-turn prior")
                    self.assertIn(71999, ps_p_fallback_pids)

                # Part 1f (P2-5): Cancel fired during `ps -u` snapshot returning None MUST raise immediately
                # with 0 fallback `ps -p` calls.
                tok_snap = CancelToken()

                def _cancel_during_ps_u(*_a: object, **_kw: object):
                    tok_snap.cancel("user_stop")
                    return None

                tracker._reset_tls_resolve_state()
                tracker._pending_priors.clear()
                with (
                    mock.patch.object(sc.sys, "platform", "darwin"),
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(Path, "is_dir", autospec=True, side_effect=_fake_is_dir),
                    mock.patch.object(tracker, "_list_darwin_user_ps_rows", side_effect=_cancel_during_ps_u),
                    mock.patch.object(
                        session_registry,
                        "ps_proc_info",
                        side_effect=AssertionError("must not fall back to ps -p after cancel during snapshot"),
                    ),
                    mock.patch.object(tracker, "_get_prior_candidates_cached", return_value=[prior_cand]),
                ):
                    with self.assertRaises(OperationCancelled):
                        tracker.resolve_zero_turn_prior(
                            str(repo),
                            route_evidence=real_ev_zt,
                            record_pending=False,
                            deadline=time.monotonic() + 2.5,
                            cancel_token=tok_snap,
                        )
            finally:
                tracker.close()

            # Part 2: Fault injection — 5 slow `ps -p` timeouts on non-/proc zero-turn prior MUST respect
            # the 2.5s budget (passing exact remaining timeout_sec and giving up conservatively) and abort
            # immediately on cancel.
            rt_slow = root / "rt_slow"
            rt_slow.mkdir(mode=0o700)
            for idx in range(5):
                sid_s = f"ee00000{idx}-5555-4555-8555-55555555555{idx}"
                tp_s = home / ".claude" / "projects" / "repo" / f"{sid_s}.jsonl"
                _write_claude_jsonl(tp_s, sid_s, str(repo))
                write_session_registry_entry(
                    rt_slow, cli="claude", session_id=sid_s, jsonl_path=str(tp_s), cwd=str(repo), agent_pid=72000 + idx
                )

            tr_slow = sc.SessionTracker(
                home_dir=home,
                runtime_dir=rt_slow,
                proc_root=nonproc,
                env={"HOME": str(home), "XDG_RUNTIME_DIR": str(rt_slow)},
                cold_start_fallback="auto",
            )
            try:
                ev_slow = sc.RouteEvidence(
                    resolved_cwd=str(repo),
                    focus_id="tty:/dev/ttys010",
                    zero_turn_cli="claude",
                    zero_turn_pid=79001,
                    zero_turn_proc_start=now_wall - 2.0,
                )
                prior_slow = {
                    "cli": "claude",
                    "session_id": "ff000001-6666-4666-8666-666666666661",
                    "cwd": str(repo),
                    "jsonl_mtime": now_wall - 60.0,
                    "total_chars": 2400,
                    "turn_count": 2,
                    "tail_turns": [("user", "SlowPriorToken " + ("x" * 1200))],
                    "hotword_counts": (("SlowPriorToken", 4),),
                }

                # Scenario A: 5 slow ps calls with 2.5s budget -> each receives exact remaining cap [1.0, 1.0, 0.5]
                vclock = [100.0]
                ps_slow_calls: list[tuple[int, float]] = []

                def _slow_ps_timeout(pid: int, *, timeout_sec: float = 1.0) -> None:
                    ps_slow_calls.append((pid, round(timeout_sec, 4)))
                    vclock[0] += timeout_sec
                    return None

                def _fake_dl_expired(dl: float | None) -> bool:
                    return dl is not None and vclock[0] >= float(dl)

                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(session_registry, "ps_proc_info", side_effect=_slow_ps_timeout),
                    mock.patch.object(session_registry.time, "monotonic", side_effect=lambda: vclock[0]),
                    mock.patch.object(sc.time, "monotonic", side_effect=lambda: vclock[0]),
                    mock.patch.object(sc, "_deadline_expired", side_effect=_fake_dl_expired),
                    mock.patch.object(tr_slow, "_get_prior_candidates_cached", return_value=[prior_slow]),
                ):
                    chunk_b, hw_b = tr_slow.resolve_zero_turn_prior(
                        str(repo),
                        route_evidence=ev_slow,
                        record_pending=False,
                        deadline=vclock[0] + 2.5,
                    )
                self.assertEqual((chunk_b, hw_b), ("", ()))
                self.assertEqual([t for _, t in ps_slow_calls], [1.0, 1.0, 0.5])
                self.assertAlmostEqual(vclock[0], 102.5, places=4)

                # Scenario B: cancel triggers during 1st slow ps -> aborts immediately without probing PIDs 2..5
                vclock[0] = 200.0
                ps_slow_calls.clear()
                tok = CancelToken()

                def _slow_ps_then_cancel(pid: int, *, timeout_sec: float = 1.0) -> None:
                    ps_slow_calls.append((pid, round(timeout_sec, 4)))
                    vclock[0] += timeout_sec
                    tok.cancel("user_stop")
                    return None

                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(session_registry, "ps_proc_info", side_effect=_slow_ps_then_cancel),
                    mock.patch.object(session_registry.time, "monotonic", side_effect=lambda: vclock[0]),
                    mock.patch.object(sc.time, "monotonic", side_effect=lambda: vclock[0]),
                    mock.patch.object(sc, "_deadline_expired", side_effect=_fake_dl_expired),
                    mock.patch.object(tr_slow, "_get_prior_candidates_cached", return_value=[prior_slow]),
                ):
                    with self.assertRaises(OperationCancelled):
                        tr_slow.resolve_zero_turn_prior(
                            str(repo),
                            route_evidence=ev_slow,
                            record_pending=False,
                            deadline=vclock[0] + 2.5,
                            cancel_token=tok,
                        )
                self.assertEqual(len(ps_slow_calls), 1)
            finally:
                tr_slow.close()

            # Part 3: Real ps_proc_info respects remaining timeout_sec cap and skips subprocess at <= 0.0
            seen_timeouts: list[float] = []

            def _fake_subproc_run(_cmd, **kw):
                seen_timeouts.append(float(kw.get("timeout", -1.0)))
                return subprocess.CompletedProcess(["ps"], 0, b"", b"")

            with (
                mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                mock.patch.object(session_discovery.subprocess, "run", side_effect=_fake_subproc_run),
            ):
                self.assertEqual(
                    session_registry._probe_nonproc_cli_pid_state(91001, "claude", timeout_sec=0.35),
                    "indeterminate",
                )
                self.assertEqual(seen_timeouts, [0.35])
                self.assertEqual(
                    session_registry._probe_nonproc_cli_pid_state(91001, "claude", timeout_sec=0.0),
                    "indeterminate",
                )
                self.assertEqual(seen_timeouts, [0.35])

    def test_codex_claude_indeterminate_probe_blocks_tty_heuristic_fallback(self) -> None:
        from agent_voice_input import _os_compat, _tmux, session_ctx as sc, session_discovery, session_registry
        from agent_voice_input.session_registry import write_session_registry_entry

        with (
            tempfile.TemporaryDirectory(prefix="avi-indet-noguess-") as td,
            mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True),
        ):
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            repo = root / "repo"
            nonproc = root / "nonproc"
            home.mkdir()
            repo.mkdir()
            rt.mkdir(mode=0o700)

            cx_sid = "12345678-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cx_tp = home / ".codex" / "sessions" / "2026" / f"rollout-2026-{cx_sid}.jsonl"
            cx_tp.parent.mkdir(parents=True, exist_ok=True)
            cx_tp.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": cx_sid, "source": "cli", "cwd": str(repo)}}) + "\n",
                encoding="utf-8",
            )
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=cx_sid,
                jsonl_path=str(cx_tp),
                cwd=str(repo),
                tty="/dev/ttys007",
                agent_pid=88001,
            )

            # Decoy same-cwd Codex rollout that heuristic CWD/mtime scan would pick if not blocked
            cx_other_sid = "87654321-cccc-4ccc-8ccc-cccccccccccc"
            cx_other_tp = home / ".codex" / "sessions" / "2026" / f"rollout-2026-{cx_other_sid}.jsonl"
            cx_other_tp.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": cx_other_sid, "source": "cli", "cwd": str(repo)}}) + "\n",
                encoding="utf-8",
            )
            now_m = time.time()
            os.utime(cx_tp, (now_m - 60.0, now_m - 60.0))
            os.utime(cx_other_tp, (now_m, now_m))

            cl_sid = "87654321-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            cl_tp = home / ".claude" / "projects" / "repo" / f"{cl_sid}.jsonl"
            cl_tp.parent.mkdir(parents=True, exist_ok=True)
            cl_tp.write_text(
                json.dumps({"type": "user", "sessionId": cl_sid, "cwd": str(repo), "message": {"role": "user", "content": "hi"}})
                + "\n",
                encoding="utf-8",
            )
            write_session_registry_entry(
                rt,
                cli="claude",
                session_id=cl_sid,
                jsonl_path=str(cl_tp),
                cwd=str(repo),
                tty="/dev/ttys008",
                agent_pid=88002,
            )

            tracker = sc.SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=nonproc,
                env={"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)},
            )
            try:
                # 1) Explicit window title hint + indeterminate PID -> conservative None, never falls back to TTY
                for cli_name, sid, tty_path in (
                    ("codex", cx_sid, "/dev/ttys007"),
                    ("claude", cl_sid, "/dev/ttys008"),
                ):
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                        mock.patch.object(session_registry, "ps_proc_info", return_value=None),
                        mock.patch.object(tracker, "_probe_tmux", return_value=sc.TmuxServerSnapshot()),
                        mock.patch.object(
                            sc,
                            "_resolve_by_window_tty_detailed",
                            side_effect=AssertionError(f"{cli_name} indeterminate must not fall back to TTY heuristics"),
                        ),
                        mock.patch.object(
                            sc,
                            "_scan_nonproc_fallback_sessions",
                            side_effect=AssertionError(f"{cli_name} indeterminate must not fall back to unscoped scan"),
                        ),
                    ):
                        hit = tracker.resolve_session(
                            window_title=f"{cli_name} [#{sid[:8]}]",
                            window_tty=tty_path,
                        )
                    self.assertIsNone(hit, f"{cli_name} indeterminate must return None conservatively")

                # 2) P1-2: tmux pane title `[#12345678]` returning pid_unverified=True MUST block
                #    Stage 2b Darwin heuristic CWD/mtime guess from misbinding `cx_other_sid`.
                pane_info = _tmux.TmuxPaneInfo(
                    pane_id="%1",
                    session_id="$0",
                    pane_pid=88090,
                    pane_tty="/dev/ttys007",
                    pane_title=f"codex [#{cx_sid[:8]}]",
                    current_path=str(repo),
                    pane_active=True,
                    window_active=True,
                )
                tmux_tty_rows = (
                    {88091},
                    [(88091, "codex")],
                    False,
                    {88091: now_m - 120.0},
                    {88091: ["codex"]},
                    [(88091, 88090, "codex", now_m - 120.0, ["codex"])],
                )
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(session_registry, "ps_proc_info", return_value=None),
                    mock.patch.object(sc, "_list_tty_processes_detailed", return_value=tmux_tty_rows),
                    mock.patch.object(sc, "_query_pids_open_files_and_cwds", return_value=({}, {88091: str(repo)})),
                    mock.patch.object(
                        session_discovery, "_query_pids_codex_rollout_paths_status", return_value=([], False)
                    ),
                ):
                    pane_hit, pane_auth_empty = tracker._resolve_tmux_active_pane_detailed(
                        pane_info,
                        [rt],
                        window_title=f"codex [#{cx_sid[:8]}]",
                        claimed_claude={},
                    )
                self.assertIsNone(pane_hit, "tmux indeterminate registry hit must not misbind another same-cwd rollout")
                self.assertTrue(pane_auth_empty)

                # 3) P1-2: Untagged TTY entry returning pid_unverified=True MUST block heuristic CWD/mtime guess,
                #    yet still allow strong evidence (observed open rollout FD) on a live process.
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(session_registry, "ps_proc_info", return_value=None),
                    mock.patch.object(session_registry, "_list_tty_processes_detailed", return_value=tmux_tty_rows),
                    mock.patch.object(
                        session_registry, "_query_pids_open_files_and_cwds", return_value=({}, {88091: str(repo)})
                    ),
                    mock.patch.object(
                        session_discovery, "_query_pids_codex_rollout_paths_status", return_value=([], False)
                    ),
                ):
                    tty_hit_unobs, tty_stop, _ = session_registry._resolve_by_window_tty_detailed(
                        "/dev/ttys007",
                        norm_cwd=str(repo),
                        window_title="codex",
                        runtime_dirs=[rt],
                        home=home,
                        proc_root=nonproc,
                    )
                self.assertIsNone(tty_hit_unobs, "TTY pid_unverified must block heuristic same-cwd guess")
                self.assertTrue(tty_stop)

                # Strong-evidence positive control: observed open rollout FD still resolves despite pid_unverified
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(session_registry, "ps_proc_info", return_value=None),
                    mock.patch.object(session_registry, "_list_tty_processes_detailed", return_value=tmux_tty_rows),
                    mock.patch.object(
                        session_registry, "_query_pids_open_files_and_cwds", return_value=({}, {88091: str(repo)})
                    ),
                    mock.patch.object(
                        session_discovery,
                        "_query_pids_codex_rollout_paths_status",
                        return_value=([str(cx_other_tp)], True),
                    ),
                ):
                    tty_hit_strong, _, _ = session_registry._resolve_by_window_tty_detailed(
                        "/dev/ttys007",
                        norm_cwd=str(repo),
                        window_title="codex",
                        runtime_dirs=[rt],
                        home=home,
                        proc_root=nonproc,
                    )
                self.assertIsNotNone(tty_hit_strong)
                assert tty_hit_strong is not None
                self.assertEqual(tty_hit_strong.session_id, cx_other_sid)

                # 3b) R2 P1: Full resolve_session() when TTY process enumeration fails (empty live_pids)
                #     AND foreground TTY registry PID is 'indeterminate' MUST stop outer fallback so a
                #     newer live Codex session on another TTY (/dev/ttys009) is NEVER misbound via recent_root.
                write_session_registry_entry(
                    rt,
                    cli="codex",
                    session_id=cx_other_sid,
                    jsonl_path=str(cx_other_tp),
                    cwd=str(repo),
                    tty="/dev/ttys009",
                    agent_pid=88099,
                )
                empty_tty_rows = (set(), [], False, {}, {}, [])

                def _indet_ttys007_live_ttys009(pid: int):
                    if pid == 88099:
                        return ("codex", 1, "/dev/ttys009", ["codex"], True)
                    return None  # 88001 on /dev/ttys007 -> indeterminate

                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(session_registry, "ps_proc_info", side_effect=_indet_ttys007_live_ttys009),
                    mock.patch.object(tracker, "_probe_tmux", return_value=sc.TmuxServerSnapshot()),
                    mock.patch.object(tracker, "_find_tty_ssh_target", return_value=None),
                    mock.patch.object(
                        session_registry, "_list_tty_processes_detailed", return_value=empty_tty_rows
                    ) as mock_enum,
                ):
                    hit_empty_enum = tracker.resolve_session(
                        window_title="codex",
                        window_tty="/dev/ttys007",
                        window_cwd=str(repo),
                    )
                mock_enum.assert_called()
                self.assertIsNone(
                    hit_empty_enum,
                    "empty TTY enumeration with pid_unverified must block outer recent_root fallback to another terminal",
                )

                # 4) Positive control: confirmed dead ('gone') still sets stale_exited and falls through to TTY lookup
                tty_called = [0]

                def _fake_tty_lookup(*_a: object, **_kw: object):
                    tty_called[0] += 1
                    return None, True, None

                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="gone"),
                    mock.patch.object(tracker, "_probe_tmux", return_value=sc.TmuxServerSnapshot()),
                    mock.patch.object(sc, "_resolve_by_window_tty_detailed", side_effect=_fake_tty_lookup),
                ):
                    self.assertIsNone(
                        tracker.resolve_session(
                            window_title=f"codex [#{cx_sid[:8]}]",
                            window_tty="/dev/ttys007",
                        )
                    )
                self.assertEqual(tty_called[0], 1)
            finally:
                tracker.close()

    def test_proc_probe_unified_parity_esrch_enotdir_missing_comm_and_zombies(self) -> None:
        import errno
        from agent_voice_input import _remote_probe, session_registry

        with tempfile.TemporaryDirectory(prefix="avi-proc-unify-") as td:
            proc = Path(td) / "proc"
            proc.mkdir()

            # 1) Missing comm + valid cmdline (lightweight fixture) -> ok/alive
            p_nocomm = proc / "101"
            p_nocomm.mkdir()
            (p_nocomm / "cmdline").write_bytes(b"codex\x00")
            self.assertEqual(_remote_probe._classify_proc_cli_with_status(p_nocomm), ("ok", "codex"))
            self.assertEqual(
                session_registry._probe_proc_cli_pid_state(proc, 101, "codex", expected_uid=None),
                "alive",
            )

            # 2) Zombie states Z / X / x -> ('ok', None) / 'dead'
            for idx, st_ch in enumerate(("Z", "X", "x"), start=102):
                pz = proc / str(idx)
                pz.mkdir()
                (pz / "stat").write_text(f"{idx} (claude) {st_ch} 1 1 1 0 -1\n", encoding="utf-8")
                (pz / "comm").write_text("claude\n", encoding="utf-8")
                (pz / "cmdline").write_bytes(b"claude\x00")
                self.assertEqual(_remote_probe._classify_proc_cli_with_status(pz), ("ok", None))
                self.assertEqual(
                    session_registry._probe_proc_cli_pid_state(proc, idx, "claude", expected_uid=None),
                    "dead",
                )

            # 3) ESRCH & ENOTDIR on cmdline/comm/stat treated as gone/dead (not error/indeterminate)
            p_live = proc / "110"
            p_live.mkdir()
            (p_live / "stat").write_text("110 (codex) S 1 1 1 0 -1\n", encoding="utf-8")
            (p_live / "comm").write_text("codex\n", encoding="utf-8")
            (p_live / "cmdline").write_bytes(b"codex\x00")

            orig_read_bytes = Path.read_bytes
            orig_read_text = Path.read_text

            for err_no in (errno.ENOENT, errno.ESRCH, errno.ENOTDIR):
                def _cmd_gone(self_p: Path, _eno: int = err_no) -> bytes:
                    if self_p == p_live / "cmdline":
                        raise OSError(_eno, "process exited")
                    return orig_read_bytes(self_p)

                with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_cmd_gone):
                    self.assertEqual(_remote_probe._classify_proc_cli_with_status(p_live), ("gone", None))
                    self.assertEqual(
                        session_registry._probe_proc_cli_pid_state(proc, 110, "codex", expected_uid=None),
                        "dead",
                    )

                def _stat_gone(self_p: Path, *args: object, _eno: int = err_no, **kwargs: object) -> str:
                    if self_p == p_live / "stat":
                        raise OSError(_eno, "stat gone")
                    return orig_read_text(self_p, *args, **kwargs)

                with mock.patch.object(Path, "read_text", autospec=True, side_effect=_stat_gone):
                    self.assertEqual(_remote_probe._classify_proc_cli_with_status(p_live), ("ok", "codex"))
                    self.assertEqual(
                        session_registry._probe_proc_cli_pid_state(proc, 110, "codex", expected_uid=None),
                        "alive",
                    )

    def test_jsonl_polling_helper_handles_truncated_utf8_and_strict_complete_lines(self) -> None:
        from tests._jsonl_poll import read_jsonl_polling

        with tempfile.TemporaryDirectory(prefix="avi-jsonl-poll-") as td:
            p = Path(td) / "events.jsonl"
            # Missing file -> []
            self.assertEqual(read_jsonl_polling(p), [])

            # Single incomplete line ending mid-3-byte UTF-8 sequence ("中" = \xe4\xb8\xad) -> []
            p.write_bytes(b'{"text":"\xe4\xb8')
            self.assertEqual(read_jsonl_polling(p), [])

            # Complete lines + trailing line truncated mid-UTF-8 multibyte character -> parses complete lines only
            p.write_bytes(
                '{"seq":1,"text":"中文"}\n{"seq":2,"ok":true}\r\n{"seq":3,"text":"'.encode("utf-8")
                + b"\xe6\xb5"
            )
            self.assertEqual(
                read_jsonl_polling(p),
                [{"seq": 1, "text": "中文"}, {"seq": 2, "ok": True}],
            )

            # Valid JSON string containing raw U+2028 / U+2029 line/paragraph separators MUST NOT be split
            p.write_bytes(
                ('{"seq":1,"text":"a\u2028b\u2029c"}\n').encode("utf-8")
            )
            self.assertEqual(
                read_jsonl_polling(p),
                [{"seq": 1, "text": "a\u2028b\u2029c"}],
            )

            # Bare '\r' joining two JSON objects on one line MUST raise JSONDecodeError (not silently accept)
            p.write_bytes(b'{"a":1}\r{"b":2}\n')
            with self.assertRaises(json.JSONDecodeError):
                read_jsonl_polling(p)

            # Complete corrupted line still raises JSONDecodeError instead of masking failure
            p.write_bytes(b'{"seq":1}\n{"corrupt":\n')
            with self.assertRaises(json.JSONDecodeError):
                read_jsonl_polling(p)

    def test_codex_error_classifier_parity_matrix(self) -> None:
        from agent_voice_input.refiner_codex_cli import (
            _codex_error_from_rpc_error,
            _codex_error_from_turn_failed,
        )

        # Every case asserts exact parity between synchronous JSON-RPC error classification
        # (_codex_error_from_rpc_error("turn/start", ...)) and asynchronous turn/failed
        # classification (_codex_error_from_turn_failed(..., require_audio=True)).
        cases: tuple[tuple[str, object, str, str, bool, str], ...] = (
            # (label, codexErrorInfo, message, exp_source, exp_persistent, exp_cli_state)
            ("struct_usage_limit", "usageLimitExceeded", "dns retry", "usage_limit", True, ""),
            ("struct_usage_limit_with_429", {"usageLimitExceeded": {"httpStatusCode": 429}}, "rate limit", "usage_limit", True, ""),
            ("struct_401_http_conn", {"httpConnectionFailed": {"httpStatusCode": 401}}, "dns 401", "auth", True, "error"),
            ("struct_401_not_logged_in", {"unauthorized": {"httpStatusCode": 401}}, "user not logged in", "auth", True, "not_logged_in"),
            ("struct_401_notloggedin", {"unauthorized": {"httpStatusCode": 401}}, "NotLoggedIn", "auth", True, "not_logged_in"),
            ("struct_auth_alone", "unauthorized", "token expired", "auth", True, "error"),
            ("struct_auth_with_503", {"unauthorized": {"httpStatusCode": 503}}, "upstream overloaded", "status", False, ""),
            ("struct_auth_with_429_busy", {"unauthorized": {"httpStatusCode": 429}}, "quota service busy", "status", False, ""),
            ("struct_429_exhausted", {"httpConnectionFailed": {"httpStatusCode": 429}}, "You exceeded your current quota", "usage_limit", True, ""),
            ("struct_429_transient", {"httpConnectionFailed": {"httpStatusCode": 429}}, "too many requests", "status", False, ""),
            ("struct_503_quota_timeout", {"httpConnectionFailed": {"httpStatusCode": 503}}, "quota service timeout", "status", False, ""),
            ("struct_413_oversized", {"httpConnectionFailed": {"httpStatusCode": 413}}, "request entity too large", "config", False, ""),
            ("struct_400_no_audio", {"httpConnectionFailed": {"httpStatusCode": 400}}, "model does not support audio input", "no_audio_model", True, ""),
            ("struct_transient_with_auth_msg", "serverOverloaded", "authentication failed: retry", "status", False, ""),
            ("plain_503_quota_timeout", None, "HTTP 503 Service Unavailable: quota service timeout", "status", False, ""),
            ("plain_usage_limit_with_dns", None, "dns proxy: You exceeded your current quota", "usage_limit", True, ""),
            ("plain_401_with_dns", None, "dns gateway HTTP 401 unauthorized", "auth", True, "error"),
            ("plain_401_notloggedin", None, "HTTP 401 NotLoggedIn", "auth", True, "not_logged_in"),
            ("plain_413_with_dns", None, "dns proxy: HTTP 413 audio payload too large", "config", False, ""),
            ("plain_no_audio_with_dns", None, "dns node: model does not support audio input", "no_audio_model", True, ""),
            ("plain_dns_with_auth_wording", None, "authentication failed: dns lookup failed", "status", False, ""),
            ("plain_conn_reset_with_auth", None, "token refresh failed: connection reset by peer", "status", False, ""),
            ("plain_429_rate_limit", None, "HTTP 429 Too Many Requests", "status", False, ""),
            ("plain_generic_auth", None, "authentication failed: please run codex login", "auth", True, "error"),
            ("plain_generic_not_logged_in", None, "not_logged_in: please authenticate", "auth", True, "not_logged_in"),
            ("plain_unknown_error", None, "unexpected upstream hiccup", "status", False, ""),
        )
        for label, info, msg, exp_source, exp_persistent, exp_cli_state in cases:
            with self.subTest(case=label):
                rpc_obj: dict[str, object] = {"code": -32000, "message": msg}
                turn_err_obj: dict[str, object] = {"message": msg}
                if info is not None:
                    rpc_obj["data"] = {"codexErrorInfo": info}
                    turn_err_obj["codexErrorInfo"] = info
                rpc_err = _codex_error_from_rpc_error("turn/start", rpc_obj)
                turn_err = _codex_error_from_turn_failed({"error": turn_err_obj}, require_audio=True)
                self.assertEqual(
                    (rpc_err.source, rpc_err.persistent, rpc_err.cli_state),
                    (exp_source, exp_persistent, exp_cli_state),
                    f"rpc mismatch for {label}",
                )
                self.assertEqual(
                    (turn_err.source, turn_err.persistent, turn_err.cli_state),
                    (exp_source, exp_persistent, exp_cli_state),
                    f"turn_failed mismatch for {label}",
                )


if __name__ == "__main__":
    unittest.main()
