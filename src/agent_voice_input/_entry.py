"""Lightweight console-script entrypoint with pre-import Python 3.10+ guard and fast IPC path.

Intentionally uses only Python 3.0-compatible syntax and top-level ``sys`` so:
1. Older interpreters print a clear upgrade message instead of failing with SyntaxError.
2. Latency-sensitive ``toggle`` / ``cancel`` desktop hotkey triggers bypass ``argparse``,
   ``config``, and ``daemon`` imports and speak directly to ``control.sock`` (~15-40ms).
"""
import sys

from . import FAST_IPC_TIMEOUTS

_CONTROL_RESPONSE_MAX_BYTES = 1048576


def _format_python_version_error():
    ver = "{0}.{1}.{2}".format(
        sys.version_info[0], sys.version_info[1], sys.version_info[2]
    )
    return (
        "agent-voice-input requires Python 3.10+ (found {0} at {1}).\n"
        "Fix: install Python 3.10+ (macOS: 'brew install python'), "
        "or install with uv (auto-manages Python): 'uv tool install agent-voice-input'.\n".format(
            ver, sys.executable
        )
    )


def _expand_home_fast(raw_path, env):
    import os

    s = str(raw_path).strip()
    if s == "~" or s.startswith("~/") or s.startswith("~\\"):
        home = ""
        if env is not None:
            if os.name == "nt":
                home = (env.get("USERPROFILE") or env.get("HOME") or "").strip()
            else:
                home = (env.get("HOME") or "").strip()
        if home:
            return home if len(s) == 1 else os.path.join(home, s[2:])
    return os.path.expanduser(s)


def _env_file_overrides_runtime_dir(env_path):
    """Return True if a default ``.env`` file exists and defines ``AGENT_VOICE_INPUT_RUNTIME_DIR``."""
    import os

    if not os.path.isfile(env_path):
        return False
    try:
        with open(env_path, "r", encoding="utf-8-sig") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export ") or line.startswith("export\t"):
                    line = line[6:].strip()
                if "=" not in line:
                    continue
                if line.split("=", 1)[0].strip() in (
                    "AGENT_VOICE_INPUT_RUNTIME_DIR",
                    "XDG_RUNTIME_DIR",
                    "XDG_CACHE_HOME",
                ):
                    return True
    except (OSError, UnicodeDecodeError):
        return True
    return False


def _resolve_fast_runtime_dir(env):
    """Resolve default runtime_dir matching ``config.get_runtime_dir(env, create=False)``."""
    import os

    if (env.get("AGENT_VOICE_INPUT_CONFIG") or "").strip():
        return None
    if (env.get("AGENT_VOICE_INPUT_HOME") or "").strip():
        return None
    explicit_rt = (env.get("AGENT_VOICE_INPUT_RUNTIME_DIR") or "").strip()
    if explicit_rt:
        if explicit_rt.startswith("~") and not (
            explicit_rt == "~"
            or explicit_rt.startswith("~/")
            or explicit_rt.startswith("~\\")
        ):
            return None
        rt_dir = _expand_home_fast(explicit_rt, env)
        if not os.path.isabs(rt_dir):
            return None
        return rt_dir

    if os.name == "nt":
        local_app = (env.get("LOCALAPPDATA") or "").strip()
        if local_app and os.path.isabs(local_app):
            app_home = os.path.join(local_app, "agent-voice-input")
        else:
            app_home = os.path.join(_expand_home_fast("~", env), ".agent-voice-input")
        if _env_file_overrides_runtime_dir(os.path.join(app_home, ".env")):
            return None
        return os.path.join(app_home, "runtime")

    default_env_path = os.path.join(_expand_home_fast("~", env), ".agent-voice-input", ".env")
    if _env_file_overrides_runtime_dir(default_env_path):
        return None

    xdg = (env.get("XDG_RUNTIME_DIR") or "").strip()
    if xdg and os.path.isabs(xdg):
        return os.path.join(xdg, "agent-voice-input")

    cache_home = (env.get("XDG_CACHE_HOME") or "").strip()
    if cache_home:
        cache_path = _expand_home_fast(cache_home, env)
        if os.path.isabs(cache_path):
            return os.path.join(cache_path, "agent-voice-input")

    base_cache = os.path.join(_expand_home_fast("~", env), ".cache")
    return os.path.join(base_cache, "agent-voice-input")


def _parse_fast_control_args(args):
    """Return ``(cmd, payload)`` for pure ``toggle``/``cancel`` invocations, else ``None``."""
    if not args:
        return None
    cmd = args[0]
    if cmd == "cancel":
        if len(args) == 1:
            return ("cancel", {"cmd": "cancel"})
        return None
    if cmd != "toggle":
        return None

    desktop_hotkey = False
    tmux_socket = ""
    tmux_pane = ""
    tmux_client_tty = ""
    i = 1
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--desktop-hotkey":
            desktop_hotkey = True
            i += 1
        elif tok == "--tmux-socket":
            if i + 1 >= n or args[i + 1].startswith("-"):
                return None
            tmux_socket = args[i + 1]
            i += 2
        elif tok == "--tmux-pane":
            if i + 1 >= n or args[i + 1].startswith("-"):
                return None
            tmux_pane = args[i + 1]
            i += 2
        elif tok == "--tmux-client-tty":
            if i + 1 >= n or args[i + 1].startswith("-"):
                return None
            tmux_client_tty = args[i + 1]
            i += 2
        elif tok.startswith("--tmux-socket="):
            tmux_socket = tok.split("=", 1)[1]
            i += 1
        elif tok.startswith("--tmux-pane="):
            tmux_pane = tok.split("=", 1)[1]
            i += 1
        elif tok.startswith("--tmux-client-tty="):
            tmux_client_tty = tok.split("=", 1)[1]
            i += 1
        else:
            return None

    payload = {"cmd": "toggle"}
    if desktop_hotkey:
        payload["desktop_hotkey"] = True
    clean_sock = tmux_socket.strip()
    if clean_sock:
        payload["tmux_socket"] = clean_sock
    clean_pane = tmux_pane.strip()
    if clean_pane:
        payload["tmux_pane"] = clean_pane
    clean_tty = tmux_client_tty.strip()
    if clean_tty:
        payload["tmux_client_tty"] = clean_tty
    return ("toggle", payload)


def _format_fast_control_line(cmd, resp):
    state = str(resp.get("state") or "").strip()
    prefix = "Daemon    "
    if cmd == "toggle":
        if resp.get("ok"):
            seq = resp.get("seq_id")
            st_lbl = state or "ok"
            if seq is not None:
                return "{0}{1} (seq={2})".format(prefix, st_lbl, seq)
            return "{0}{1}".format(prefix, st_lbl)
        ignored = str(resp.get("ignored") or "").strip()
        if ignored == "queue_full" and not resp.get("error"):
            return "{0}ignored (queue_full; wait for pending utterances to finish)".format(prefix)
        if ignored and not resp.get("error"):
            return "{0}ignored ({1})".format(prefix, ignored)
        err = str(resp.get("error") or resp.get("skipped_reason") or "failed").strip()
        return "{0}toggle failed ({1})".format(prefix, err)

    if resp.get("ok"):
        ids = resp.get("cancelled_ids")
        if isinstance(ids, list) and ids:
            id_csv = ",".join(str(x) for x in ids)
            st_sfx = ", state={0}".format(state) if state else ""
            return "{0}cancelled (seq={1}{2})".format(prefix, id_csv, st_sfx)
        reason = str(resp.get("reason") or "nothing active").strip()
        st_sfx = ", state={0}".format(state) if state else ""
        return "{0}not cancelled ({1}{2})".format(prefix, reason, st_sfx)
    ignored = str(resp.get("ignored") or "").strip()
    if ignored and not resp.get("error"):
        return "{0}cancel ignored ({1})".format(prefix, ignored)
    err = str(resp.get("error") or resp.get("skipped_reason") or "failed").strip()
    return "{0}cancel failed ({1})".format(prefix, err)


def _send_all_with_deadline(sock, wire, deadline):
    """Send all bytes in ``wire`` before monotonic ``deadline``, updating socket timeout per step."""
    import time

    view = memoryview(wire)
    total = len(view)
    sent = 0
    while sent < total:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise TimeoutError("control IPC deadline exceeded")
        sock.settimeout(rem)
        n = sock.send(view[sent:])
        if n <= 0:
            raise OSError("control IPC socket closed while sending")
        sent += n


def _recv_line_with_deadline(sock, deadline, max_bytes=_CONTROL_RESPONSE_MAX_BYTES):
    """Receive one newline-terminated response before monotonic ``deadline``."""
    import time

    buf = b""
    while b"\n" not in buf and len(buf) < max_bytes:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise TimeoutError("control IPC deadline exceeded")
        sock.settimeout(rem)
        chunk = sock.recv(16384)
        if not chunk:
            break
        buf += chunk
    if b"\n" not in buf and len(buf) < max_bytes and time.monotonic() >= deadline:
        raise TimeoutError("control IPC deadline exceeded")
    return buf


def _exchange_control_socket(sock, wire, deadline, max_bytes=_CONTROL_RESPONSE_MAX_BYTES):
    """Send ``wire`` and receive one line over an already-connected socket under one ``deadline``."""
    _send_all_with_deadline(sock, wire, deadline)
    return _recv_line_with_deadline(sock, deadline, max_bytes=max_bytes)


def _try_fast_control_command(argv, env=None):
    """Attempt direct ``control.sock`` IPC for pure ``toggle``/``cancel``; returns ``None`` to fall back."""
    import os

    if os.name == "nt":
        # Windows hotkeys are handled by the resident win_shim process; skip Unix fast path.
        return None
    args = list(sys.argv[1:] if argv is None else argv)
    parsed = _parse_fast_control_args(args)
    if parsed is None:
        return None
    cmd, payload = parsed

    import json
    import socket
    import time

    src_env = os.environ if env is None else env
    rt_dir = _resolve_fast_runtime_dir(src_env)
    if not rt_dir:
        return None
    sock_path = os.path.join(rt_dir, "control.sock")
    if not os.path.exists(sock_path):
        return None

    timeout_sec = FAST_IPC_TIMEOUTS[cmd]
    deadline = time.monotonic() + timeout_sec
    sent = False
    buf = b""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        rem_conn = deadline - time.monotonic()
        if rem_conn <= 0.0:
            raise TimeoutError("control IPC deadline exceeded")
        s.settimeout(rem_conn)
        try:
            s.connect(sock_path)
        except OSError:
            return None
        wire = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        _send_all_with_deadline(s, wire, deadline)
        sent = True
        buf = _recv_line_with_deadline(s, deadline, max_bytes=_CONTROL_RESPONSE_MAX_BYTES)
    except (TimeoutError, socket.timeout):
        sys.stderr.write("agent-voice-input daemon control request timed out\n")
        return 1
    except OSError:
        if not sent:
            return None
        sys.stderr.write(
            "agent-voice-input daemon is not running (run 'agent-voice-input start' first)\n"
        )
        return 1
    finally:
        try:
            s.close()
        except OSError:
            pass

    raw_line = buf.decode("utf-8", errors="replace").strip()
    if not raw_line:
        sys.stderr.write(
            "agent-voice-input daemon is not running (run 'agent-voice-input start' first)\n"
        )
        return 1
    try:
        resp = json.loads(raw_line)
    except ValueError:
        sys.stderr.write("agent-voice-input daemon returned malformed control response\n")
        return 1
    if not isinstance(resp, dict):
        sys.stderr.write("agent-voice-input daemon returned malformed control response\n")
        return 1
    sys.stdout.write(_format_fast_control_line(cmd, resp) + "\n")
    return 0 if resp.get("ok") else 1


def main(argv=None):
    if sys.version_info < (3, 10):
        sys.stderr.write(_format_python_version_error())
        return 1
    fast_rc = _try_fast_control_command(argv)
    if fast_rc is not None:
        return fast_rc
    from agent_voice_input.cli import main as _cli_main

    return _cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
