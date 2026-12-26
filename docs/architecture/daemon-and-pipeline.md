# Daemon & Pipeline Architecture

Execution model for `daemon.py`, `daemon_pipeline.py`, `deferred_paste.py`, `audio_proc.py`, `ffmpeg_recorder.py`, `cancel.py`, `control_ipc.py`, `hud.py`, and `diagnose.py`.

## 1. Daemon Lifecycle, State Machine & Control IPC

### Single-Instance Lock & Runtime Files (`control_ipc.py`)
- `acquire_daemon_lock()` opens `<runtime_dir>/daemon.lock` (`0600`, `O_NOFOLLOW | O_CLOEXEC`), acquires a non-blocking exclusive lock via `_vendor.py_zerokit.file_lock`, and writes PID (`daemon.pid` also written `0600`).
- `release_daemon_lock()` truncates, unlocks, and closes the fd **without unlinking** `daemon.lock` to prevent inode-replacement races across overlapping restarts.
- `ControlServer` binds POSIX `AF_UNIX` `control.sock` (after `_validate_unix_socket_path_length()`: `103` bytes on macOS, `107` on Linux) or Windows loopback TCP `127.0.0.1:0` (`SO_EXCLUSIVEADDRUSE`, never `SO_REUSEADDR`) with a per-launch 64-hex token atomically written to `<runtime_dir>/control.json` (`{"port","token","pid"}`, protected private NTFS DACL). Transient per-connection `accept()` errors (`ConnectionResetError`, `ConnectionAbortedError`, `InterruptedError`) are ignored without terminating the daemon loop.
- `_read_control_endpoint()` (Windows client read-only path) verifies `runtime_dir` via `verify_private_dir(..., tighten=False)`, checks `control.json` non-reparse/regular-file/owner-SID/size/JSON fields, and probes PID liveness before connecting.

### State Machine (`VoiceInputDaemon`)
```text
_capture_phase:   idle ---> starting ---> live ---> stopping ---> idle
                             | (1.0s macOS mic / 1.2s default or loopback -> "Starting microphone...")
                             +-> zero-I/O fast-cancel -> idle

self.state (derived deterministically in _recompute_state_locked):
  recording   if _recording_active
  <bg_stage>  else head non-cancelled task stage ("recognizing" | "refining")
  recognizing else if _stopping_capture
  idle        otherwise
```

### Control IPC (`control.sock` / Windows `control.json`: newline JSON, 256 KB req / 1 MB resp)
| Command | Concurrency & Contract |
| --- | --- |
| `status` | Lock-snapshot read; optional `history=N` merges `recent_results` (maxlen 20) + `diag.jsonl`. |
| `toggle` / `rec_start` / `rec_stop` | FIFO on `avi-capture-lane`; `_entry.py` fast path skips heavy imports on POSIX (`FAST_IPC_TIMEOUTS`: `toggle=20s`; Windows falls back to standard CLI). |
| `cancel` | Optional `seq_id`, `only_inflight`; zero-I/O startup fast-cancel or capture-lane FIFO (`cancel=8s`). |
| `selftest_wav` | Non-blocking `_selftest_lock` (`selftest_wav busy` on overlap); runs isolated pipeline. |
| `probe_route` | Bounded by `_probe_sem = BoundedSemaphore(4)` over read-only isolated tracker view. |
| `shutdown` | Optional `expected_pid` check (`pid_mismatch` guard) -> `_initiate_shutdown()`. |

- **Windows Loopback Auth & Disconnect Detection**:
  - Every Windows TCP control request carries `auth_token` (ASCII, constant-time `hmac.compare_digest` checked within `CONTROL_AUTH_TIMEOUT_SEC = 0.3s` and stripped before dispatch). Unauthorized, malformed, or slow-drip connections close silently with zero reply and fixed `ControlAuthError` text (never leaking tokens).
  - Peer disconnect detection for long-running requests (`selftest_wav`) uses `kqueue`/`poll` on POSIX and `select` + `recv(1, MSG_PEEK) == b""` on private Windows loopback TCP (strict one-request/one-response client contract without client `SHUT_WR` before reply).
- **Liveness vs Hang (`probe_daemon_status`)**:
  - `stopped`: `daemon.lock` free and control endpoint (`control.sock` / `control.json`) absent, stale-PID, or connection refused.
  - `unresponsive`: `daemon.lock` held, socket timeout, backlog `EAGAIN`, or malformed reply while endpoint exists.
- **Code & Config Drift**:
  - `compute_package_build_id()` hashes package `*.py`, `win_shim.ps1`, `win_shim/*.cs`, and `mac_shim/*.swift` (12-char SHA-256).
  - `describe_daemon_drift()` compares running `version`/`build_id`/`config_sig`/`config_path` against disk.
  - Auth/quota failures or missing-key preflights surface `Config updated — run restart` on HUD when `_has_config_drifted()` is true.
- **ChatGPT OAuth Lightweight Hot-Reload & 14-Day Idle Keepalive (`daemon.py`)**:
  - `_maybe_hot_reload_oauth_refiner()` checks `<app_home>/auth/chatgpt.json` via a single-`stat` signature (`openai_oauth.stat_signature`) on utterance start, `status` IPC, and keepalive ticks (serialized under `_oauth_reload_lock` outside `_lock`). Same-account token rotation (`connected` with identical `(profile, account_sub)`) updates the cached snapshot in place without tearing down `self.refiner` or its HTTP Keep-Alive pool; login, logout, profile-switch, or fail-closed error transitions swap `self.refiner` and retire the previous instance into `_retiring_refiners` tracked by per-instance `_refiner_instance_users` refcounts so in-flight utterances finish cleanly before deferred `close()`.
  - `_maybe_oauth_keepalive()` ticks from the idle `control.sock` timeout loop every 6 hours (`_OAUTH_KEEPALIVE_CHECK_INTERVAL_SEC`) when the daemon is idle and not recording, spawning a background thread to trigger the 14-day idle OAuth refresh (`DEFAULT_KEEPALIVE_MAX_AGE_SEC = 14 * 86400`) without blocking hot paths (joined within bounded `close()` shutdown).

## 2. Audio Capture, Initial Silence Monitor & Audio Gates

### Recorder & Watchdog (`ffmpeg_recorder.py`)
- `FfmpegWavRecorder` streams 16 kHz mono `s16le` PCM over `stdout` (`-fflags nobuffer -flags low_delay -flush_packets 1`) in an isolated process group (`start_new_session=True`).
- **Dual-phase startup & passive deadzone scan**:
  - Phase 1 waits up to `startup_timeout_sec` for first PCM bytes (`len >= 2`), sets `first_chunk_ts` (strictly preserved for macOS `respawn_rec` gap-padding math), and maps stderr to `NoMicrophoneError` vs `MicrophoneUnavailableError` (`mic_permission` / `mic_unavailable`).
  - Across all `FfmpegWavRecorder` paths (including Linux/WSL `pulse` with zero extra delay), `_read_stdout` passively scans 16-bit sample-aligned 10 ms subframes (`160` samples = `320` bytes) until **2 consecutive nonzero subframes** confirm real audio, recording `first_nonzero_ts`, even-aligned `leading_zero_trim_bytes` (anchored to the start of the first nonzero subframe), and `deadzone_ms` via read-only `startup_stats()`.
  - When `startup_nonzero_timeout_sec > 0` (enabled only for macOS non-loopback initial capture at `MACOS_STARTUP_NONZERO_TIMEOUT_SEC = 1.2`, with `trim_leading_zeros=True`; disabled for `loopback=True`, `respawn_rec`, and Linux/WSL `pulse`), Phase 2 waits up to `min(start_ts + startup_timeout_sec, first_chunk_ts + startup_nonzero_timeout_sec)` for nonzero confirmation. Active all-zero streams (`now - _last_chunk_ts < 0.5s`) or burst streams that already triggered `InitialSilenceMonitor` `"all_zero"` degrade gracefully to ready (`nonzero_timeout=True`); stalled zero streams (`now - _last_chunk_ts >= 0.5s` without EOF) never degrade and fail with `SIGKILL` upon hitting `stall_timeout_sec` or `startup_timeout_sec`; EOF or `abort()`/`CancelToken` wake and clean up immediately.
  - On stop (`_stop_impl`), single-threaded slicing `raw[trim_off:even_n]` trims confirmed leading zeros only when `trim_leading_zeros=True` and `0 < trim_off < even_n` (all-zero recordings are never trimmed so `mic_no_stream` and `all_zero` contracts remain intact).
- `_watch_stall` sends `SIGKILL` to the process group if PCM stalls for `stall_timeout_sec`, invoking `on_unexpected_exit` -> `_exec_recorder_lost_on_lane()`.
- `stop(drain_sec=...)` drains tail audio before `SIGTERM` (`0.18s`) -> `SIGKILL`; `abort()` wakes waits and `SIGKILL`s immediately.
- **Lock-safety invariant**: `reader.join(timeout=1.0)` is strictly bounded so `stop_recording()` on `avi-capture-lane` never deadlocks with an exit callback enqueuing back onto `avi-capture-lane`.

### Initial Silence Alert (`InitialSilenceMonitor`) & Max Duration Cap
- Single-threaded lock-free 10 ms subframe (`160` samples) detector fed on the capture reader thread (mirrored in `WasapiRecorder.cs`):
  - Ignores initial `0.25s` (hotkey click bounce). When Phase 2 nonzero wait confirms real audio before timeout degradation, `_read_stdout` calls `InitialSilenceMonitor.reset()` in place and replays post-deadzone bytes from `leading_zero_trim_bytes` so the `0.25s` ignore window covers Bluetooth HFP connect transients; timeout-degraded paths never reset so `all_zero` still fires on schedule (~2.25s).
  - Permanently latches once cumulative voiced subframes (`max_abs >= silence_peak_threshold(floor_dbfs)`) reach `0.12s` (permanent latch is intentionally kept to avoid false dead-mic alerts during voice-isolation/noise-gate thinking pauses).
  - Emits at most one persistent centered static `initial_silence` alert (`autoHideMs = 0` / Linux `expire_ms = 0` with `urgency=2`, strictly zero `beep` so speaker playback never feeds back into the mic; `all_zero` at `2.0s` continuous zero frames or `low_level` at `5.0s` unlatched) that stays visible until dismissed via `hide_toast` on `active` speech, stop, cancel, disconnect, max-duration timeout, recovery (`_on_recorder_recovered` always clears same-gen silence toast before deciding whether to show `audio_recovered`), or shutdown.
- **Max Duration Auto-Stop & Last-15s Countdown Alert**: `_arm_max_duration_timer()` is armed immediately upon committing `live` and emitting the recording HUD (ahead of serial foreground probes, OAuth hot-reload, and `prepare_session`, reducing startup clock drift across all platforms; macOS `_concurrent_origin_resolve=True` starts its foreground probe earlier) and triggers async `toggle(expected_seq_id=seq_id, stop_reason="max_duration")` at `audio.max_duration_sec` (default `600.0s`). On Windows / WSL2 WASAPI, `rec_start` also forwards `max_duration_sec` to `WasapiRecorder.cs`, which fires a single `rec_max_duration` event on the Windows host monotonic clock (`Stopwatch`) routed via `_INTERNAL_SHIM_EVENTS` -> `set_max_duration_callback` -> `_on_max_duration_timeout_async(seq_id)` (with `rec_gen` + `seq_id` gating and cancellation of the Python fallback timer, preventing WSL2/Windows cross-clock drift). Centered countdown alerting is decoupled from the bottom recording pill's dynamic `warn_remain_sec` (`recording_countdown_warn_sec`): it uses a fixed `CENTER_COUNTDOWN_WARN_SEC = 15s` window (`center_countdown_warn_sec`: disabled when `max_duration_sec <= 15`, active for the final `15s` when `max_duration_sec > 15`). Native HUD centered countdown intentionally reuses the existing integer-second `max_duration_sec` wire protocol (`platform_common.py` forwards `ceil(max_duration_sec)`): standard integer-second configs align exactly with Linux, while fractional caps (e.g., `15.1s`) keep a `<1s` whole-second rounding difference rather than adding a millisecond field. During that final `15s`, macOS `HudPanel.swift` and Windows `HudPill.cs` drive a centered `max_duration_warn` countdown toast (`15s` -> `1s`) directly from their 60ms host-clock animation tick with zero per-second IPC (keeping the bottom recording pill untouched and yielding to `initial_silence`); non-native platforms such as Linux (`_hud_has_native_countdown_warn = False`) arm a single one-shot `_max_dur_warn_timer` emitting one Critical `max_duration_warn` notification with a finite remaining `expire_ms` (e.g., `15000ms`, plus post-backoff stale-toast cleanup in `platform_linux.py` if replacement fails) without 1Hz spam. Cancelling recording (`_teardown_cancelled_recording_on_lane`) and `recorder_lost` (`_exec_recorder_lost_on_lane`) exit the `recording` main HUD slot before potentially blocking `cancel_recording()` / `stop_recording()` cleanup so native countdown toasts dismiss immediately. Explicit internal `stop_reason="max_duration"` (decoupled from `shim_disconnected` PTT stops that also pass `expected_seq_id`) dismisses any prior silence alert, emits a `5000ms` centered `max_duration` toast immediately upon entering `stopping` (before `_sync_hud()` and `stop_recording()` drain so an active `max_duration_warn` transitions seamlessly in-place with zero flicker), and keeps `beep("stop")` (replaceable if `stop_recording()` raises a capture failure).
- **Single-Toast Center-Alert Protection (`_hud_lock`)**: The 17 `CENTER_HUD_STATES` (`no_mic`, `mic_permission`, `mic_unavailable`, `mic_no_stream`, `queue_full` [with `beep("error")`], `missing_asr_key`, `config_drift` [preflight-only; Stage 1 auth drift surfaces via centered `error`/`error_retry`], `wayland_scope_unsupported`, `capture_failed`, `mic_disconnected`, `initial_silence`, `max_duration_warn`, `max_duration`, `error_retry`, `error`, `asr_empty_retry`, `paste_failed_retry`) are routed to `"center"` (macOS/Windows) or D-Bus Critical `urgency=2` (Linux) without altering `HudCall` or `platform.hud()` signatures (`ui.position` remains `"bottom" | "top"`). Inside `_emit_hud_calls_unlocked`, Linux platforms with a standalone failure slot (`_hud_has_standalone_failure_slot=True`) route `RETRYABLE_FAILURE_HUD_STATES` directly to the detached `alert` slot ahead of single-toast protection (forcing `clear_toast=False` whenever center protection is active so neither `initial_silence` nor timed center alerts swallow or get clobbered by background retryable alerts); on single-toast platforms, `_initial_silence_toast_seq`, `_max_dur_warn_toast_seq`, and monotonic `_active_center_toast_until` protect active centered alerts in the single toast slot: non-center toasts (including deferred-paste `_on_deferred_pasted_after` and background results) are suppressed during protection (downgrading `clear_main=True` to `hide(clear_toast=False)` so main pills close cleanly), main-slot updates (`processing` start-wait, `recording` `bg_count` refreshes, `recognizing`/`refining`/`done`/`copied`, `idle`/`hide`) force `clear_toast=False` (only fresh entry into `recording`, explicit `hide_toast`/`hide_all`, recording cancel, or shutdown clear protection), and stale background centered alerts cannot preempt an active `initial_silence` alert.
- **Auto-Stop / Lost Absorption**: Manual taps within `1.5s` of auto-stop or `recorder_lost` are absorbed (`already_stopped`) so the user does not accidentally start a fresh recording.

### Pure-Stdlib Audio Gate, VAD Trim & Normalization (`audio_proc.py: process_wav`)
| Stage | Defaults & Key Behavior |
| --- | --- |
| Fast-path decode | `_try_extract_fast_16k_mono_pcm` skips `ffmpeg` for canonical 16k/mono/s16le WAV; non-canonical inputs decode via `ffmpeg`. |
| Short / silence gate | `min_duration_sec=0.3` -> `too_short`; `min_voiced_sec=0.1` above `floor_dbfs=-50.0` -> `silence` (macOS AVFoundation all-zero `>0.5s` -> `mic_no_stream`). |
| Sparse click filter | Clips `>=8s` with `<5%` voiced require a `floor_dbfs+10 dB` peak and `>=0.45s` voiced in best 1.5s window (or `concentration >= 0.65`). |
| Steady-noise filter | `_is_steady_noise_pcm` (live capture only): rejects broadband hiss (`>=3s`, crest `<=9 dB`, dynamic range `<=6.5 dB`, no 300ms burst, ZCR `>=0.32`). |
| VAD silence trim | `_plan_silence_trim` on clips `>=4s`: `balanced` (`min_pause=1.20s`, keep `0.35s`/`0.25s`, edges `0.30s`/`0.45s`) or `conservative` (`1.60s`); bypassed if saving `<1.0s`; 10 ms linear crossfade. |
| RMS normalization | Scales voiced RMS to `target_dbfs=-20.0`, capped at `max_gain_db=40.0`, hard-limited at `0.99 * 32767` (`PEAK_LIMIT_INT16`). |

## 3. Pipeline Orchestration, Chunked ASR & Fallbacks

### Two-Lane Concurrency
- **Capture Lane (`avi-capture-lane`)**: single FIFO thread draining `_capture_q` (`trigger`, `cancel`, `recorder_lost`, `shim_disconnected`, `control_ipc`; IPC cap `32`).
- **Pipeline Pool**: up to `PIPELINE_MAX_CONCURRENCY = 2` workers (`avi-pipeline-worker-{0,1}`) claiming `_QueuedUtterance` from `_pipeline_tasks` (`MAX_PENDING_UTTERANCES = 8`; overflow shows `queue_full`).

### Linear Utterance Execution (`run_utterance`)
1. **Audio Gate**: lock-free CPU execution via `_execute_audio_gate()`.
2. **Stage 1 (serialized via `_stage1_active` on `_commit_cv`)**:
   - Resolves `_OriginWindowProbe` (`4.0s` cap) and runs `_resolve_stage1_context()` (session snapshot + hotwords).
   - Pre-warms stateful refiner via `prepare_session` and executes `_transcribe_wav_chunks()`.
3. **Chunked ASR (`_transcribe_wav_chunks`)**:
   - `inspect_wav_chunks()` splits audio exceeding the effective provider ceiling (`300.0s` for `OpenRouterASRProvider`, `115.0s` for `DeepSeekAsrProvider`, `180.0s` for `CodexCliAudioProvider` [serial `max_chunk_concurrency = 1`], `180.0s` default for other two-stage STT providers, `610.0s` for other single-hop providers; explicit `max_chunk_sec` overrides are clamped to provider hard ceilings) at pauses (`300ms` -> `100ms` -> 160ms energy valley).
   - Runs up to `MAX_ASR_CHUNK_CONCURRENCY = 2` threads (clamped to `1` serial worker when `eff_asr.max_chunk_concurrency == 1`, e.g. `CodexCliAudioProvider`) under a child `CancelToken`; first chunk error cancels siblings with `0.25s` grace, preserving actual `asr_chunks`, `asr_chunk_secs`, and cumulative `asr_retries` on failure and cancel paths for `diag.jsonl`. After merging multi-chunk text, if the combined text hits `redact_secrets`, invokes `eff_asr.drop_audio_thread(...)` so cross-chunk secret boundaries never persist in reusable `:audio` threads.
   - Each chunk establishes its own per-chunk `timeout_sec` request-and-retry budget (excluding local pre-compression such as OpenRouter MP3 transcoding and multi-chunk queue wait). Any HTTP 429 (`rate_limit`) activates `_ProviderRatePacer` cooldown serialization with adaptive interval widening honoring `Retry-After` (registered before releasing the pacer serial lock); when `asr.max_retries > 0`, controlled 429 retries expand to `max(cfg_max_retries, 5)` strictly inside the per-chunk `timeout_sec` and `cancel_token` budgets (`max_retries == 0` strictly stays 0 retries).
   - Empty chunks passing voiced gating increment `asr_missed_chunks` (`partial_asr` HUD + `failed/` stash).
4. **Stage 2 Refiner (concurrent across 2 workers outside Stage 1 serialization)**:
   - Skipped when `refiner.provider == "off"` or `asr_res.is_single_hop_refined` without `force_on_single_hop`.
   - Refiner errors fall back to Stage 1 raw text with `refiner_fallback` HUD (`4000ms` pasted / `4500ms` copied).
5. **Ordered Commit Gate (`_commit_cv`)**:
   - `_can_commit_locked()` blocks until all earlier non-cancelled tasks have `commit_done = True`, preserving spoken dictation order.
6. **Delivery (`_deliver_lock`) & Publish**:
   - Enforces `before_commit=task.cancel_token.try_commit` and consecutive clipboard paste settle windows (`WinShimPlatformBase` [`WslPlatform` / `WindowsPlatform`]: `1.2s`, `MacOSPlatform`: `1.2s`, `LinuxPlatform` X11: `1.2s` / Wayland: `0.0s`, fallback `DEFAULT_PASTE_SETTLE_SEC = 0.15s`; zero delay for direct Ghostty / `tmux` delivery).
   - On `focus_changed` fallback with `delivery.deferred_paste_timeout_sec > 0` for eligible targets (macOS single-instance Ghostty/`tmux` or Windows/WSL2 terminals/dedicated SSH clients with non-generic title anchors), enqueues into `PendingDeliveryMailbox` (`deferred_paste.py`: independent leaf lock `_dp_lock + Condition`, lazy `avi-deferred-paste` thread, per-target `OrderedDict[TargetKey, _TargetSlot]` FIFO queues capped at 4 targets / 4 items per target / 8 total, dual-clock per-item TTL, `invalid_through_seq` global invalidation on `power_resume` / `session_inactive` / active `shim_disconnected` / `close()` / idle `cancel(None)`—with `JsonlShimMixin._shim_reader` emitting `shim_disconnected` on unexpected EOF regardless of PTT state and daemon scoping stale old-instance disconnects so newer shims are never wiped). If a target slot already has queued items when a newer utterance for the same target completes, the newer utterance forces `clipboard_only=True` and appends to the slot tail (`force_same_slot=True`) to preserve strict FIFO order without overtaking earlier queued items. Probing and delivery pause while recording/stopping (`is_paused_fn`), transient probe RPC timeouts (`transient_busy`) keep waiting slots intact under their original TTL, and delivery yields outside `_deliver_lock` during `1.2s` restore/busy windows (including Windows `send_input_partial` aborts).
   - Appends `diag.jsonl`, emits HUD diff, and spawns optional `[archive]`.
- **WSL2 Audio Fallback**: Empty `pulse`/`winmm` or all-zero `pulse` capture invokes `platform.switch_to_fallback_audio()` (`switched_fallback=True`).

## 4. Cancellation Model (`cancel.py` & `daemon.py`)

- **`CancelToken` Three-State Barrier**: `ACTIVE (0) -> CANCELLED (1) | COMMITTED (2)`.
  - `OperationCancelled` inherits from `BaseException` so broad `except Exception:` blocks never swallow cancellation.
  - `try_commit()` atomically locks in delivery before irreversible side effects (tmux/Ghostty paste or clipboard write); late cancels return `committed_ids` (`already_committed`).
  - `mark_cancelled()` + `fire_cancel_callbacks()` separate lock-protected transitions from outside-lock hooks; `cancel_many()` transitions all target tokens before firing any hook.
- **Platform Shutdown & Read-Only Probe Cancellation (`_shutdown_cancel_token`, `_accepts_cancel_token`)**:
  - `daemon.close()` sets `_stop_evt` **before** calling `platform.begin_shutdown()`, ensuring uncommitted deliveries fail closed at `is_cancelled`/`before_commit` instead of degrading into clipboard writes. `MacOSPlatform.begin_shutdown()` / `close()` cancels `_shutdown_cancel_token` to abort only in-flight read-only `osascript` probes while keeping side-effecting writes protected.
  - Utterances that have already crossed `try_commit()` are tracked by `committed_box` and wrap post-commit fallback foreground rechecks in `_allow_committed_shutdown_probe()` (thread-local exemption from `_shutdown_cancel_token`) so post-commit recovery (such as `$TMUX load-buffer` failure or Ghostty `not_frontmost`) still completes cleanly during shutdown.
  - Cross-module cancellation forwarding uses the explicit opt-in function attribute `_accepts_cancel_token = True` (`get_foreground_window`, `resolve_foreground_window`, `deliver_text`, `_query_paste_foreground_window`, `_query_ghostty_fallback_delivery_window`), safely skipping platforms or test doubles without that parameter. Pre-commit foreground probes in `deliver_text()` forward per-utterance `task.cancel_token` (and `deferred_paste_direct()` forwards the mailbox root `cancel_token`) so abort callbacks terminate blocking read-only `osascript` process groups without acquiring `_deliver_lock`, letting the lock-holding delivery thread exit early and release `_deliver_lock`.
- **Zero-I/O Startup Fast Cancel (`_enqueue_or_fast_cancel_startup`)**:
  - While `_capture_phase == "starting"`, `cancel` or matching `ptt_cancel` atomically arbitrates `startup_tok.mark_cancelled()` vs `startup_tok.try_commit()` under `_capture_cv`, aborting slow mic startup without queueing behind the capture lane.
- **Discard vs Stash Rules**:
  - **In-recording cancel**: calls `platform.cancel_recording()` and discards audio (never writes `failed/`).
  - **In-pipeline cancel**: user cancel (`reason == "cancelled"`) stashes gate-passing WAV once via `_stash_task_wav_once()` (`task.stash_lock`); daemon `shutdown` skips stashing unless already user-cancelled.

## 5. Persistence: Failed Staging, Retry, Archive & Diagnostics

| Store | Path & Permissions | Retention & Atomicity | Contents & Privacy |
| --- | --- | --- | --- |
| Failed audio | `<runtime_dir>/failed/*.wav` (`0700`/`0600`) | Max `10` files, `24h` TTL (pruned hourly + on save); `fsync` temp + `os.link`/`os.replace`. | Gate-passing normalized WAV from live dictation on recoverable post-capture error (`empty_asr`, `asr_missed_chunks > 0`, ASR/refiner/delivery error) or eligible in-pipeline user cancel (still stashes on non-delivery failures/cancels even when `dry_run=True`; `file`/`selftest_wav` never stash and `retry` reuses its existing `failed/` file without creating a new copy). |
| Audio archive | `<app_dir>/audio/<id>.mp3` (`0700`/`0600`) | Opt-in (`archive.save_audio=false`); ring-pruned to `audio_max_count=1000` (`0` disables); prefers 16k mono 64 kbps `.mp3`, falls back to `.m4a` (AAC) or raw `.wav` when `ffmpeg`/codec is unavailable. | Raw voiced audio archived on async `avi-archive` thread for eligible successful runs (including `dry_run=True` that skips delivery and `delivery_status == "inline_command"` pure hotword commands with empty `final`; excludes `retry` to avoid duplicating gate-trimmed `failed/` clips, `selftest_wav`, `probe_route`, non-inline empty final text, and `asr_missed_chunks > 0`). |
| Transcript archive | `<app_dir>/transcripts/YYYY-MM.jsonl` (`0600`) | Opt-in (`archive.save_transcripts=false`, independent of `save_audio`); `_TRANSCRIPT_WRITE_LOCK` + `.transcripts.lock`, torn-tail repair + `ftruncate` rollback. | Same run eligibility as Audio archive, plus eligible `audio_source="retry"` runs (`audio_file=null`; still excludes `selftest_wav` and `probe_route`). Strict ordered 16-field JSONL (`id`, `ts`, `mode`, `agent`, `agent_session_id`, `duration_sec`, `asr_provider`, `asr_model`, `refiner_provider`, `refiner_model`, `refiner_fallback`, `draft`, `final`, `audio_file`, `version`, `build_id`; order locked by `tests/test_v018_batch3a_archive_config.py`; for `inline_command`, `draft` is the raw command dictation and `final` is `""`); zero session context, hotwords, or secrets, and never written to `diag.jsonl`. |
| General dictation history | `<app_dir>/general/history.json` (`0700`/`0600`) | Enabled by default via `[refiner.general_history]` (`enabled=true`, `persist="always" \| "on_exit" \| "off"`, default `"always"`; set `enabled=false` to disable or `persist="off"` for pure in-memory); non-blocking dir-fd `flock` (no `.lock` file; degrades unlocked if FS unsupported, cleans orphan `.pyzk.*.tmp` only when locked), `py_zerokit.atomic_io` atomic write, `8 MiB` hard cap, no TTL; loaded/cleaned strictly after `daemon.lock` and flushed in `close()` (including urgent `SIGTERM` and `SIGHUP`) before archive waits and lock release. | Confirmed pasted `general`-mode Stage 2 history chunks plus `codex-cli` native audio single-hop passthrough (`supports_general_history=True`, admitted even under `NoopRefiner`; other single-hop providers stay excluded from Stage 1 history reads and from `NoopRefiner` writeback; never `agent` sessions or `diag.jsonl`). Schema v1 UTF-8 JSON keyed by redacted SHA-256 `receiver_fingerprint` and `scope` (fail-open delete & cold start on corruption/version/scope/receiver mismatch or runtime OAuth account switch). Entries hitting `redact_secrets` are skipped entirely across all modes (including `off`) before entering memory or disk. |
| Diagnostic log | `<runtime_dir>/diag.jsonl` (`0600`) | `.diag.lock`; atomically tail-trimmed to `~8 MB` (`80%`) past `10 MB`; `read_diag_history()` scans backward in doubling chunks from EOF. | Allowlisted numeric/enum/version/`build_id`/redacted diagnostic fields only (including sparse capture-startup metrics `rec_start_ms`, `startup_first_byte_ms`, `startup_deadzone_ms`, `startup_nonzero_timeout`, sparse redacted ASR retry-reason tags `asr_retry_reasons` capped at 8 items, sparse whitelisted `inline_hotword_reasons` capped at 8 `^[a-z0-9_]{1,40}$` codes, and sparse `refiner_lock_wait_ms` separating worker/session lock queueing from `refine_ms`; may share utterance `id` with archives, but zero speech/context/hotword text). |
| Daemon log | `<runtime_dir>/daemon.log` (+ `.1`, `0600`) | Rotated at `2 MiB` with `dup2` fd rebinding and stale-fd self-heal. | Secret-redacted operational notices only (includes `daemon ready pid=... version=... build_id=...` on `control.sock` bind). |

- **App-dir override & `.gitignore`**: `<app_dir>` defaults to `~/.agent-voice-input` and honors `AGENT_VOICE_INPUT_HOME`. `init` (`cli_setup.py`) creates a default `.gitignore` (`/*` whitelist covering `audio/`, `transcripts/`, and `general/`) only when initializing inside `<app_dir>` and `.gitignore` does not already exist; external `AGENT_VOICE_INPUT_CONFIG` / `--config` paths write only the TOML file (no `.gitignore`), and pre-existing user `.gitignore` files are never modified or appended to (even under `--force`).

- **Retry Flow (`agent-voice-input retry`, `cli_run.py: _cmd_retry`)**:
  - Replays with `audio_source="retry"`, defaults to persistent clipboard copy without auto-pasting or clipboard restore (`--paste` opts into foreground auto-paste, `--no-paste` stays accepted for compatibility, `--dry-run` and `--print` keep existing semantics), caps duration/voiced gates to built-in defaults, disables silence re-trimming and steady-noise rejection, appends to `transcripts/` when `archive.save_transcripts=true` (skipping `save_audio`), and reuses the existing `failed/` path without duplicating on repeat failure.
- **Live Anomaly Flags (`diagnose.py`)**:
  - `diagnose_record_flags()` emits `SKIP`, `PARTIAL_ASR`, `RECITATION_RESCUED`, `FALLBACK`, `NO_SESSION_CTX`, `ASR_SLOW`, `COLD_INIT`, `REFINE_SLOW`, `DELIVER_STALL`, `CACHE_MISS`, and `REASONING_BLOAT`.

## 6. Concurrency Invariants, HUD & Verification

- **Strict Global Lock Hierarchy (never invert; never do blocking I/O under `_hud_lock` or `_lock`)**:
  ```text
  (_oauth_reload_lock | _deliver_lock) -> _hud_lock -> (_lock / _commit_cv / _capture_cv) -> leaf locks
  ```
  - Outermost concurrency admission controls (may acquire `_lock` and other locks inside their critical sections): `_selftest_lock` (outermost serializer for `selftest_wav`), `_probe_sem` (`BoundedSemaphore(4)` bounding concurrent `probe_route`).
  - Standalone non-nested lock: `_oauth_keepalive_lock` (acquired sequentially, never nested with `_lock`).
  - Leaf locks: `CancelToken._lock`, `task.stash_lock`, `PendingDeliveryMailbox._dp_lock`, `_log_rotate_lock`, `_failed_prune_lock`.
  - Per-probe local lock order: `(_deliver_lock | origin probe thread) -> pg_lock -> CancelToken._lock` (`pg_lock` is scoped to a single `_run_cancellable_osascript` call to serialize `killpg`/`kill` and `poll`/`waitpid`). `CancelToken` abort callbacks always execute strictly outside `_lock`/`_commit_cv` and `CancelToken._lock` (including shutdown aborts on normal stop and `recorder_lost`), so `_commit_cv` never wraps `pg_lock` or `os.killpg`.
- **Pure HUD Diffing & Center-Alert Routing (`hud.py`)**:
  - `derive_main_hud()` computes desired main-layer state from locked daemon fields.
  - `plan_main_hud_transition()` emits minimal `HudCall` diffs so upper-slot toasts never overwrite active main pills.
  - `CENTER_HUD_STATES` / `is_center_hud_state()` defines the single source of truth for the 17 high-salience centered alert states, guarded by `_initial_silence_toast_seq`, `_max_dur_warn_toast_seq`, and `_active_center_toast_until` under `_hud_lock`.
- **Bounded Shutdown (`close()`)**:
  - Enforces `DAEMON_CLOSE_BUDGET_SEC = 12.0s` (reserving `2.5s` for `platform.close()`).
  - Cancels `_root_cancel_token` + all task/control tokens via `CancelToken.cancel_many()`, evicts HTTP keep-alive pools, pins Stage 1 ASR via `_acquire_asr_user()` / `_release_asr_user()`, and defers `asr_provider.close()` / `refiner.close()` / `tracker.close()` via `_asr_users` (`_deferred_close_asr`) / `_refiner_users` / `_tracker_users` refcounts.
- **Verification Entrypoints**:
  - Targeted suites: `tests/test_cancel.py`, `tests/test_cancellable_start_recording.py`, `tests/test_capture_lane_b1.py`, `tests/test_phase3a_pipeline_cancel.py`, `tests/test_phase3b_linear_pipeline.py`, `tests/test_concurrency_races.py`, `tests/test_initial_silence_alert.py`, `tests/test_config_and_audio.py`, `tests/test_daemon_multiprocess_e2e.py`, `tests/test_v018_batch3a_archive_config.py`.
  - Full parallel gate: `python3 scripts/check_coverage.py --require-branch` (or `--no-coverage`).
