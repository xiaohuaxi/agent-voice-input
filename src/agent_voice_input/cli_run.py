"""CLI runtime commands (start, stop, once, retry, key-test) and daemon lifecycle helpers."""
from __future__ import annotations

import argparse, dataclasses, errno, os, shlex, stat, subprocess, sys, time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    DAEMON_STOP_GRACEFUL_TIMEOUT_SEC,
    DAEMON_STOP_TERM_TIMEOUT_SEC,
    __version__,
    _os_compat,
)
from ._vendor.py_zerokit import file_lock as _zerokit_file_lock
from .cli_common import (
    _InvalidCredState,
    _PlaceholderState,
    _display_env_file_path,
    _format_agy_opt_in_tip,
    _format_cli_config_flag,
    _format_codex_cli_audio_quota_notice,
    _format_codex_cli_fast_tip,
    _format_codex_cli_upgrade_tip,
    _format_pipeline_rows,
    _format_safe_refiner_warning,
    _is_desktop_ide_integrated_terminal,
    _json_dumps_stdout,
    _kv_line,
    _resolve_invalid_credential_state,
    _resolve_placeholder_state,
)

if TYPE_CHECKING:
    from .config import Config, ProviderCredentials
    from .http_transport import HttpTransport


MACOS_START_WAIT_SEC: float = 25.0
RESTART_INFLIGHT_WAIT_SEC: float = 10.0
RESTART_INFLIGHT_POLL_SEC: float = 0.3
RESTART_PROBE_TIMEOUT_SEC: float = 1.0


_SANDBOX_ENV_DISABLED_VALUES: frozenset[str] = frozenset(
    {"", "0", "false", "no", "none", "off", "disabled", "danger-full-access"}
)


def _detect_sandbox_env(env: Mapping[str, str]) -> str | None:
    """Conservatively detect common coding-agent sandbox environments (returns env var name or None)."""
    for var_name in (
        "CODEX_SANDBOX_NETWORK_DISABLED",
        "CODEX_SANDBOX",
        "CLAUDE_CODE_SANDBOX",
        "SANDBOX_RUNTIME",
    ):
        val = (env.get(var_name) or "").strip().lower()
        if val not in _SANDBOX_ENV_DISABLED_VALUES:
            return var_name
    return None


def _cmd_linux_key_test(env: Mapping[str, str], *, as_json: bool = False) -> int:
    """Native Linux handler for ``key-test`` (never falls back to WSL PowerShell)."""
    from .linux_env import detect_linux_session
    from .linux_hotkeys import get_linux_hotkey_status

    sess = detect_linux_session(env)
    hk_status: dict[str, Any] | None = None
    if sess.kind in ("wayland", "x11") and sess.desktop in ("gnome", "kde"):
        hk_status = get_linux_hotkey_status(env=env)
    desktop_label = "KDE Plasma" if sess.desktop == "kde" else "GNOME"
    payload: dict[str, Any] = {
        "ok": True,
        "platform": "linux",
        "session_kind": sess.kind,
        "desktop": sess.desktop,
        "supported_raw_key_test": False,
        "message": (
            "Native Linux uses desktop shortcuts (e.g. GNOME/KDE global shortcuts or tmux Alt+V) "
            "instead of a low-level raw keyboard hook. Use 'agent-voice-input hotkey status' "
            "to inspect shortcuts and 'agent-voice-input toggle' to test triggering the daemon."
        ),
        "next": ["agent-voice-input hotkey status", "agent-voice-input toggle"],
    }
    if hk_status is not None:
        payload["hotkey_status"] = hk_status
    if as_json:
        print(_json_dumps_stdout(payload, indent=2))
        return 0
    print(_kv_line("Platform", f"native Linux ({sess.desktop} / {sess.kind})"))
    print(_kv_line("Note", payload["message"]))
    if hk_status is not None and hk_status.get("ok"):
        t_slot = hk_status.get("toggle") or {}
        if hk_status.get("configured"):
            print(_kv_line("Hotkey", f"{desktop_label} toggle={t_slot.get('binding')} (registered)"))
        else:
            print(_kv_line("Hotkey", f"{desktop_label} shortcut not configured (run 'agent-voice-input hotkey setup')"))
    print(_kv_line("Next", "run 'agent-voice-input hotkey status' or 'agent-voice-input toggle'"))
    return 0


def _linux_desktop_preflight(
    env: Mapping[str, str], *, require_verified_x11: bool = False
) -> str | None:
    """Validate native Linux desktop session BEFORE stopping old daemon or creating runtime files."""
    if sys.platform != "linux":
        return None
    from .platform_wsl import is_wsl

    if is_wsl(env):
        return None
    from .platform_linux import validate_linux_desktop_session

    try:
        validate_linux_desktop_session(env, require_verified_x11=require_verified_x11)
    except RuntimeError as exc:
        return f"error: {exc}"
    return None


def _run_wav_or_live(
    *,
    wav_file: str | Path | None,
    audio_source: str,
    duration: float,
    dry_run: bool,
    title: str | None,
    cfg: Config,
    env: dict[str, str],
    suppress_stdout_on_paste: bool = False,
    force_print: bool = False,
    clipboard_only: bool = False,
) -> int:
    from .config import (
        get_runtime_dir,
        redact_secrets,
        resolve_credentials,
        validate_local_cli_refiner_config,
    )
    from .refiner import resolve_pipeline_snapshot
    from .control_ipc import (
        append_diag_record,
        compute_package_build_id,
        format_local_iso_ts,
        generate_utterance_id,
    )
    from .daemon import create_platform
    from .daemon_pipeline import build_pipeline_summary, run_pipeline_once
    from .platform_common import ForegroundWindow
    from .platform_wsl import is_wsl

    pkg_build_id = compute_package_build_id()

    if wav_file is not None and not str(wav_file).strip():
        print("error: --file path cannot be empty", file=sys.stderr)
        return 1

    validate_local_cli_refiner_config(cfg, env)
    pipe_snap_pre = resolve_pipeline_snapshot(cfg, env=env)
    creds_pre = pipe_snap_pre.creds
    pipe_pre = pipe_snap_pre.explain(cfg, env)
    resolved_ref_prov = pipe_snap_pre.provider
    inv_pre = _resolve_invalid_credential_state(cfg, env, creds_pre, pipe_pre)
    if inv_pre.asr_key is not None:
        inv_var, inv_rsn = inv_pre.asr_key
        env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
        print(
            f"error: {inv_var} {inv_rsn}; fix it in {env_path} or your shell environment using plain ASCII characters before running 'once'",
            file=sys.stderr,
        )
        return 1
    if wav_file is None:
        ph_pre = _resolve_placeholder_state(cfg, env, creds_pre, pipe_pre)
        if ph_pre.asr_key:
            env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
            print(
                f"error: {ph_pre.asr_key} in {env_path} still uses a template placeholder; "
                "replace it with your real API key before recording",
                file=sys.stderr,
            )
            return 1
        if not bool(pipe_pre["asr"]["ready"]):
            unready_asr_prov = str(pipe_pre["asr"].get("provider") or "").strip().lower()
            if unready_asr_prov == "codex-cli":
                rsn_codex = str(pipe_pre["asr"].get("reason") or "codex-cli audio is not ready")
                print(
                    f"error: {rsn_codex} (run 'codex login' with a ChatGPT subscription or 'agent-voice-input doctor')",
                    file=sys.stderr,
                )
                return 1
            if unready_asr_prov == "agy":
                rsn_agy = str(pipe_pre["asr"].get("reason") or "agy audio is not ready")
                print(
                    f"error: {rsn_agy} (install Antigravity CLI >= 1.6.7, set AGY_BIN, or run 'agent-voice-input doctor')",
                    file=sys.stderr,
                )
                return 1
            env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
            print(
                f"error: no Stage 1 ASR API key configured (add 1 speech key in {env_path} "
                "or run 'agent-voice-input doctor')",
                file=sys.stderr,
            )
            return 1

    is_native_linux = sys.platform == "linux" and not is_wsl(env)
    if is_native_linux and not dry_run:
        from .linux_env import detect_linux_session

        sess_once = detect_linux_session(env)
        if sess_once.kind not in ("wayland", "x11"):
            if wav_file is not None:
                print(
                    f"error: native Linux {sess_once.kind} session has no desktop display for clipboard/paste delivery "
                    "(no cloud API call was made).\n"
                    "Fix: pass '--dry-run' to transcribe without desktop delivery "
                    "(e.g. 'agent-voice-input once --file <wav> --dry-run'), "
                    "or run in a local graphical terminal.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"error: native Linux {sess_once.kind} session has no desktop display for live recording/delivery.\n"
                    "Fix: run 'agent-voice-input once' in a local graphical terminal, "
                    "or transcribe a file with 'agent-voice-input once --file <wav> --dry-run'.",
                    file=sys.stderr,
                )
            return 1

    rt_dir = get_runtime_dir(env, create=True)
    plat = (
        None
        if (wav_file is not None and dry_run and (title is not None or is_native_linux))
        else create_platform(cfg, env=env)
    )
    clip_restore_deadline: float = 0.0
    try:
        if plat is None:
            win = ForegroundWindow(0, "", title or "")
        else:
            standalone_probe = getattr(plat, "probe_standalone_foreground_window", None)
            win = standalone_probe() if callable(standalone_probe) else plat.get_foreground_window()
        if wav_file is not None:
            raw_wav: bytes | str | Path = wav_file
            src = audio_source
        else:
            assert plat is not None
            print(
                "Preparing microphone (grant permission if prompted; wait for 'Speak now')...",
                file=sys.stderr,
                flush=True,
            )
            plat.start_recording(rt_dir)
            print(f"Recording {duration:.1f}s — speak now...", file=sys.stderr, flush=True)
            time.sleep(max(0.2, float(duration)))
            raw_wav, src = plat.stop_recording()
            print("Transcribing...", file=sys.stderr, flush=True)
        try:
            res = run_pipeline_once(
                raw_wav, cfg=cfg, platform=plat, origin_window=win, window_title_override=title,
                audio_source=src, dry_run=dry_run, clipboard_only=clipboard_only, runtime_dir=rt_dir, env=env,
                build_id=pkg_build_id, resolved_asr_provider=pipe_snap_pre.asr_provider,
                resolved_refiner_provider=resolved_ref_prov,
            )
        except Exception as exc:
            creds_err = resolve_credentials(cfg, env)
            saved_p = str(getattr(exc, "_saved_audio_path", "") or "")
            ds_err = str(
                getattr(exc, "_delivery_status", "")
                or ("undelivered_recoverable" if saved_p else "undelivered_unrecoverable")
            )
            err_rec: dict[str, Any] = {
                "id": generate_utterance_id(),
                "ts": format_local_iso_ts(),
                "version": __version__,
                "build_id": pkg_build_id,
                "seq_id": 1,
                "ok": False,
                "audio_source": src,
                "delivery_status": ds_err,
                "error": redact_secrets(str(exc), env, cfg=cfg, extra_secrets=creds_err.all_secret_values()),
            }
            if sk_err := str(getattr(exc, "_skipped_reason", "") or ""):
                err_rec["skipped_reason"] = sk_err
            if pr_err := str(getattr(exc, "_paste_reason", "") or ""):
                err_rec["paste_reason"] = pr_err
            asr_chunks_err = int(getattr(exc, "_asr_chunks", 1) or 1)
            if asr_chunks_err > 1:
                err_rec["asr_chunks"] = asr_chunks_err
                asr_chunk_secs_err = getattr(exc, "_asr_chunk_secs", ())
                if asr_chunk_secs_err:
                    err_rec["asr_chunk_secs"] = list(asr_chunk_secs_err)
            asr_chunk_ms_err = getattr(exc, "_asr_chunk_ms", ())
            if asr_chunk_ms_err:
                err_rec["asr_chunk_ms"] = [max(0, int(x)) for x in asr_chunk_ms_err]
            asr_retries_err = max(
                int(getattr(exc, "_asr_retries", 0) or 0),
                int(getattr(exc, "retries_used", 0) or 0),
            )
            if asr_retries_err > 0:
                err_rec["asr_retries"] = asr_retries_err
            from .asr_base import cap_asr_retry_reasons

            asr_reasons_err = cap_asr_retry_reasons(
                getattr(exc, "_asr_retry_reasons", ()) or getattr(exc, "retry_reasons", ())
            )
            if asr_reasons_err:
                err_rec["asr_retry_reasons"] = list(asr_reasons_err)
            if saved_p:
                err_rec["saved_audio"] = redact_secrets(
                    saved_p, env, cfg=cfg, extra_secrets=creds_err.all_secret_values()
                )
                print(
                    f"[agent-voice-input] saved failed audio: {saved_p} (recover via 'agent-voice-input retry')",
                    file=sys.stderr,
                )
            append_diag_record(rt_dir, err_rec)
            raise
        if (
            plat is not None
            and not dry_run
            and res.paste is not None
            and res.paste.used_clipboard_paste
        ):
            raw_restore_sec = getattr(plat, "async_clipboard_restore_sec", 0.0)
            if (
                isinstance(raw_restore_sec, (int, float))
                and not isinstance(raw_restore_sec, bool)
                and raw_restore_sec > 0.0
            ):
                now_mono = time.monotonic()
                raw_paste_ts = getattr(plat, "_last_clipboard_paste_mono", None)
                base_ts = (
                    float(raw_paste_ts)
                    if isinstance(raw_paste_ts, (int, float))
                    and not isinstance(raw_paste_ts, bool)
                    and 0.0 < float(raw_paste_ts) <= now_mono
                    else now_mono
                )
                clip_restore_deadline = base_ts + float(raw_restore_sec)
        creds_ok = resolve_credentials(cfg, env)
        summary = build_pipeline_summary(
            res.seq_id,
            res,
            dry_run=dry_run,
            redact_fn=lambda s: redact_secrets(s, env, cfg=cfg, extra_secrets=creds_ok.all_secret_values()),
        )
        summary.setdefault("version", __version__)
        summary.setdefault("build_id", pkg_build_id)
        append_diag_record(rt_dir, summary)
        if not res.ok:
            if res.asr_missed_chunks > 0:
                miss_msg = (
                    f"[agent-voice-input] WARN: {res.asr_missed_chunks} voiced audio chunk(s) returned empty ASR"
                )
                if res.saved_audio:
                    miss_msg += f" (saved: {res.saved_audio}; recover via 'agent-voice-input retry')"
                print(miss_msg, file=sys.stderr)
            msg = f"[agent-voice-input] skipped: {res.skipped_reason}"
            if res.skipped_reason == "too_short":
                msg += " (recording too short; speak a short phrase before stopping, or increase --duration)"
            if res.saved_audio:
                msg += f" (saved: {res.saved_audio}; recover via 'agent-voice-input retry')"
            print(msg, file=sys.stderr)
            if res.final_text and not dry_run:
                print(res.final_text)
            return 1
        if res.asr_missed_chunks > 0:
            miss_msg = (
                f"[agent-voice-input] WARN: {res.asr_missed_chunks} voiced audio chunk(s) returned empty ASR"
            )
            if res.saved_audio:
                miss_msg += f" (saved: {res.saved_audio}; recover via 'agent-voice-input retry')"
            print(miss_msg, file=sys.stderr)
        if dry_run and res.asr:
            from .daemon_pipeline import sanitize_model_display

            fb = f" fallback={res.refined.used_fallback}" if (res.refined and res.refined.used_fallback) else ""
            rsn_tag = ""
            if res.refined and (
                (res.refined.used_fallback and res.refined.used_fallback != "single_hop_passthrough")
                or res.refined.warning
            ):
                safe_rsn = _format_safe_refiner_warning(res.refined.warning)
                if safe_rsn:
                    rsn_tag = f" reason={safe_rsn}"
            tok_tag = ""
            if res.refined and res.refined.input_tokens is not None:
                c_tok = res.refined.cached_input_tokens
                if c_tok is not None and res.refined.input_tokens > 0:
                    pct = 100.0 * c_tok / res.refined.input_tokens
                    tok_tag = f" tokens={res.refined.input_tokens}(cached={c_tok},{pct:.0f}%)"
                else:
                    tok_tag = f" tokens={res.refined.input_tokens}"
            if res.refined:
                safe_mod = sanitize_model_display(
                    res.refined.model,
                    redact_fn=lambda s: redact_secrets(
                        s, env, cfg=cfg, extra_secrets=creds_ok.all_secret_values()
                    ),
                )
                r_tag = f"{res.refined.provider}/{safe_mod} {res.refined.latency_ms}ms{fb}{rsn_tag}{tok_tag}"
            else:
                r_tag = "off"
            ch_tag = f" chunks={res.asr_chunks}" if res.asr_chunks > 1 else ""
            print(
                f"[session] {res.session.session_key if res.session else 'none'}\n"
                f"[stage1]  ({res.asr.provider}/{res.asr.model} {res.asr.latency_ms}ms{ch_tag}): {res.asr.text}\n"
                f"[stage2]  ({r_tag}): {res.final_text}",
                file=sys.stderr,
            )
        inline_hw = res.refined.inline_hotwords if res.refined is not None else None
        inline_apply = res.inline_hotwords_apply
        if inline_apply is not None and inline_apply.toast_text:
            print(f"[hotwords] {inline_apply.toast_text}", file=sys.stderr)
        if inline_hw is not None and inline_hw.kind == "pure_command":
            return 0
        if res.paste is not None and res.paste.pasted:
            if suppress_stdout_on_paste:
                print(f"[agent-voice-input] pasted ({len(res.final_text)} chars)", file=sys.stderr)
                if force_print:
                    print(res.final_text)
            else:
                print(res.final_text)
        else:
            if suppress_stdout_on_paste and res.paste is not None and res.paste.clipboard:
                if res.paste.reason == "clipboard_only":
                    print(
                        f"[agent-voice-input] copied to clipboard ({len(res.final_text)} chars; ready to paste)",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"[agent-voice-input] copied to clipboard ({len(res.final_text)} chars; {res.paste.reason})",
                        file=sys.stderr,
                    )
            print(res.final_text)
        return 0
    finally:
        if plat is not None:
            try:
                if clip_restore_deadline > 0.0:
                    rem = clip_restore_deadline - time.monotonic()
                    if rem > 0.0:
                        time.sleep(rem)
            finally:
                plat.close()


def _cmd_once(args: argparse.Namespace, cfg: Config, env: dict[str, str]) -> int:
    return _run_wav_or_live(
        wav_file=args.wav_file,
        audio_source="file",
        duration=args.duration,
        dry_run=args.dry_run,
        title=args.title,
        cfg=cfg,
        env=env,
    )


def _format_copy_last_ts(raw_ts: Any) -> str:
    s = str(raw_ts or "").strip()
    if len(s) >= 19 and s[10] == "T":
        return f"{s[:10]} {s[11:19]}"
    return s or "-"


def _print_copy_last_safe(line: str, *, stream: Any | None = None) -> None:
    """Print one status/metadata/error line without raising UnicodeEncodeError on non-UTF-8 streams."""
    target = sys.stdout if stream is None else stream
    try:
        print(line, file=target)
        return
    except UnicodeEncodeError:
        pass
    enc = getattr(target, "encoding", None) or "ascii"
    try:
        safe_line = line.encode(enc, errors="replace").decode(enc, errors="replace")
    except LookupError:
        safe_line = line.encode("ascii", errors="replace").decode("ascii")
    try:
        print(safe_line, file=target)
    except UnicodeEncodeError:
        print(line.encode("ascii", errors="replace").decode("ascii"), file=target)


def _write_copy_last_utf8_line(text: str, *, stream: Any | None = None) -> None:
    """Write ``copy-last --print`` payload as UTF-8 bytes via ``.buffer`` when available."""
    target = sys.stdout if stream is None else stream
    buf = getattr(target, "buffer", None)
    if buf is not None:
        try:
            target.flush()
        except Exception:
            pass
        buf.write(f"{text}\n".encode("utf-8", errors="replace"))
        try:
            buf.flush()
        except Exception:
            pass
        return
    _print_copy_last_safe(text, stream=target)


def _cmd_copy_last(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    import socket
    from .config import get_runtime_dir, redact_secrets
    from .control_ipc import COPY_LAST_IPC_TIMEOUT_SEC, send_control_command

    list_only = bool(getattr(args, "list_only", False))
    print_text = bool(getattr(args, "print_text", False))
    pos_idx = getattr(args, "index", None)
    opt_idx = getattr(args, "index_opt", None)
    if pos_idx is not None and opt_idx is not None:
        _print_copy_last_safe(
            "error: specify either positional N or --index N, not both", stream=sys.stderr
        )
        return 2
    raw_idx = pos_idx if pos_idx is not None else opt_idx
    if list_only and raw_idx is not None:
        _print_copy_last_safe("error: --list does not accept an index", stream=sys.stderr)
        return 2
    eff_idx = 1 if raw_idx is None else int(raw_idx)
    if eff_idx < 1:
        _print_copy_last_safe(f"error: index must be >= 1 (got {eff_idx})", stream=sys.stderr)
        return 2

    rt_dir = get_runtime_dir(env, create=False)
    payload: dict[str, Any] = {"cmd": "copy_last"}
    if list_only:
        payload["list_only"] = True
        timeout_sec = 8.0
    elif print_text:
        payload["index"] = eff_idx
        payload["print_text"] = True
        timeout_sec = 8.0
    else:
        payload["index"] = eff_idx
        timeout_sec = COPY_LAST_IPC_TIMEOUT_SEC

    try:
        resp = send_control_command(rt_dir, payload, timeout_sec=timeout_sec)
    except (TimeoutError, socket.timeout):
        _print_copy_last_safe(
            "error: agent-voice-input daemon control request timed out while running copy-last",
            stream=sys.stderr,
        )
        return 1
    except Exception:
        _print_copy_last_safe(
            "error: agent-voice-input daemon is not running "
            "(copy-last reads up to 5 recent deliveries from daemon memory, which clears on exit; "
            "enable [archive] in config.toml for persistent history)",
            stream=sys.stderr,
        )
        return 1

    if resp.get("ok"):
        if list_only:
            items = resp.get("items")
            if not isinstance(items, list) or not items:
                _print_copy_last_safe(
                    "No recent deliveries in daemon memory "
                    "(holds up to 5 recent deliveries in RAM and clears on restart; "
                    "enable [archive] in config.toml for persistent history)."
                )
                return 0
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                idx_lbl = item.get("index", "-")
                ts_lbl = _format_copy_last_ts(item.get("ts"))
                chars = int(item.get("chars") or 0)
                cols = [f"{chars} chars"]
                if mode := str(item.get("mode") or "").strip():
                    cols.append(mode)
                if app := str(item.get("target_app") or "").strip():
                    cols.append(app)
                if deliv := str(item.get("delivery_status") or "").strip():
                    cols.append(deliv)
                flags: list[str] = []
                if item.get("redacted"):
                    flags.append("[redacted]")
                elif item.get("oversized"):
                    flags.append("[oversized >256 KiB]")
                suffix = f" {' '.join(flags)}" if flags else ""
                _print_copy_last_safe(f"{idx_lbl}. [{ts_lbl}] {' | '.join(cols)}{suffix}")
            return 0
        if print_text:
            _write_copy_last_utf8_line(str(resp.get("text") or ""))
            return 0
        entry = resp.get("entry") if isinstance(resp.get("entry"), Mapping) else {}
        idx_lbl = entry.get("index", eff_idx)
        chars = int(entry.get("chars") or 0)
        parts = [f"{chars} chars"]
        ts_lbl = _format_copy_last_ts(entry.get("ts"))
        if ts_lbl != "-":
            parts.append(ts_lbl)
        if mode := str(entry.get("mode") or "").strip():
            parts.append(mode)
        if app := str(entry.get("target_app") or "").strip():
            parts.append(app)
        _print_copy_last_safe(f"Copied #{idx_lbl} to clipboard ({', '.join(parts)})")
        return 0

    err_code = str(resp.get("error_code") or "").strip()
    count = int(resp.get("count") or 0)
    if err_code == "empty":
        _print_copy_last_safe(
            "error: no recent deliveries in daemon memory "
            "(holds up to 5 recent deliveries in RAM and clears on restart; "
            "enable [archive] in config.toml for persistent history)",
            stream=sys.stderr,
        )
    elif err_code == "out_of_range":
        _print_copy_last_safe(
            f"error: index {eff_idx} out of range "
            f"(daemon holds {count} recent delivery(s); run 'agent-voice-input copy-last --list')",
            stream=sys.stderr,
        )
    elif err_code == "redacted":
        _print_copy_last_safe(
            f"error: entry #{eff_idx} contained secrets and was not stored in memory "
            "(kept as a placeholder so other deliveries are not copied by mistake)",
            stream=sys.stderr,
        )
    elif err_code == "oversized":
        _print_copy_last_safe(
            f"error: entry #{eff_idx} exceeded the 256 KiB in-memory limit and was not stored "
            "(enable [archive] in config.toml for full-length transcripts)",
            stream=sys.stderr,
        )
    elif err_code == "busy":
        _print_copy_last_safe(
            "error: another copy-last clipboard write is already in progress; please try again",
            stream=sys.stderr,
        )
    elif err_code == "shim_paste_unconfirmed":
        _print_copy_last_safe(
            "error: clipboard write could not be confirmed (shim_paste_unconfirmed); "
            f"run 'agent-voice-input copy-last --print {eff_idx}' to inspect text directly",
            stream=sys.stderr,
        )
    else:
        raw_err = str(resp.get("error") or "copy-last failed").strip() or "copy-last failed"
        _print_copy_last_safe(f"error: {redact_secrets(raw_err, env)}", stream=sys.stderr)
    return 1


def _cmd_retry(args: argparse.Namespace, cfg: Config, env: dict[str, str]) -> int:
    from .audio_proc import get_failed_audio_dir, list_failed_audios, resolve_failed_audio
    from .config import get_runtime_dir

    rt_dir = get_runtime_dir(env, create=False)
    copy_last_tip = (
        "Tip: if a recent dictation missed pasting or pasted old clipboard text, "
        "run 'agent-voice-input copy-last' (or 'agent-voice-input copy-last --list')."
    )
    if args.list_only:
        items = list_failed_audios(rt_dir)
        if not items:
            print(f"no saved failed recordings in {get_failed_audio_dir(rt_dir)}")
            print(copy_last_tip)
            return 0
        for idx, p in enumerate(items, 1):
            try:
                st = p.stat()
                ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
                kb = max(1, int(round(st.st_size / 1024.0)))
            except OSError:
                ts_str, kb = "-", 0
            print(f"{idx}. [{ts_str}] {p.name} ({kb} KB) -> {p}")
        return 0
    try:
        wav_path = resolve_failed_audio(rt_dir, args.target)
    except FileNotFoundError as exc:
        if not list_failed_audios(rt_dir):
            print(f"error: {exc}", file=sys.stderr)
            print(copy_last_tip, file=sys.stderr)
            return 1
        raise
    print(f"[agent-voice-input] retrying failed audio: {wav_path}", file=sys.stderr, flush=True)
    return _run_wav_or_live(
        wav_file=wav_path,
        audio_source="retry",
        duration=0.0,
        dry_run=args.dry_run,
        title=args.title,
        cfg=cfg,
        env=env,
        suppress_stdout_on_paste=True,
        force_print=bool(getattr(args, "print_stdout", False)),
        clipboard_only=(not bool(getattr(args, "paste", False))),
    )


def _sanitize_daemon_tmux_env(env: Mapping[str, str]) -> dict[str, str]:
    """Strip ``TMUX`` / ``TMUX_PANE`` from global daemon env while keeping socket discovery hint."""
    out = dict(env)
    out.pop("TMUX_PANE", None)
    if raw_tmux := out.pop("TMUX", "").strip():
        out.setdefault("AGENT_VOICE_INPUT_TMUX_HINT", raw_tmux)
    return out


_CLI_OVERRIDE_FLAGS: tuple[tuple[str, str], ...] = (
    ("--config", "config"),
    ("--hotkey", "hotkey"),
    ("--asr-provider", "asr"),
    ("--asr-model", "asr_model"),
    ("--asr-api", "asr_api"),
    ("--asr-effort", "asr_effort"),
    ("--refiner-provider", "refiner"),
    ("--refiner-model", "refiner_model"),
    ("--refiner-api", "refiner_api"),
    ("--refiner-effort", "effort"),
)


def _trim_log_file_if_needed(
    log_path: Path, max_bytes: int = 1_048_576, keep_bytes: int = 262_144
) -> None:
    """Atomically retain only the tail of a regular log file once it exceeds ``max_bytes``."""
    try:
        st = os.lstat(log_path)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= max_bytes:
            return
        keep = max(0, int(keep_bytes))
        if keep <= 0:
            tail = b""
        else:
            with open(log_path, "rb") as f:
                if st.st_size > keep:
                    f.seek(st.st_size - keep)
                tail = f.read()
            if st.st_size > keep:
                nl = tail.find(b"\n")
                if 0 <= nl < len(tail) - 1:
                    tail = tail[nl + 1 :]
        tmp_path = log_path.parent / f".{log_path.name}.trim.{os.getpid()}.{time.monotonic_ns()}.tmp"
        fd = os.open(
            str(tmp_path),
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
            0o600,
        )
        closed_by_file = False
        try:
            _os_compat.fchmod_private(fd, 0o600)
            fobj = os.fdopen(fd, "wb")
            closed_by_file = True
            with fobj as tf:
                tf.write(tail)
                tf.flush()
            os.replace(tmp_path, log_path)
        except Exception:
            if not closed_by_file:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    except Exception:
        pass


def _warn_degraded_shim(st: Mapping[str, Any]) -> None:
    if st.get("shim_ok") is False and (se := str(st.get("shim_error") or "").strip()):
        print(
            f"[agent-voice-input] WARN: native hotkey/HUD helper unavailable ({se}); "
            "CLI 'toggle'/'once' remain available.",
            file=sys.stderr,
            flush=True,
        )


def _format_start_missing_key_warning(cfg: Config, env: Mapping[str, str]) -> str:
    from .config import default_env_file_candidates
    from .hotwords import resolve_personal_hotwords_path

    has_cfg_or_env = bool(cfg.config_path) or any(
        p.is_file()
        for p in default_env_file_candidates(env, config_path=cfg.config_path or None)
    )
    env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
    if not has_cfg_or_env:
        hw_path = resolve_personal_hotwords_path(env)
        hw_note = (
            " (also creates starter hotwords/personal.txt)"
            if (hw_path is not None and not hw_path.exists())
            else ""
        )
        return (
            f"no Stage 1 ASR key configured; run 'agent-voice-input init'{hw_note}, "
            f"add a key in {env_path}, then run 'agent-voice-input restart'"
        )
    return (
        f"no Stage 1 ASR key configured; add a key in {env_path}, "
        "then run 'agent-voice-input restart'"
    )


def _format_start_unready_asr_warning(
    cfg: Config,
    env: Mapping[str, str],
    pipe_info: Mapping[str, Any] | None,
) -> str:
    asr_sec = pipe_info.get("asr") if isinstance(pipe_info, Mapping) else None
    asr_prov = (
        str(asr_sec.get("provider") or "").strip().lower()
        if isinstance(asr_sec, Mapping)
        else ""
    )
    if asr_prov == "agy":
        a_reason = str(asr_sec.get("reason") or "").strip() if isinstance(asr_sec, Mapping) else ""
        if a_reason:
            return f"agy audio is not ready ({a_reason}); run 'agent-voice-input doctor' for details"
        return "agy CLI not found in PATH; install Antigravity CLI ('agy' >= 1.6.7), set AGY_BIN, or run 'agent-voice-input doctor'"
    if asr_prov == "codex-cli":
        c_state = str(asr_sec.get("codex_cli_state") or "").strip().lower() if isinstance(asr_sec, Mapping) else ""
        c_reason = str(asr_sec.get("reason") or "").strip() if isinstance(asr_sec, Mapping) else ""
        if c_state == "not_logged_in":
            return (
                "codex-cli audio is not logged in; run 'codex login' "
                "(with a ChatGPT subscription) or run 'agent-voice-input doctor'"
            )
        if c_state == "missing_cli":
            return (
                "codex CLI not found in PATH; install Codex CLI ('codex'), "
                "set CODEX_BIN, or run 'agent-voice-input doctor'"
            )
        if c_state == "other_auth":
            return (
                "codex-cli requires a ChatGPT subscription login (not API-key auth); "
                "run 'codex login' or 'agent-voice-input doctor'"
            )
        if c_reason:
            return f"codex-cli audio is not ready ({c_reason}); run 'agent-voice-input doctor' for details"
        return "codex-cli audio is not ready; run 'codex login' or 'agent-voice-input doctor' for details"
    return _format_start_missing_key_warning(cfg, env)


def _format_start_hotkey_row(
    cfg: Config,
    *,
    hotkey_ready: bool = True,
    warming_up: bool = False,
    linux_hotkey: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    if not hotkey_ready:
        if warming_up:
            return None
        return (
            "Hotkey",
            "unavailable (fix warning above, then run 'agent-voice-input restart')",
        )
    if isinstance(linux_hotkey, Mapping):
        toggle_key = str(linux_hotkey.get("key") or "").strip()
        cancel_key = str(linux_hotkey.get("cancel_key") or "").strip()
        desktop = str(linux_hotkey.get("desktop") or "").strip()
        if linux_hotkey.get("query_failed"):
            return (
                "Hotkey",
                "status query failed (run 'agent-voice-input hotkey status' to inspect, or trigger via 'agent-voice-input toggle')",
            )
        if linux_hotkey.get("configured") and toggle_key:
            cancel_part = f" ({cancel_key} to cancel)" if cancel_key else ""
            if linux_hotkey.get("command_valid") is False:
                return (
                    "Hotkey",
                    f"{toggle_key}{cancel_part} — command invalid (run 'agent-voice-input hotkey setup' to repair)",
                )
            return ("Hotkey", f"press {toggle_key} to start/stop{cancel_part}")
        if linux_hotkey.get("manual_required") or desktop not in ("gnome", "kde"):
            return (
                "Hotkey",
                "bind a desktop shortcut to 'agent-voice-input toggle' (run 'agent-voice-input hotkey status' for commands)",
            )
        return (
            "Hotkey",
            "not configured (run 'agent-voice-input hotkey setup' to register a desktop shortcut, or trigger via 'agent-voice-input toggle')",
        )
    hotkey = (cfg.hotkey.key or "RControl").strip() or "RControl"
    mode = (cfg.hotkey.trigger_mode or "tap_toggle").strip().lower()
    if mode == "ptt":
        return (
            "Hotkey",
            f"hold {hotkey} to speak, release to transcribe (press another key to cancel)",
        )
    hc_ms = cfg.hotkey.effective_hold_cancel_ms()
    if hc_ms > 0:
        sec_str = f"{round(hc_ms / 1000.0, 2):g}s"
        return ("Hotkey", f"tap {hotkey} to start/stop (hold {sec_str} to cancel)")
    return ("Hotkey", f"tap {hotkey} to start/stop")


def _build_daemon_child_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    src_root = Path(__file__).resolve().parents[1]
    child_env = _sanitize_daemon_tmux_env(os.environ if base_env is None else base_env)
    if (src_root / "agent_voice_input").is_dir():
        prev_pp = child_env.get("PYTHONPATH", "")
        child_env["PYTHONPATH"] = f"{src_root}{os.pathsep}{prev_pp}" if prev_pp else str(src_root)
    return child_env


@dataclasses.dataclass(frozen=True)
class _MacosGuiPreflight:
    checked: bool = False
    shim_bin: Any = None
    compile_err: str = ""
    sc_ok: bool = False
    sc_json: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    sc_err: str = ""
    blocked_non_gui: bool = False
    block_error: str = ""


def _macos_gui_preflight(
    cfg: Config | None,
    env: Mapping[str, str],
    child_env: Mapping[str, str],
) -> _MacosGuiPreflight:
    """Compile mac_shim and run self-check once so ``restart`` and ``start`` share the exact result."""
    if sys.platform != "darwin" or cfg is None:
        return _MacosGuiPreflight(checked=False)
    from .platform_macos import compile_mac_shim, run_mac_shim_self_check

    shim_bin, pre_err = compile_mac_shim(env=env, cfg=cfg, announce=True)
    if shim_bin is None:
        return _MacosGuiPreflight(
            checked=True,
            shim_bin=None,
            compile_err=str(pre_err or ""),
        )
    sc_ok, sc_json, sc_err = run_mac_shim_self_check(shim_bin, dict(child_env), cfg=cfg)
    aud_st = sc_json.get("audio_status") if (sc_ok and isinstance(sc_json, Mapping)) else None
    allow_non_gui = str(
        env.get("AGENT_VOICE_INPUT_ALLOW_NON_GUI_START")
        or child_env.get("AGENT_VOICE_INPUT_ALLOW_NON_GUI_START")
        or ""
    ).strip().lower() in ("1", "true", "yes")
    blocked = bool(
        sc_ok
        and isinstance(aud_st, Mapping)
        and aud_st.get("has_graphic_session") is False
        and not allow_non_gui
    )
    block_error = (
        "error: refusing to start/restart daemon from a macOS non-GUI/SSH session "
        "(has_graphic_session=false); daemons launched outside a local GUI session "
        "cannot capture real microphone audio under macOS TCC.\n"
        "Fix: open a new non-tmux local macOS GUI terminal window (e.g. Ghostty / iTerm2 / Terminal.app) "
        "and run 'agent-voice-input start' (or 'agent-voice-input restart')."
        if blocked
        else ""
    )
    return _MacosGuiPreflight(
        checked=True,
        shim_bin=shim_bin,
        compile_err=str(pre_err or ""),
        sc_ok=bool(sc_ok),
        sc_json=sc_json if isinstance(sc_json, Mapping) else {},
        sc_err=str(sc_err or ""),
        blocked_non_gui=blocked,
        block_error=block_error,
    )


def _format_daemon_version_tag(raw_ver: Any = None) -> str:
    """Format a daemon version string as ``v<version>``, falling back to local ``__version__``."""
    ver = str(raw_ver or "").strip().lstrip("vV") or __version__
    return f"v{ver}"


def _cmd_start(
    args: argparse.Namespace,
    env: dict[str, str],
    *,
    cfg: Config | None = None,
    restarted_from_pid: int | None = None,
    ping_transport: HttpTransport | None = None,
    macos_preflight: _MacosGuiPreflight | None = None,
) -> int:
    from .cli_common import _format_integrate_tip_lines
    from .config import (
        compute_config_signature,
        ensure_secure_dir,
        explain_pipeline_selection,
        format_archive_summary,
        get_runtime_dir,
        redact_secrets,
        resolve_config_source_path,
        resolve_credentials,
        validate_local_cli_refiner_config,
    )
    from .refiner import resolve_pipeline_snapshot
    from .control_ipc import (
        DIAG_FILENAME,
        _LEGACY_DIAG_FILENAME,
        describe_daemon_drift,
        probe_daemon_status,
        send_control_command,
    )
    from .diagnose import read_redacted_log_tail
    from .platform_macos import classify_macos_mic_permission

    passed_flags = [f for f, attr in _CLI_OVERRIDE_FLAGS if getattr(args, attr, None)]
    has_overrides = bool(passed_flags)
    creds: ProviderCredentials | None = resolve_credentials(cfg, env) if cfg is not None else None
    if cfg is not None:
        validate_local_cli_refiner_config(cfg, env, creds=creds)
    rt_dir_probe = get_runtime_dir(env, create=False)
    if os.path.lexists(rt_dir_probe):
        ensure_secure_dir(rt_dir_probe)
    pipe_info: dict[str, Any] | None = None
    asr_ready: bool | None = None
    empty_ph = _PlaceholderState(hits=(), keys=frozenset(), asr_key=None, refiner_key=None)
    empty_inv = _InvalidCredState(asr_key=None, refiner_key=None)
    ph_state = empty_ph
    inv_state = empty_inv

    def _apply_cred_checks(
        base_pipe: Mapping[str, Any],
    ) -> tuple[dict[str, Any], _PlaceholderState, _InvalidCredState, bool]:
        pipe_copy: dict[str, Any] = {
            k: (dict(v) if isinstance(v, Mapping) else v) for k, v in base_pipe.items()
        }
        ph = empty_ph
        inv = empty_inv
        if cfg is not None and creds is not None:
            ph = _resolve_placeholder_state(cfg, env, creds, pipe_copy)
            inv = _resolve_invalid_credential_state(cfg, env, creds, pipe_copy)
            if (ph.asr_key or inv.asr_key) and isinstance(pipe_copy.get("asr"), dict):
                pipe_copy["asr"]["ready"] = False
            if (ph.refiner_key or inv.refiner_key) and isinstance(pipe_copy.get("refiner"), dict):
                pipe_copy["refiner"]["ready"] = False
        asr_sec = pipe_copy.get("asr")
        asr_ok = bool(asr_sec.get("ready")) if isinstance(asr_sec, Mapping) else False
        return pipe_copy, ph, inv, asr_ok

    def _compute_local_pipe_info(
        *, probe_codex: bool = True
    ) -> tuple[dict[str, Any] | None, _PlaceholderState, _InvalidCredState, bool | None]:
        if cfg is None or creds is None:
            return None, empty_ph, empty_inv, None
        if not probe_codex:
            raw_pipe = explain_pipeline_selection(
                cfg, creds, env, oauth_status={}, resolved_refiner_provider="off"
            )
        else:
            raw_pipe = resolve_pipeline_snapshot(cfg, creds, env).explain(cfg, env)
        return _apply_cred_checks(raw_pipe)

    st = probe_daemon_status(rt_dir_probe, timeout_sec=1.0) if rt_dir_probe.is_dir() else {"ok": False, "state": "stopped"}
    if st.get("ok"):
        _warn_degraded_shim(st)
        cfg_arg_for_sig = getattr(args, "config", None) or (cfg.config_path if cfg is not None and cfg.config_path else None)
        cur_cfg_sig = compute_config_signature(cfg_arg_for_sig, env)
        cur_cfg_path = resolve_config_source_path(cfg_arg_for_sig, env)
        drift = describe_daemon_drift(
            st,
            current_config_sig=cur_cfg_sig,
            current_config_path=cur_cfg_path,
        )
        reasons: list[str] = [drift["reason"]] if drift["drifted"] and drift["reason"] else []
        has_config_drift = bool(drift["config_drift"])
        if has_config_drift and drift["config_drift_reason"]:
            reasons.append(drift["config_drift_reason"])
        run_pipe = st.get("pipeline")
        run_asr = run_pipe.get("asr") if isinstance(run_pipe, Mapping) else None
        run_asr_prov = (
            str(run_asr.get("provider") or "").strip().lower()
            if isinstance(run_asr, Mapping)
            else ""
        )
        if (
            not has_config_drift
            and isinstance(run_asr, Mapping)
            and run_asr.get("ready") is False
            and run_asr_prov not in ("codex-cli", "agy")
        ):
            _, _, _, asr_ready = _compute_local_pipe_info(probe_codex=False)
            if asr_ready is True:
                has_config_drift = True
                reasons.append("running daemon has no Stage 1 ASR key loaded")
        if passed_flags:
            if len(passed_flags) == 1:
                reasons.append(f"new CLI flag passed ({passed_flags[0]})")
            elif len(passed_flags) == 2:
                reasons.append(f"new CLI flags passed ({', '.join(passed_flags)})")
            else:
                reasons.append(f"new CLI flags passed ({len(passed_flags)} overrides)")
        running_ver = _format_daemon_version_tag(st.get("version"))
        print(_kv_line("Daemon", f"already running ({running_ver}, pid={st.get('pid')}, {st.get('state')})"))
        if reasons:
            print(_kv_line("Notice", "; ".join(reasons)))
        shown_pipe: Mapping[str, Any] | None = None
        if isinstance(run_pipe, Mapping) and run_pipe:
            shown_pipe = run_pipe
            for row in _format_pipeline_rows(run_pipe):
                print(row)
        elif cfg is not None and not has_overrides:
            pipe_info, ph_state, inv_state, asr_ready = _compute_local_pipe_info(probe_codex=True)
            if pipe_info is not None:
                shown_pipe = pipe_info
                for row in _format_pipeline_rows(pipe_info, cfg=cfg, creds=creds):
                    print(row)
        running_arch = st.get("archive")
        if isinstance(running_arch, Mapping):
            print(_kv_line("Archive", format_archive_summary(running_arch)))
        elif cfg is not None:
            print(_kv_line("Archive", format_archive_summary(cfg.archive)))
        if codex_quota := _format_codex_cli_audio_quota_notice(shown_pipe):
            print(_kv_line("Quota", codex_quota))
        if codex_tip := _format_codex_cli_upgrade_tip(shown_pipe, cfg=cfg, env=env):
            print(_kv_line("Tip", codex_tip))
        if fast_tip := _format_codex_cli_fast_tip(shown_pipe, cfg=cfg, env=env):
            print(_kv_line("Tip", fast_tip))
        if agy_tip := _format_agy_opt_in_tip(shown_pipe, cfg=cfg, env=env):
            print(_kv_line("Tip", agy_tip))
        cfg_flag = _format_cli_config_flag(getattr(args, "config", None), env)
        if has_config_drift and sys.platform == "darwin":
            next_msg = f"run 'agent-voice-input restart{cfg_flag}' (from a local macOS GUI terminal) to apply changes"
        elif reasons:
            next_msg = f"run 'agent-voice-input restart{cfg_flag}' to apply changes"
        else:
            next_msg = f"run 'agent-voice-input restart{cfg_flag}' to reload config"
        print(_kv_line("Next", next_msg))
        return 0
    if st.get("state") == "unresponsive":
        cfg_flag = _format_cli_config_flag(getattr(args, "config", None), env)
        err_note = redact_secrets(
            str(st.get("error") or "control socket temporarily unresponsive"),
            env,
            cfg=cfg,
        )
        print(_kv_line("Daemon", f"already running (pid={st.get('pid') or '-'}, unresponsive)"))
        print(_kv_line("Detail", err_note))
        print(_kv_line("Next", f"run 'agent-voice-input diagnose' or 'agent-voice-input restart{cfg_flag}'"))
        return 0
    if st.get("state") == "error":
        err_note = redact_secrets(
            str(st.get("error") or "control socket error"),
            env,
            cfg=cfg,
        )
        print(
            f"error: cannot verify daemon state in {rt_dir_probe}: {err_note}",
            file=sys.stderr,
        )
        return 1
    if linux_err := _linux_desktop_preflight(env):
        print(linux_err, file=sys.stderr, flush=True)
        return 1
    rt_dir = get_runtime_dir(env, create=True)
    child_env = _build_daemon_child_env(os.environ)
    from .audio_proc import resolve_ffmpeg_bin
    from .platform_windows import (
        detect_windows_bridge_hotkey_conflicts,
        format_bridge_conflict_warning,
        is_native_windows,
    )

    is_win_native = is_native_windows()
    if is_win_native:
        child_env["AGENT_VOICE_INPUT_RUNTIME_DIR"] = str(rt_dir)
    try:
        ff_found = resolve_ffmpeg_bin(env=env)
    except Exception:
        ff_found = ""
    ff_install = "brew install ffmpeg" if sys.platform == "darwin" else "sudo apt install ffmpeg"
    if not ff_found and not is_win_native:
        print(
            f"[agent-voice-input] WARN: ffmpeg not found (required for audio capture/conversion); install via: {ff_install}",
            file=sys.stderr,
            flush=True,
        )
    win_conflict_warn = ""
    if is_win_native and cfg is not None:
        win_conflicts = detect_windows_bridge_hotkey_conflicts(cfg.hotkey.key, env=env)
        if win_conflicts:
            win_conflict_warn = format_bridge_conflict_warning(cfg.hotkey.key, win_conflicts)
            print(f"[agent-voice-input] WARN: {win_conflict_warn}", file=sys.stderr, flush=True)
    warned_shim = False
    macos_mic_warn = ""
    macos_ssh_note = ""
    if sys.platform == "darwin" and _is_desktop_ide_integrated_terminal(env):
        print(
            "[agent-voice-input] WARN: starting daemon from a desktop IDE integrated terminal; "
            "macOS TCC permissions (Microphone/Accessibility) will bind to the IDE instead of your standalone "
            "GUI terminal. For best reliability, run 'agent-voice-input restart' in a standalone local GUI terminal "
            "(e.g. Ghostty / Terminal.app).",
            file=sys.stderr,
            flush=True,
        )
    if sandbox_var := _detect_sandbox_env(env):
        print(
            f"[agent-voice-input] WARN: coding-agent sandbox detected ({sandbox_var}); "
            "a daemon started inside a sandbox may lose outbound network access or macOS TCC attribution. "
            "If dictation fails or times out, run 'agent-voice-input restart' in your normal local terminal.",
            file=sys.stderr,
            flush=True,
        )
    if sys.platform == "darwin" and cfg is not None:
        pf = (
            macos_preflight
            if (macos_preflight is not None and macos_preflight.checked)
            else _macos_gui_preflight(cfg, env, child_env)
        )
        if pf.blocked_non_gui:
            print(pf.block_error, file=sys.stderr, flush=True)
            return 1
        shim_bin, pre_err = pf.shim_bin, pf.compile_err
        if shim_bin is None:
            if pre_err:
                warned_shim = True
                print(
                    f"[agent-voice-input] WARN: native hotkey/HUD helper unavailable ({pre_err}); "
                    "daemon will start in CLI-only mode ('toggle'/'once').",
                    file=sys.stderr,
                    flush=True,
                )
            ssh_env = (
                {**child_env, **{k: env[k] for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY") if k in env}}
            )
            if (ssh_warn := classify_macos_mic_permission({"mic_auth": "not_determined"}, ssh_env)) is not None:
                macos_mic_warn = redact_secrets(str(ssh_warn), env, cfg=cfg)
                print(
                    f"[agent-voice-input] WARN: {macos_mic_warn}",
                    file=sys.stderr,
                    flush=True,
                )
        else:
            sc_ok, sc_json = pf.sc_ok, pf.sc_json
            if sc_ok:
                aud_st = sc_json.get("audio_status")
                perm_env = (
                    {**child_env, **{k: env[k] for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY") if k in env}}
                )
                if (
                    isinstance(aud_st, Mapping)
                    and (perm_err := classify_macos_mic_permission(aud_st, perm_env)) is not None
                ):
                    macos_mic_warn = redact_secrets(str(perm_err), env, cfg=cfg)
                    print(
                        f"[agent-voice-input] WARN: {macos_mic_warn}",
                        file=sys.stderr,
                        flush=True,
                    )
                elif isinstance(aud_st, Mapping) and str(aud_st.get("mic_auth") or "").strip().lower() == "authorized":
                    has_ssh_env = any(
                        str(perm_env.get(k) or "").strip() for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
                    )
                    has_remote_session = (
                        aud_st.get("has_graphic_session") is False
                        or aud_st.get("is_remote_session") is True
                    )
                    if has_remote_session or has_ssh_env:
                        ssh_label = (
                            "remote/SSH shell detected"
                            if has_remote_session
                            else "SSH environment variable detected"
                        )
                        macos_ssh_note = (
                            f"{ssh_label}; if microphone records silence, "
                            "run 'agent-voice-input restart' from a local macOS GUI terminal"
                        )
                if (
                    sc_json.get("ax_trusted") is False
                    and cfg.hotkey.scope != "terminals"
                ):
                    print(
                        "[agent-voice-input] Tip: macOS Accessibility is not granted for the terminal starting "
                        "the daemon (Ghostty/tmux direct delivery works; grant Accessibility to this terminal "
                        'for auto-paste in other apps: open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility")',
                        file=sys.stderr,
                        flush=True,
                    )
    cmd = [
        sys.executable,
        "-m",
        "agent_voice_input.cli",
        "daemon",
        *(
            x
            for f, attr in _CLI_OVERRIDE_FLAGS
            if (v := getattr(args, attr, None))
            for x in (f, v)
        ),
    ]
    log_path = rt_dir / "daemon.log"
    _trim_log_file_if_needed(log_path)
    try:
        st_before = os.lstat(log_path)
        start_offset = st_before.st_size if stat.S_ISREG(st_before.st_mode) else 0
    except OSError:
        start_offset = 0
    proc = _os_compat.spawn_detached_daemon(
        cmd,
        log_path=log_path,
        env=child_env,
        popen_fn=subprocess.Popen,
    )
    from .platform_wsl import (
        WSL_COLD_START_PROGRESS_MSG,
        WSL_SHIM_COLD_TIMEOUT_SEC,
        _WSL_SLOW_START_NOTICE_SEC,
        is_wsl,
    )

    is_wsl_host = sys.platform != "darwin" and not is_win_native and is_wsl(env)
    is_win_shim_host = is_wsl_host or is_win_native
    start_wait_sec = WSL_SHIM_COLD_TIMEOUT_SEC if is_win_shim_host else MACOS_START_WAIT_SEC
    start_t0 = time.monotonic()
    deadline = start_t0 + start_wait_sec
    wsl_progress_announced = False
    while (now := time.monotonic()) < deadline:
        if proc.poll() is not None:
            print(f"daemon exited early (rc={proc.returncode}); check {log_path}", file=sys.stderr)
            if diag := read_redacted_log_tail(log_path, start_offset, env, cfg=cfg):
                print(diag, file=sys.stderr)
            return 1
        if (
            is_win_shim_host
            and not wsl_progress_announced
            and (now - start_t0) >= _WSL_SLOW_START_NOTICE_SEC
        ):
            wsl_progress_announced = True
            print(WSL_COLD_START_PROGRESS_MSG, file=sys.stderr, flush=True)
        try:
            if (st := send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=0.5)).get("ok"):
                if not warned_shim:
                    _warn_degraded_shim(st)
                daemon_pipe = st.get("pipeline")
                if isinstance(daemon_pipe, Mapping) and daemon_pipe:
                    pipe_info, ph_state, inv_state, asr_ready = _apply_cred_checks(daemon_pipe)
                else:
                    pipe_info, ph_state, inv_state, asr_ready = _compute_local_pipe_info(
                        probe_codex=True
                    )
                new_pid = st.get("pid")
                started_ver = _format_daemon_version_tag(st.get("version"))
                if restarted_from_pid is not None and restarted_from_pid > 0:
                    print(_kv_line("Daemon", f"restarted ({started_ver}, pid={restarted_from_pid} -> {new_pid})"))
                else:
                    print(_kv_line("Daemon", f"started ({started_ver}, pid={new_pid})"))
                for row in _format_pipeline_rows(pipe_info, cfg=cfg, creds=creds):
                    print(row)
                started_arch = st.get("archive")
                if isinstance(started_arch, Mapping):
                    print(_kv_line("Archive", format_archive_summary(started_arch)))
                elif cfg is not None:
                    print(_kv_line("Archive", format_archive_summary(cfg.archive)))
                if not ff_found and not is_win_native:
                    print(
                        _kv_line(
                            "Warning",
                            f"ffmpeg not found (required for audio capture); install via '{ff_install}' then run 'agent-voice-input restart'",
                        )
                    )
                if win_conflict_warn:
                    print(_kv_line("Warning", win_conflict_warn))
                if macos_mic_warn:
                    print(_kv_line("Warning", macos_mic_warn))
                elif macos_ssh_note:
                    print(_kv_line("Note", macos_ssh_note))
                if cfg is not None and asr_ready is not None:
                    hotkey_ok = st.get("shim_ok") is True
                    if not asr_ready:
                        if ph_state.asr_key:
                            env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                            print(
                                _kv_line(
                                    "Warning",
                                    f"{ph_state.asr_key} in {env_path} still uses a template placeholder; "
                                    "replace it with your real API key, then run 'agent-voice-input restart'",
                                )
                            )
                        elif inv_state.asr_key is not None:
                            inv_var, inv_rsn = inv_state.asr_key
                            env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                            print(
                                _kv_line(
                                    "Warning",
                                    f"{inv_var} {inv_rsn}; fix it in {env_path} or your shell environment with plain ASCII characters, "
                                    "then run 'agent-voice-input restart'",
                                )
                            )
                        else:
                            print(_kv_line("Warning", _format_start_unready_asr_warning(cfg, env, pipe_info)))
                    if ph_state.refiner_key and ph_state.refiner_key != ph_state.asr_key:
                        env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                        print(
                            _kv_line(
                                "Warning",
                                f"{ph_state.refiner_key} in {env_path} still uses a template placeholder (Stage 2 refiner); "
                                "replace it with your real API key, then run 'agent-voice-input restart'",
                            )
                        )
                    elif inv_state.refiner_key is not None and (
                        inv_state.asr_key is None or inv_state.refiner_key[0] != inv_state.asr_key[0]
                    ):
                        inv_var, inv_rsn = inv_state.refiner_key
                        env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                        print(
                            _kv_line(
                                "Warning",
                                f"{inv_var} {inv_rsn} (Stage 2 refiner); fix it in {env_path} or your shell environment, "
                                "then run 'agent-voice-input restart'",
                            )
                        )
                    linux_hk: Mapping[str, Any] | None = None
                    if sys.platform == "linux" and not is_wsl_host:
                        live_hk = st.get("hotkey")
                        if (
                            isinstance(live_hk, Mapping)
                            and live_hk.get("backend") == "linux_desktop"
                            and live_hk.get("live_queried") is not False
                        ):
                            linux_hk = live_hk
                        else:
                            from .linux_hotkeys import describe_linux_hotkey_status

                            hk_scope = (
                                str(live_hk.get("scope") or "").strip().lower()
                                if isinstance(live_hk, Mapping)
                                else ""
                            ) or cfg.hotkey.scope
                            linux_hk = describe_linux_hotkey_status(env, scope=hk_scope)
                    if hk_row := _format_start_hotkey_row(
                        cfg, hotkey_ready=hotkey_ok, linux_hotkey=linux_hk
                    ):
                        print(_kv_line(hk_row[0], hk_row[1]))
                    if (
                        asr_ready
                        and hotkey_ok
                        and (ff_found or is_win_native)
                        and not macos_mic_warn
                        and not (rt_dir / DIAG_FILENAME).exists()
                        and not (rt_dir / _LEGACY_DIAG_FILENAME).exists()
                    ):
                        if linux_hk is not None:
                            tkey = str(linux_hk.get("key") or "").strip()
                            if linux_hk.get("query_failed"):
                                tip_msg = "run 'agent-voice-input hotkey status' to check desktop shortcuts, or trigger via 'agent-voice-input toggle'"
                            elif linux_hk.get("configured") and tkey and linux_hk.get("command_valid") is False:
                                tip_msg = "run 'agent-voice-input hotkey setup' to repair the desktop shortcut command, or run 'agent-voice-input toggle'"
                            elif linux_hk.get("configured") and tkey:
                                tip_msg = f"press {tkey} to test live, or run 'agent-voice-input once --duration 4 --dry-run'"
                            elif linux_hk.get("desktop") in ("gnome", "kde"):
                                tip_msg = "run 'agent-voice-input hotkey setup' to register a desktop shortcut, or run 'agent-voice-input toggle'"
                            else:
                                tip_msg = "trigger via your desktop shortcut or 'agent-voice-input toggle', or run 'agent-voice-input once --duration 4 --dry-run'"
                            print(_kv_line("Tip", tip_msg))
                        else:
                            hk = (cfg.hotkey.key or "RControl").strip() or "RControl"
                            verb = (
                                "hold"
                                if (cfg.hotkey.trigger_mode or "tap_toggle").strip().lower() == "ptt"
                                else "tap"
                            )
                            print(
                                _kv_line(
                                    "Tip",
                                    f"{verb} {hk} to test live, or run 'agent-voice-input once --duration 4 --dry-run'",
                                )
                            )
                for tip_line in _format_integrate_tip_lines(env):
                    print(tip_line)
                if codex_quota := _format_codex_cli_audio_quota_notice(pipe_info):
                    print(_kv_line("Quota", codex_quota))
                if codex_tip := _format_codex_cli_upgrade_tip(pipe_info, cfg=cfg, env=env):
                    print(_kv_line("Tip", codex_tip))
                if agy_tip := _format_agy_opt_in_tip(pipe_info, cfg=cfg, env=env):
                    print(_kv_line("Tip", agy_tip))
                preflight_rows: list[tuple[str, str]] = []
                if cfg is not None and creds is not None and pipe_info is not None:
                    try:
                        from .cli_ping import STARTUP_PREFLIGHT_TIMEOUT_SEC, _run_startup_preflight_ping

                        preflight_rows = _run_startup_preflight_ping(
                            cfg=cfg,
                            creds=creds,
                            env=env,
                            pipe_info=pipe_info,
                            transport=ping_transport,
                            timeout_sec=STARTUP_PREFLIGHT_TIMEOUT_SEC,
                        )
                        for lbl, val in preflight_rows:
                            print(_kv_line(lbl, val))
                    except Exception:
                        pass
                if fast_tip := _format_codex_cli_fast_tip(pipe_info, cfg=cfg, env=env):
                    if not any(lbl == "Tip" and val == fast_tip for lbl, val in preflight_rows):
                        print(_kv_line("Tip", fast_tip))
                return 0
        except Exception:
            time.sleep(0.15)
    pipe_info, ph_state, inv_state, asr_ready = _compute_local_pipe_info(probe_codex=True)
    local_ver = _format_daemon_version_tag()
    if restarted_from_pid is not None and restarted_from_pid > 0:
        print(
            _kv_line(
                "Daemon",
                f"restarting ({local_ver}, pid={restarted_from_pid} -> {proc.pid}, socket warming up)",
            )
        )
    else:
        print(_kv_line("Daemon", f"starting ({local_ver}, pid={proc.pid}, socket warming up)"))
    for row in _format_pipeline_rows(pipe_info, cfg=cfg, creds=creds):
        print(row)
    if cfg is not None:
        print(_kv_line("Archive", format_archive_summary(cfg.archive)))
    if not ff_found and not is_win_native:
        print(
            _kv_line(
                "Warning",
                f"ffmpeg not found (required for audio capture); install via '{ff_install}' then run 'agent-voice-input restart'",
            )
        )
    if win_conflict_warn:
        print(_kv_line("Warning", win_conflict_warn))
    if macos_mic_warn:
        print(_kv_line("Warning", macos_mic_warn))
    elif macos_ssh_note:
        print(_kv_line("Note", macos_ssh_note))
    if cfg is not None and asr_ready is not None:
        if not asr_ready:
            if ph_state.asr_key:
                env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                print(
                    _kv_line(
                        "Warning",
                        f"{ph_state.asr_key} in {env_path} still uses a template placeholder; "
                        "replace it with your real API key, then run 'agent-voice-input restart'",
                    )
                )
            elif inv_state.asr_key is not None:
                inv_var, inv_rsn = inv_state.asr_key
                env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                print(
                    _kv_line(
                        "Warning",
                        f"{inv_var} {inv_rsn}; fix it in {env_path} or your shell environment with plain ASCII characters, "
                        "then run 'agent-voice-input restart'",
                    )
                )
            else:
                print(_kv_line("Warning", _format_start_unready_asr_warning(cfg, env, pipe_info)))
        if hk_row := _format_start_hotkey_row(cfg, hotkey_ready=False, warming_up=True):
            print(_kv_line(hk_row[0], hk_row[1]))
    if codex_quota := _format_codex_cli_audio_quota_notice(pipe_info):
        print(_kv_line("Quota", codex_quota))
    if codex_tip := _format_codex_cli_upgrade_tip(pipe_info, cfg=cfg, env=env):
        print(_kv_line("Tip", codex_tip))
    if agy_tip := _format_agy_opt_in_tip(pipe_info, cfg=cfg, env=env):
        print(_kv_line("Tip", agy_tip))
    return 0


def _try_open_daemon_lock_fd(rt_dir: Path) -> int | None:
    lock_file = rt_dir / "daemon.lock"
    try:
        pre_st = os.lstat(lock_file)
    except OSError:
        return None
    if _os_compat.is_reparse_link(pre_st) or not stat.S_ISREG(pre_st.st_mode):
        return None
    flags = (
        os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(str(lock_file), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not _os_compat.is_owned_by_current_user(st):
            os.close(fd)
            return None
        os.set_inheritable(fd, False)
        return fd
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _wait_daemon_lock_free(rt_dir: Path, timeout_sec: float = 6.0) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    while True:
        if not (rt_dir / "daemon.lock").exists():
            return True
        fd = _try_open_daemon_lock_fd(rt_dir)
        if fd is None:
            return False
        acquired = False
        try:
            with _zerokit_file_lock.fd_lock(fd, blocking=False):
                acquired = True
            return True
        except _zerokit_file_lock.LockBusyError:
            pass
        except OSError:
            if acquired:
                return True
            return False
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _read_pid_file(pid_file: Path) -> int:
    try:
        val = int(pid_file.read_text(encoding="utf-8").strip()) if pid_file.is_file() else 0
        return val if val > 0 else 0
    except (OSError, ValueError):
        return 0


def _probe_pid_liveness(pid: int) -> str:
    """Return ``'gone'``, ``'alive'``, or ``'perm'`` via cross-platform liveness probing."""
    return _os_compat.probe_pid_liveness(pid)


def _read_process_cmdline(pid: int) -> list[str] | None:
    """Best-effort read of argv tokens for ``pid`` (Windows CIM, Linux ``/proc``, or POSIX ``ps``)."""
    if pid <= 0:
        return None
    handled, native_tokens = _os_compat.try_read_native_process_cmdline(pid)
    if handled:
        return native_tokens
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    try:
        if proc_cmdline.is_file():
            raw = proc_cmdline.read_bytes()
            if raw:
                return [tok.decode("utf-8", errors="replace") for tok in raw.split(b"\x00") if tok]
    except OSError:
        pass
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1.5,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    line = (proc.stdout or "").strip()
    if not line:
        return None
    try:
        return shlex.split(line)
    except ValueError:
        return line.split()


def _is_avi_daemon_pid(pid: int) -> bool | None:
    """Return True if ``pid`` is confirmed to be an ``agent-voice-input daemon`` process."""
    if pid <= 0 or pid == os.getpid():
        return False
    tokens = _read_process_cmdline(pid)
    if not tokens:
        return None
    has_avi = any("agent-voice-input" in t or "agent_voice_input" in t for t in tokens)
    has_daemon = any(t == "daemon" for t in tokens)
    return bool(has_avi and has_daemon)


def _resolve_daemon_target_pid(rt_dir: Path) -> int:
    from .control_ipc import _inspect_daemon_lock_holder

    if rt_dir.is_dir():
        locked, holder_pid = _inspect_daemon_lock_holder(rt_dir)
        if locked and holder_pid is not None and holder_pid > 0:
            return holder_pid
    return _read_pid_file(rt_dir / "daemon.pid")


def _classify_daemon_busy_status(status: Mapping[str, Any]) -> tuple[str, str, int]:
    """Classify a ``probe_daemon_status`` result for ``restart`` busy avoidance.

    Returns ``(kind, state, pending_count)`` where ``kind`` is one of
    ``"recording"``, ``"inflight"``, ``"idle"``, ``"stopped"``, or ``"unresponsive"``.
    """
    raw_state = str(status.get("state") or "").strip().lower()
    raw_pending = status.get("pending_count")
    if isinstance(raw_pending, bool) or raw_pending is None:
        pending = 0
    else:
        try:
            pending = max(0, int(raw_pending))
        except (TypeError, ValueError):
            pending = 0
    if status.get("ok") is True:
        if raw_state == "recording":
            return ("recording", "recording", pending)
        if raw_state in ("recognizing", "refining") or pending > 0:
            return ("inflight", raw_state or "idle", pending)
        return ("idle", raw_state or "idle", 0)
    if raw_state == "stopped":
        return ("stopped", "stopped", 0)
    return ("unresponsive", raw_state or "unresponsive", 0)


def _format_busy_detail(state: str, pending: int) -> str:
    label = state or "busy"
    if pending > 0:
        return f"{label} (pending={pending})"
    return label


def _extract_positive_pid(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _guard_restart_if_busy(
    rt_dir: Path,
    *,
    expected_pid: int | None = None,
    wait_sec: float = RESTART_INFLIGHT_WAIT_SEC,
    poll_sec: float = RESTART_INFLIGHT_POLL_SEC,
    probe_timeout_sec: float = RESTART_PROBE_TIMEOUT_SEC,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    probe_fn: Callable[..., Mapping[str, Any]] | None = None,
    observed_pid_out: list[int] | None = None,
) -> int:
    """Avoid interrupting active recording or in-flight transcription on ``restart``.

    Returns ``0`` to proceed with stop/start, ``1`` to refuse while busy or replaced, or ``130`` on Ctrl+C.
    """
    # Deliberately stays CLI-side (no shutdown(if_idle) IPC): keeps the IPC contract unchanged and
    # accepts the tiny TOCTOU window between status->idle and stop; deferred-paste text is already in clipboard.
    now_fn = time.monotonic if clock is None else clock
    do_sleep = time.sleep if sleep_fn is None else sleep_fn
    if probe_fn is None:
        from .control_ipc import probe_daemon_status

        probe_fn = probe_daemon_status

    tracked_pid = _extract_positive_pid(expected_pid)
    if tracked_pid is not None and observed_pid_out is not None:
        observed_pid_out.append(tracked_pid)

    def _track_or_check_pid(status: Mapping[str, Any], *, waiting: bool) -> int | None:
        nonlocal tracked_pid
        is_ok = status.get("ok") is True
        is_waiting_locked_unresponsive = (
            waiting
            and tracked_pid is not None
            and status.get("state") == "unresponsive"
            and bool(status.get("lock_held"))
        )
        if not is_ok and not is_waiting_locked_unresponsive:
            return None
        probe_pid = _extract_positive_pid(status.get("pid"))
        if probe_pid is None:
            return None
        if tracked_pid is None:
            tracked_pid = probe_pid
            if observed_pid_out is not None:
                observed_pid_out.append(probe_pid)
            return None
        if probe_pid != tracked_pid:
            phase = "while waiting" if waiting else "before restart"
            print(
                f"daemon instance changed {phase} (pid={tracked_pid} -> {probe_pid}); "
                "cancelling restart and leaving new daemon untouched.",
                file=sys.stderr,
                flush=True,
            )
            return 1
        return None

    try:
        st = probe_fn(rt_dir, timeout_sec=probe_timeout_sec)
    except KeyboardInterrupt:
        print(
            "restart cancelled while checking daemon state; existing daemon left untouched.",
            file=sys.stderr,
            flush=True,
        )
        return 130

    if (pid_rc := _track_or_check_pid(st, waiting=False)) is not None:
        return pid_rc

    kind, state, pending = _classify_daemon_busy_status(st)
    if kind in ("idle", "stopped"):
        return 0
    if kind == "unresponsive":
        print(
            f"[agent-voice-input] daemon {state}; proceeding with restart recovery...",
            file=sys.stderr,
            flush=True,
        )
        return 0
    if kind == "recording":
        detail = _format_busy_detail(state, pending)
        print(
            f"daemon busy ({detail}): refusing to interrupt active recording; existing daemon left untouched. "
            "Retry after recording finishes, or pass '--force' to restart immediately.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    # kind == "inflight"
    last_busy_state = state
    last_busy_pending = pending
    last_probe_unresponsive = False
    wait_budget = max(0.0, float(wait_sec))
    poll_interval = max(0.01, float(poll_sec))
    wait_label = f"{wait_budget:g}s"
    detail = _format_busy_detail(state, pending)
    print(
        f"[agent-voice-input] daemon busy ({detail}); waiting up to {wait_label} for in-flight work to finish "
        "(press Ctrl+C to cancel, or use '--force' to restart immediately)...",
        file=sys.stderr,
        flush=True,
    )
    deadline = now_fn() + wait_budget
    try:
        while True:
            remaining = deadline - now_fn()
            if remaining <= 1e-9:
                break
            do_sleep(min(poll_interval, remaining))
            remaining = deadline - now_fn()
            if remaining <= 1e-9:
                break
            st = probe_fn(rt_dir, timeout_sec=min(probe_timeout_sec, remaining))
            probe_done_at = now_fn()
            if (pid_rc := _track_or_check_pid(st, waiting=True)) is not None:
                return pid_rc
            kind, state, pending = _classify_daemon_busy_status(st)
            if kind == "recording":
                rec_detail = _format_busy_detail(state, pending)
                print(
                    f"daemon busy ({rec_detail}): a new recording started while waiting; existing daemon left untouched. "
                    "Retry after recording finishes, or pass '--force' to restart immediately.",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            if probe_done_at > deadline:
                if kind == "inflight":
                    last_busy_state = state
                    last_busy_pending = pending
                    last_probe_unresponsive = False
                elif kind == "unresponsive":
                    last_probe_unresponsive = True
                break
            if kind in ("idle", "stopped"):
                return 0
            if kind == "inflight":
                last_busy_state = state
                last_busy_pending = pending
                last_probe_unresponsive = False
            else:
                # Daemon was already confirmed busy: never treat a transient timeout/error as idle
                # or force-stop it; keep consuming the remaining wait budget.
                last_probe_unresponsive = True
    except KeyboardInterrupt:
        print(
            "restart cancelled while waiting for daemon to become idle; existing daemon left untouched.",
            file=sys.stderr,
            flush=True,
        )
        return 130

    timeout_detail = _format_busy_detail(last_busy_state, last_busy_pending)
    if last_probe_unresponsive:
        busy_label = f"last confirmed: {timeout_detail}; latest status probe unresponsive"
    else:
        busy_label = timeout_detail
    print(
        f"daemon busy ({busy_label}): still not idle after {wait_label}; existing daemon left untouched. "
        "Retry shortly, or pass '--force' to restart immediately.",
        file=sys.stderr,
        flush=True,
    )
    return 1


def _try_claim_daemon_lock(
    rt_dir: Path, deadline: float
) -> _zerokit_file_lock.FileLock | None:
    lock_file = rt_dir / "daemon.lock"
    while True:
        try:
            return _zerokit_file_lock.acquire(lock_file, blocking=False, mode=0o600)
        except _zerokit_file_lock.LockBusyError:
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)
        except OSError:
            return None


def _cmd_stop(
    env: dict[str, str],
    *,
    quiet: bool = False,
    expected_pid: int | None = None,
    graceful_timeout_sec: float = DAEMON_STOP_GRACEFUL_TIMEOUT_SEC,
    term_timeout_sec: float = DAEMON_STOP_TERM_TIMEOUT_SEC,
) -> int:
    from .config import get_runtime_dir
    from .control_ipc import (
        _inspect_daemon_lock_holder,
        control_endpoint_path,
        has_control_endpoint,
        send_control_command,
    )

    rt_dir = get_runtime_dir(env, create=False)
    pid_file = rt_dir / "daemon.pid"
    exp_pid = _extract_positive_pid(expected_pid)

    ipc_target_pid = 0
    if exp_pid is not None:
        if not rt_dir.is_dir():
            if not quiet:
                print(_kv_line("Daemon", "stopped (not running)"))
            return 0
        locked_pre, holder_pre = _inspect_daemon_lock_holder(rt_dir)
        holder_pre_pid = _extract_positive_pid(holder_pre)
        file_pid = _read_pid_file(pid_file)
        cur_live_pid: int | None = None
        if locked_pre and holder_pre_pid is not None:
            cur_live_pid = holder_pre_pid
        elif file_pid > 0:
            file_liveness = _probe_pid_liveness(file_pid)
            if file_liveness in ("alive", "perm") or (locked_pre and file_pid == exp_pid):
                cur_live_pid = file_pid
        if cur_live_pid is not None and cur_live_pid != exp_pid:
            print(
                f"error: daemon instance in {rt_dir} changed (current pid={cur_live_pid}, expected pid={exp_pid}); "
                "refusing to stop the new daemon instance",
                file=sys.stderr,
            )
            return 1
        if cur_live_pid == exp_pid or locked_pre:
            pid = exp_pid
            ipc_target_pid = exp_pid
        else:
            pid = 0
            if has_control_endpoint(rt_dir):
                ipc_target_pid = exp_pid
    else:
        # Resolves unique lock-holder PID from daemon.lock first, falling back to daemon.pid.
        pid = _resolve_daemon_target_pid(rt_dir)
        ipc_target_pid = pid

    shutdown_sent = False
    pid_mismatch_actual: int | None = None
    if ipc_target_pid > 0:
        try:
            resp = send_control_command(
                rt_dir, {"cmd": "shutdown", "expected_pid": ipc_target_pid}, timeout_sec=1.5
            )
            if isinstance(resp, Mapping) and resp.get("ok") is False:
                if str(resp.get("error") or "") == "pid_mismatch":
                    pid_mismatch_actual = _extract_positive_pid(resp.get("pid")) or 0
            else:
                shutdown_sent = True
                if pid <= 0:
                    pid = ipc_target_pid
        except Exception:
            pass

    if pid_mismatch_actual is not None:
        actual_note = f"pid={pid_mismatch_actual}" if pid_mismatch_actual > 0 else "unknown pid"
        print(
            f"error: daemon instance in {rt_dir} changed before shutdown ({actual_note}, initial pid={ipc_target_pid}); "
            "refusing to stop the new daemon instance",
            file=sys.stderr,
        )
        return 1

    lock_confirmed_free = not rt_dir.is_dir()
    sigterm_sent = False
    lock_owner_changed = False
    lock_holder_for_err: int | None = None
    lfd: _zerokit_file_lock.FileLock | None = None

    if rt_dir.is_dir():
        # Phase 1: wait for graceful shutdown. On Windows, Phase 2 is hard TerminateProcess
        # (no signal handler / finally flush), so even when IPC failed or timed out (e.g.
        # control.json already removed during in-progress shutdown or duplicate stop/restart),
        # give the lock holder the graceful timeout window before escalating.
        if shutdown_sent:
            phase1_wait_sec = max(0.0, float(graceful_timeout_sec))
        elif pid > 0:
            phase1_wait_sec = _os_compat.stop_ipc_failed_grace_wait_sec(graceful_timeout_sec)
        else:
            phase1_wait_sec = 0.0
        graceful_dl = time.monotonic() + phase1_wait_sec
        lfd = _try_claim_daemon_lock(rt_dir, graceful_dl)
        if lfd is not None:
            lock_confirmed_free = True
        else:
            # Phase 2: escalate to forced termination only if initial target pid > 0 was known and
            # daemon.lock is still confirmed held by that exact same pid.
            locked_now, holder_pid = _inspect_daemon_lock_holder(rt_dir)
            if pid > 0 and locked_now and holder_pid == pid:
                if _probe_pid_liveness(pid) == "alive" and _is_avi_daemon_pid(pid) is True:
                    if _os_compat.terminate_process(pid, posix_kill=os.kill):
                        sigterm_sent = True
                term_dl = time.monotonic() + max(0.0, float(term_timeout_sec))
                lfd = _try_claim_daemon_lock(rt_dir, term_dl)
                if lfd is not None:
                    lock_confirmed_free = True
            elif not locked_now:
                lfd = _try_claim_daemon_lock(rt_dir, time.monotonic())
                if lfd is not None:
                    lock_confirmed_free = True
            else:
                lock_owner_changed = True
                lock_holder_for_err = holder_pid

        if lfd is not None:
            try:
                cur_pid = _read_pid_file(pid_file)
                cur_liveness = _probe_pid_liveness(cur_pid)
                init_liveness = _probe_pid_liveness(pid)
                if init_liveness != "perm" and cur_liveness != "perm":
                    for stale in (pid_file, control_endpoint_path(rt_dir)):
                        try:
                            stale.unlink(missing_ok=True)
                        except OSError:
                            pass
            finally:
                try:
                    lfd.release()
                except OSError:
                    pass

    pid_liveness = _probe_pid_liveness(pid)
    still_avi_alive = pid_liveness == "alive" and _is_avi_daemon_pid(pid) is True
    if lock_confirmed_free and pid > 0 and still_avi_alive:
        # Daemon releases daemon.lock inside close() just before Python finishes
        # interpreter teardown; allow a short bounded exit grace window.
        exit_dl = time.monotonic() + 2.0
        while time.monotonic() < exit_dl:
            time.sleep(0.02)
            pid_liveness = _probe_pid_liveness(pid)
            still_avi_alive = pid_liveness == "alive" and _is_avi_daemon_pid(pid) is True
            if not still_avi_alive:
                break
    if not lock_confirmed_free or still_avi_alive or (not shutdown_sent and pid_liveness == "perm"):
        if lock_owner_changed:
            holder_note = (
                f"pid={lock_holder_for_err}"
                if (lock_holder_for_err is not None and lock_holder_for_err > 0)
                else "unknown pid"
            )
            if pid > 0:
                print(
                    f"error: daemon.lock in {rt_dir} changed hands ({holder_note}, initial pid={pid}); "
                    "refusing to send SIGTERM to the new daemon instance",
                    file=sys.stderr,
                )
            else:
                print(
                    f"error: daemon.lock in {rt_dir} is held by a concurrently started instance ({holder_note}) "
                    "with no initial target pid; refusing to send SIGTERM",
                    file=sys.stderr,
                )
        else:
            pid_note = f" (pid={pid})" if pid > 0 else ""
            print(
                f"error: could not confirm daemon stop in {rt_dir}{pid_note}; "
                "daemon.lock is still held or daemon process is still running",
                file=sys.stderr,
            )
        return 1
    if not quiet:
        via_label = _os_compat.termination_signal_label()
        if (shutdown_sent or sigterm_sent) and pid > 0:
            via = f", via {via_label}" if sigterm_sent else ""
            print(_kv_line("Daemon", f"stopped (pid={pid}{via})"))
        elif shutdown_sent or sigterm_sent:
            print(_kv_line("Daemon", "stopped"))
        else:
            print(_kv_line("Daemon", "stopped (not running)"))
    return 0
