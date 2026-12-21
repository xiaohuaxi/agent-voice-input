# Platform Bridges & Delivery Architecture

Bridge protocols, OS-specific capture/hotkey/HUD implementations, clipboard invariants, and packaging sync rules for `platform_common.py`, `_shim_transport.py`, `_os_compat.py`, `platform_macos.py` + `mac_shim/*.swift`, `platform_win_shim.py` + `platform_wsl.py` + `platform_windows.py` + `win_shim.ps1` + `win_shim/*.cs`, `platform_linux.py`, and `linux_hotkeys*.py`.

## Platform Capability Matrix

| Host | Hotkey Mechanism | Audio Capture | Zero-Clipboard Delivery | Clipboard Paste + Restore | HUD |
| --- | --- | --- | --- | --- | --- |
| **macOS** | `mac_shim` `NSEvent` monitor | `ffmpeg` AVFoundation + CoreAudio monitor | Ghostty `surface_id`; `tmux paste-buffer` | `mac_shim` `PasteboardGuard` + `CGEvent` `Cmd+V` | `mac_shim` floating pill |
| **Windows (native)** | `win_shim` `WH_KEYBOARD_LL` (reverse TCP) | `win_shim` WASAPI 16 kHz PCM (`ffmpeg` optional) | — | `win_shim` `ClipboardGuard` + `SendInput` chord | `win_shim` DPI-aware pill |
| **WSL2** | `win_shim` `WH_KEYBOARD_LL` (`stdio`) | `win_shim` WASAPI (fallback WSLg PulseAudio) | — | `win_shim` `ClipboardGuard` + `SendInput` chord | `win_shim` DPI-aware pill |
| **Linux X11** | GNOME `gsettings` / KDE `kglobalaccel` -> CLI IPC | `ffmpeg` PulseAudio / PipeWire-Pulse | Verified `tmux paste-buffer` | `xclip` backup/restore + `xdotool key` | `gdbus` desktop notifications |
| **Linux Wayland** | GNOME `gsettings` / KDE `kglobalaccel` -> CLI IPC | `ffmpeg` PulseAudio / PipeWire-Pulse | Verified `tmux paste-buffer` | Fail-closed `wl-copy` (`manual_paste`) | `gdbus` desktop notifications |

## 1. Shared JSONL Bridge Contract (`platform_common.py`, `_shim_transport.py`)

`MacOSPlatform` and `WinShimPlatformBase` (subclassed by `WslPlatform` and `WindowsPlatform`) inherit `JsonlShimMixin` to supervise a persistent native helper speaking newline-delimited UTF-8 JSON over `stdin`/`stdout` (`stderr=DEVNULL`) or, when `WindowsPlatform` overrides `_spawn_shim_transport()`, over an authenticated loopback reverse-TCP socket paired with a `proc.stdin` parent-death fuse and a Win32 `KILL_ON_JOB_CLOSE` Job Object.

### Single-Owner Writer & Transport (`_ShimWriter`, `_shim_transport.py`)
- One dedicated `avi-shim-writer` thread owns **all** writes and the sole `close()` of `proc.stdin`; for `ReverseTcpShimTransport`, the final `sock.close()` runs uniquely when `_active_ops` refcounting reaches zero (avoiding concurrent `closesocket()`).
- Three priority/queue lanes inside `_ShimWriter`:
  1. Ordered `_fifo`: synchronous RPCs (`write_sync`), HUD updates, cleanup frames, and `{"cmd":"quit"}`.
  2. Bounded HUD queue (`_HUD_QUEUE_MAXLEN = 64`): evicts oldest mergeable stage frames (`recording`/`recognizing`/`processing`/`refining`) before terminal toasts or hide frames.
  3. Overwrite-only `_pending_level` slot (`submit_level`): non-blocking `hud_level` frames with zero backlog.
- `write_nonblocking_frame()` (`_shim_transport.py`, shared by POSIX pipe fds and non-blocking TCP sockets) returns a strict 3-state receipt:
  - `"sent"`: complete JSONL line written.
  - `"not_sent"`: zero bytes entered pipe/socket (timeout/cancelled/closed); healthy shim stays alive.
  - `"partial"`: truncated prefix entered stream -> calls `poison()` (or closes stdin), marks `_poisoned`, and invokes `_on_writer_poison` to kill/reap the shim so framing never desyncs.
- **Reverse-TCP Transport (`ReverseTcpShimTransport`, `spawn_reverse_tcp_shim_transport`)**:
  - Listens on `127.0.0.1:0` (`SO_EXCLUSIVEADDRUSE`), passes a one-time 64-hex token over `proc.stdin` (never `argv`/`env`), tolerates transient `accept()` resets, validates `{"auth":"<token>"}` in constant time, closes the listener immediately, and preserves any coalesced bytes for linear `O(n)` `readline()`.
  - `send_quit_and_half_close()` sends `{"cmd":"quit"}\n` and `SHUT_WR` while keeping `proc.stdin` open for `proc.wait()` so `_shim_reader` EOF during graceful close (`_graceful_closing_proc`) does not prematurely kill the child.
  - `poison()` / `close()` signal `SHUT_RDWR` and close the `proc.stdin` fuse, deferring `sock.close()` via active-op refcounting until no `select`/`recv`/`send`/`shutdown` is in flight (with `0.2s` reader `select` poll fallback) so Winsock never sees concurrent `closesocket()`.

### RPC Semantics, Handshake & Respawn (`JsonlShimMixin`)
- `_shim_rpc()` assigns monotonic `seq_id`, registers `(proc, req_q)` under `_shim_lock`, and supports `CancelToken` checkpoints + instant wakeup via `_RPC_CANCEL_SENTINEL`.
- **No Post-Write Retry**: A reply timeout (`queue.Empty`) after bytes were written **never** retries (prevents double-paste or duplicate `rec_start`).
  - `raise_not_sent=True` distinguishes confirmed zero-byte `_ShimWriteTimeout(write_status="not_sent")` / `BrokenPipeError` from ambiguous in-flight errors.
- Subprocess spawn runs outside `_shim_lock` (serialized by `_spawning_shim` + `_shim_build_lock`) so cold compiles never stall probes or `close()`. `_ensure_shim()` forwards `_shim_ready_timeout` and stop checks to `_spawn_shim_transport()`, and routes recoverable handshake `TimeoutError` / `ShimHandshakeError` through the same failure count, exponential backoff, and background respawn schedule.
- Readiness completes on `{"event":"ready", "caps":[...], "ui_culture":...}`.
- Startup failures apply exponential backoff (`0.5s` base, `8.0s` cap); post-ready crashes respawn asynchronously via `_shim_respawn_delays = (0.3, 1.0, 2.0, 4.0, 8.0)`.
- Mid-PTT shim EOF (`ptt_active_in_proc`) emits a synthetic `shim_disconnected` event tagged with `_shim_instance_id` so the daemon cancels stale recording state.

## 2. macOS Bridge (`platform_macos.py` & `mac_shim/*.swift`)

> Cross-check `platform_macos.py`, `ffmpeg_recorder.py`, and `platform_common.py` whenever modifying the macOS bridge or capture lifecycle.

### On-Demand `swiftc` Build & Cache
- `compile_mac_shim()` SHA-256 hashes `SHIM_SCHEMA_VERSION` + sorted `mac_shim/*.swift` into `<cache_dir>/mac_shim-<arch>-<16hex>` (`0700`, atomic `os.replace`, keeping the newly compiled binary, all live-process binaries via fail-safe `ps -axo command=`, and the newest 2 older inactive binaries for the same arch—3 total excluding other live-process binaries).
- Cache directory resolves `AGENT_VOICE_INPUT_CACHE_DIR` -> `XDG_CACHE_HOME` -> `~/Library/Caches/agent-voice-input`.
- Before invoking `/usr/bin/swiftc`, `check_macos_clt_ready()` runs `xcode-select -p` (`3s` timeout, `stdin=DEVNULL`) so bare macOS without CLT never triggers Apple's blocking GUI install modal.
- Compiles with `-O -parse-as-library` linking `AppKit`, `ApplicationServices`, `CoreAudio`, `AVFoundation`, `Security` (`180s` cap; `stop_evt` kills the compile process group).
- `_shim_graceful = True`: missing CLT or fatal early exit disables hotkey/HUD without breaking CLI `toggle`/`once`; cold-start readiness timeout (e.g. XProtect scan) gets up to 2 background retries.

### Audio Capture & TCC Responsible-Process Rule
- Recording uses `FfmpegWavRecorder` (`avfoundation`, 16 kHz mono PCM) paired with `AudioMonitor.swift` (CoreAudio default-input & device-change listener).
- **TCC Invariant**: macOS attributes microphone TCC permission to the responsible GUI process.
  - A daemon started via `sshd` silently receives all-zero PCM frames (`mic_no_stream` after `0.5s`).
  - Real-mic daemons must start/restart in an authorized local GUI terminal (e.g. Ghostty); SSH sessions may still run unit tests, `swiftc` builds, and `mac_shim --self-check`.

### `mac_shim/*.swift` Components & `PasteboardGuard`
| Swift File | Role |
| --- | --- |
| `BridgeMain.swift` | JSONL dispatch (`ping`, `audio_status`, `fg_window`, `key_state` + `immediate`, `deferred_probe`, `paste_cmd_v` + `paste_clip` returning `clipboard_seq`, `hud`, `hud_level`, `quit`), sleep/lock `session_inactive` forwarding, and standalone modes (`--self-check`, `--audio-status`, `--pasteboard-worker`, `key-test`). |
| `HotkeyEngine.swift` | Tap-toggle / PTT / hold-cancel FSM over `NSEvent` global monitor + `CGEventSource`. |
| `WindowProbe.swift` | `CGWindowList` window ID, AX metadata, and Claude Desktop WebArea title/URL probe. |
| `ClipboardGuard.swift` | Main-thread `PasteboardGuard` + isolated `--pasteboard-worker` subprocess. |
| `AudioMonitor.swift` | CoreAudio input enumeration, alive/permission checks, `audio_devices_changed` events. |
| `HudPanel.swift`, `HudLayout.swift`, `SelfCheck.swift` | Non-activating dual-slot floating pill UI, layout solver (including persistent static `initial_silence` amber toast with `autoHideMs = 0`, leaving `mic_no_stream` at `2600ms`), headless self-check suite. |

- **`PasteboardGuard` Invariants**:
  - All `NSPasteboard` writes and restore timers stay strictly on `DispatchQueue.main`.
  - `--pasteboard-worker` (lazy single-slot `posix_spawn` child with parent-exit `DispatchSourceProcess` watchdog) reads `<= 10 MiB` of whitelisted types (`.string`, `.rtf`, `.html`, `.png`, `.fileURL`), skipping concealed/transient/own-transient entries.
  - On read timeout (e.g. hung RDP/Office promised pasteboard), parent immediately `SIGKILL`s + `waitpid`s the worker and skips restore.
  - Main-thread paste: verify deadline/focus/keys -> drop snapshot if `changeCount` moved during read (no recapture loop) -> write transient text (`org.nspasteboard.TransientType`, `com.agentvoiceinput.transient`) -> record `writtenChangeCount` -> post `CGEvent` `Cmd+V` (`AVI_INJECT_TAG`) -> arm `1200ms` timer restoring **only if** `changeCount == writtenChangeCount`.

### Multi-Instance Ghostty Focus & Degradation Invariants
- **Bundle-ID Routing Asymmetry**: On macOS, `tell application id "com.mitchellh.ghostty"` routes Apple Events to a single Ghostty instance (typically the first-launched process `P1`). When a second independent Ghostty process (`P2`, e.g. via `open -na Ghostty`) is frontmost, unguarded AppleScript queries would return background `P1`'s `surface_id`/`tty`/`cwd`, causing cross-process context leakage or mis-delivery into `P1`'s `tmux` pane.
- **Symmetric `frontmost` Check & Scoped Instance Enumeration**: `_GHOSTTY_QUERY_SCRIPT`, `_GHOSTTY_INPUT_SCRIPT`, `_TERMINAL_QUERY_SCRIPT`, and `_ITERM2_QUERY_SCRIPT` all check `frontmost` (`NSApp.isActive` of the receiving instance, initializing `isFront` to unknown `""` so attribute read failures never spoof `"1"`). `mac_shim` enumerates `app_instances` (`NSRunningApplication.runningApplications(withBundleIdentifier:)` count via case-insensitive canonical bundle-ID lookup) **only** for the three AppleScript-routed terminals (`com.mitchellh.ghostty`, `com.apple.Terminal`, `com.googlecode.iterm2`) on start/toggle events, `fg_window` RPCs, and `deferred_probe` RPCs (zero extra enumeration for other apps or stop/cancel events), and probes full `AXTitle` (never `AXDocument`) for Ghostty only when `app_instances >= 2`, keeping single-instance Ghostty (`app_instances == 1`) off the regular AX metadata path (sampling only a 50ms-budget `rawAxTitle` fast read when Accessibility is granted, with zero extra recheck RPCs) while preserving strict single-instance title-conflict checks and probe-PID retention. When instance count is unknown (`app_instances == 0`, e.g. no shim), an explicit `not_frontmost` response from Ghostty, `Terminal.app`, or `iTerm2` discards all background terminal fields and fails closed (`origin_drifted=True`, plus `tty_ambiguous=True` for `Terminal.app` / `iTerm2`). For `Terminal.app` / `iTerm2` with a `/dev/*` TTY, `_append_tmux_pane_title` narrows inherited `$TMUX` pane-title reads to the unique matching `client_tty` via `tmux list-clients` and cross-checks the appended session token against the subsequent `tmux` target snapshot before allowing untagged-trigger to tagged-resolved handoff. For multi-instance `Terminal.app` / `iTerm2` (`app_instances >= 2`), AppleScript queries, `$TMUX` title/delivery fallback, and attached-client `tmux` delivery are skipped, `tty_ambiguous=True` is set, and delivery enforces symmetric positive `pid` + `hwnd` drift checks plus native `expect_hwnd`-guarded `Cmd+V` (falling back to clipboard if `expect_hwnd <= 0` or the shim is offline); deferred paste also rejects any known multi-instance terminal target (including tmux-backed targets).
- **Verified `ghostty_window_fallback` Contract**: Both hotkey async resolution (`_OriginWindowProbe`) and windowless IPC origin capture share `_resolve_ghostty_window()`. `ForegroundWindow.ghostty_window_fallback` is granted locally **only** when `app_instances >= 2`, `_GHOSTTY_QUERY_SCRIPT` explicitly reports `not_frontmost`, and a fresh shim probe confirms the exact same Ghostty process (positive GUI `pid` and positive globally unique `CGWindowNumber` `hwnd`). All multi-instance failures (timeouts, `-1743`, `ok_unknown`, missing `hwnd`, or drift) return `origin_drifted=True` so neither session binding nor `$TMUX` fallback can leak to `P1`.
- **Delivery & Routing Boundaries**: For single-instance Ghostty direct delivery (`deliver_text` -> `_deliver_to_ghostty_surface`), when `origin_window` carries an explicit session token, Python pre-checks `_query_ghostty_terminal_ex()` before commit and falls back to clipboard (`focus_changed`) on `not_frontmost`, `surface_id` mismatch, or conflicting explicit session token; actual injection executes `_GHOSTTY_INPUT_SCRIPT` via JXA (`osascript -l JavaScript`) passing only `surface_id` in `argv` and dictated text over UTF-8 `stdin` (never in `argv` or environment variables, and with zero `argv` retry/fallback). For verified `ghostty_window_fallback` origins, delivery rechecks only native GUI `pid`, `hwnd`, and same-source `AXTitle` from `mac_shim` (never re-querying background `P1` over AppleScript or rescanning PTYs), bypasses `_append_tmux_pane_title`, `$TMUX` `paste-buffer`, and attached-client `tmux` delivery, and requires native `paste_cmd_v` guarded by `expect_hwnd` (if the shim disconnects before RPC send, delivery safely falls back to clipboard-only with `shim_unavailable` instead of unguarded `System Events` global `Cmd+V`). Session routing enforces `allow_unscoped_fallback=False`, excludes any launcher-inherited controlling TTY from `P2`'s GUI PTY tree, scopes `tmux` client selection strictly to `P2`'s own TTY, and prevents cross-server stale registry title tags from hijacking a `P2` window that already matched its own `tmux` pane. (Residual trade-off: same-window, same-title split switches inside `P2` cannot be distinguished without `surface_id`.)

## 3. Shared Windows Bridge, WSL2 & Native Windows Adapters (`platform_win_shim.py`, `platform_wsl.py`, `platform_windows.py`, `win_shim.ps1`, `win_shim/*.cs`)

> Cross-check `platform_win_shim.py`, `platform_wsl.py`, `platform_windows.py`, `ffmpeg_recorder.py`, and `platform_common.py` whenever modifying the Windows/WSL2 bridge or capture lifecycle. `WinShimPlatformBase` (`platform_win_shim.py`) owns the shared `win_shim` JSONL RPC state machine, WASAPI capture generation tracking, HUD/beep dispatch, and clipboard/paste choreography; `WslPlatform` (`platform_wsl.py`) supplies WSL2-specific PowerShell resolution, `wslpath`, standalone probing, and optional WSLg PulseAudio fallback; `WindowsPlatform` (`platform_windows.py`) wires native Windows with hard-pinned PS 5.1, reverse-TCP transport (`CREATE_NO_WINDOW`), Win32 `KILL_ON_JOB_CLOSE` Job Object lifecycle (with stdin-EOF fallback), and read-only WSL2/dual-bridge hotkey conflict detection (`detect_windows_bridge_hotkey_conflicts` matching resolved Windows VK codes).

### PowerShell Resolution, ASCII & Stdin Rules
- **WSL2**: `resolve_powershell_exe()` checks `/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe`, then `PATH`, then `/c/...` (handles `appendWindowsPath=false` and custom `automount.root = /`); paths convert via `wslpath -w`.
- **Native Windows**: `resolve_windows_powershell_exe()` hard-pins `%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe` (never falls back to `pwsh` or arbitrary `PATH` binaries); `WindowsPlatform` passes `-CacheDir` directly without `wslpath`, resolving in precedence `AGENT_VOICE_INPUT_WIN_CACHE_DIR` -> explicit `AGENT_VOICE_INPUT_HOME\cache` -> `%LOCALAPPDATA%\agent-voice-input\cache` (falling back to `%USERPROFILE%\.agent-voice-input\cache`).
- **Strict 7-bit ASCII (No BOM)**: `win_shim.ps1` and all `win_shim/*.cs` MUST contain only 7-bit ASCII bytes (`<= 0x7F`, no UTF-8 BOM) so Windows PowerShell 5.1 parses them cleanly regardless of system ANSI code page. Enforced by `scripts/check_package.py`.
- **Closed Stdin for One-Shot Commands & Dual Transport**: `probe`, `self-check`, and `clip-self-check` MUST pass `stdin=subprocess.DEVNULL` to avoid PowerShell stdin hangs; only the persistent bridge keeps stdin open. `win_shim.ps1` supports `-Transport stdio|tcp -Port <port>` (default `stdio` for WSL2; `tcp` mode connects `NativeBridge.cs` to `127.0.0.1:<port>`, authenticates with the one-time token read from stdin line 1, and monitors stdin EOF as a parent-death fuse).

### Cached C# DLL, WASAPI Capture & Win32 Components
- **DLL Cache**: `win_shim.ps1` hashes PS/CLR version + pointer width + sorted `win_shim/*.cs` into `%LOCALAPPDATA%\agent-voice-input\cache\VoiceWinShim_<16hex>.dll`, falling back to merged in-memory `Add-Type` on `CS0016`/`CS1567`. Cold readiness timeout is `WIN_SHIM_COLD_TIMEOUT_SEC = 180.0s` (aliased as `WSL_SHIM_COLD_TIMEOUT_SEC` in `platform_wsl.py`).
- **Audio Capture**:
  - `wsl_source = "auto"` prefers Windows WASAPI 16 kHz capture inside `win_shim` (`rec_start` / `rec_stop` base64 WAV / `rec_release` / `rec_cancel`) and falls back to `FfmpegWavRecorder` on WSLg PulseAudio (`/mnt/wslg/PulseServer`, `RDPSource`).
  - Monotonic `_winmm_gen` (`rec_gen`) correlates `rec_lost`/`rec_recovered`/`rec_silent`/`rec_audio_active` events; `_rec_writer` pins stop/release to the starting shim.
  - **Lock invariant**: never nest `_winmm_state_lock` with `JsonlShimMixin._shim_lock`.

| C# File | Role |
| --- | --- |
| `NativeBridge.cs` | `WH_KEYBOARD_LL` hook, `GetForegroundWindow`/`GetWindowText`, `SendInput` paste chords (`resolve_windows_paste_chord`, `SendPasteChord` capturing immediate `Marshal.GetLastWin32Error()` and `ClassifySendInputResult` distinguishing `send_input_partial` `0 < sent < n` from `send_input_failed` `sent == 0` with `send_input_sent`/`send_input_expected`/`send_input_err` reply fields), `PowerBroadcastWindow`. |
| `HotkeyEngine.cs` | Windows tap-toggle / PTT / hold-cancel FSM and paste-blocking key state checks. |
| `WasapiRecorder.cs` | WASAPI 16 kHz capture, automatic device recovery, initial-silence detector, `rec_gen` gating. |
| `ClipboardGuard.cs` | Hung-owner guard (`IsHungAppWindow`), `<= 10 MiB` snapshot, transient markers (`AgentVoiceInputTransient`, `CanIncludeInClipboardHistory=0`, `CanUploadToCloudClipboard=0`), pre-`EmptyWhenOpen()` deadline and owned-transient persistent-downgrade gating, post-`EmptyWhenOpen()` timer stop with same-lock snapshot recovery on transient or persistent set failure, lock-free pre-paste ownership check (`IsCurrentTransientClipOwned()`), and `1200ms` restore (<=3 retries at `60ms`) explicitly armed via `ArmPendingClipRestore()` only after `SendPasteChord` succeeds (or flushed immediately on post-write `paste_deadline_exceeded`), gated on `GetClipboardSequenceNumber()` + token match. |
| `HudPill.cs`, `SelfCheck.cs` | Per-monitor DPI-aware WinForms floating HUD pill (including persistent static `initial_silence` amber toast with `autoHideMs = 0`, leaving `mic_no_stream` at `2600ms`); headless FSM/layout/clipboard self-check suite. |

## 4. Native Linux Desktop (`platform_linux.py`, `linux_env.py`, `linux_hotkeys*.py`)

- **Session Validation (`validate_linux_desktop_session`)**: Detects Wayland vs X11, verifies local X11 Unix/abstract socket reachability (`<200ms`) and `xprop` display auth (3-state: `ok` / `auth_failed` / `unverifiable`).
- **Capture & Hotkeys (No Persistent Native Shim)**:
  - Audio uses `FfmpegWavRecorder` on PulseAudio/PipeWire-Pulse, excluding `.monitor` sources (`8.0s` startup timeout for Bluetooth vs `6.0s` standard).
  - `linux_hotkeys*.py` registers desktop shortcuts invoking absolute CLI argv (`build_hotkey_argv`, forwarding `AGENT_VOICE_INPUT_{HOME,CONFIG,RUNTIME_DIR}` via `env`):
    - GNOME: `gsettings` custom keybindings (`linux_hotkeys_gnome.py`).
    - KDE Plasma 5/6: `kglobalaccel` D-Bus + atomic `.desktop` files with transactional rollback (`linux_hotkeys_kde.py`).
- **Delivery Precedence (`LinuxPlatform.deliver_text`)**:
  1. `origin_drifted` -> persistent clipboard fallback.
  2. Verified `tmux` pane (Wayland & X11) -> zero-clipboard `deliver_via_tmux_buffer()` (`load-buffer` + `paste-buffer`).
  3. X11 non-tmux (`xclip` + `xdotool`):
     - Verifies active XID + tab/desktop title; completes settle pacing (`before_clipboard_write`) before waiting `<= 1.5s` for modifier release (`is_x11_modifier_held`, **never** `--clearmodifiers`).
     - Backs up clipboard (`image/png <= 16 MiB` or `UTF8_STRING <= 1 MiB`), passes `_confirm_commit()`, writes clipboard, re-verifies title, XID, and modifier state before `xdotool key`.
     - Arms a `1200ms` asynchronous restore timer (when a backup exists) that restores only if current `UTF8_STRING` still equals speech and the restore generation remains valid immediately before writing; rapid-fire pastes atomically bind pending backup reuse to the pending generation without cancelling before `_confirm_commit()` (skipping backup if readback is unreadable), persistent writes and auto-paste cancel pending timers and refuse competing writes if waiting on an in-flight restore times out, and `close()` forbids new timers while allowing an already-claimed in-flight restore to finish within its bounded wait (revoking generation on timeout) or flushing an unstarted pending restore with bounded wait/join.
  4. Wayland non-tmux (or unsupported terminal / missing tools) -> fail-closed persistent `wl-copy` (`manual_paste`). Wayland blocks non-`all` desktop `hotkey.scope` unless triggered via `tmux`.
- **HUD & Beep**: Async dual-slot `gdbus` `org.freedesktop.Notifications` worker (`250ms` min interval, `5s`..`60s` backoff on error—except KDE Plasma's `ExcessNotificationGeneration` duplicate-notification throttle, which `platform_linux.py` treats as a no-op success preserving `replaces_id` without arming backoff; persistent `initial_silence` toast uses `expire_ms = 0` and closes via `CloseNotification` on `hide_toast` or in-place `replaces_id` toast overwrite; the 5 retryable failure states `error_retry`, `asr_empty_retry`, `paste_failed_retry`, `partial_asr`, `partial_asr_copied` emit standalone non-transient notifications with `replaces_id = 0`, `'transient': <false>`, `expire_ms = 5000`, and redacted fixed error copy detached from `_hud_toast_id` replacement/auto-close/teardown); synthesized PCM beep via `pacat` / `pw-cat`.

## 5. Cross-Platform Delivery & Clipboard Invariants

- **Two-Clock Budget**:
  - Clock 1 (`PasteHoldDeadlineTracker`) waits for key release (`max_duration_sec + 2s` during PTT recording, `>= 5s` idle, `4.0s` cap when key state unreadable).
  - Clock 2 (`8.0s` macOS/WSL) starts fresh after release so long key holds never trigger `paste_deadline_exceeded`.
- **Anti-Cross-Talk Recheck**: Same-window verification invokes `same_window_verifier` (catching desktop conversation switches inside one window) followed by one lightweight `foreground_identity_matches()` recheck closing the DB-query TOCTOU window. On Windows/WSL2 multi-tab terminals, `WinShimPlatformBase.deliver_text` also attaches mutually exclusive title guards (`expect_session_token`, `expect_shell_title`, or `expect_title` for untagged non-explicit-shell tabs—stripping elevation prefixes and transient TUI spinners while preserving tab/tmux indices such as `[1/2]` or `0:0.1`) verified before and after transient clipboard writes in `win_shim.ps1`; origins whose normalized title is empty (empty or spinner-only titles) omit `expect_title` and fall back to `hwnd` and process-name checks.
- **Single Clipboard Writer & Restore Window Alignment**: When `mac_shim` (`paste_clip`) or `win_shim` is online, the shim exclusively owns clipboard writes and restores (verifying the clipboard sequence number—`changeCount` / `GetClipboardSequenceNumber()`—before restoring) — Python never runs a competing `pbcopy` on the hot path. All three clipboard auto-paste paths—`mac_shim`, `win_shim`, and Linux X11 (`platform_linux.py`)—use a unified `1.2s` (`1200ms`) asynchronous restore timer armed **only after** paste key-chord injection succeeds (`writeTransient -> verify/check -> inject -> armTimer`; Linux Wayland has no auto-paste and stays `0.0s`). Note that for simulated paste chords (`CGEvent` / `SendInput` / `xdotool`), `pasted=true` only confirms that the key chord was injected into the OS input queue—it is not an application-level receipt that the target control consumed the text; restoring earlier than a busy or Electron/X11 target app reads the clipboard causes the app to paste stale pre-dictation clipboard contents instead of the dictated speech. Consecutive clipboard pastes pace against the platform's restore window (`WinShimPlatformBase` [`WslPlatform` / `WindowsPlatform`]: `1.2s`, `MacOSPlatform`: `1.2s`, `LinuxPlatform` X11: `1.2s`, Wayland: `0.0s`; zero extra delay for single utterances or direct Ghostty/`tmux` delivery), and short-lived CLI commands (`once`/`retry`) finish the remaining asynchronous restore delay on the Python side before `plat.close()` so teardown cleanup never prematurely flushes the transient clipboard.
- **Focus / Modifier Fallback & Deferred Auto-Paste**: Focus drift or held modifiers skip paste and write speech persistently, accumulating consecutive unpasted items in `_batch_unpasted_clips` (`\n\n`-joined) until next clipboard paste or `idle`. When `[delivery].deferred_paste_timeout_sec > 0` on macOS, single-utterance `focus_changed` fallbacks from single-instance Ghostty or macOS `tmux` bind the shim's atomic `clipboard_seq` and `_shim_instance_id`, poll lightweight `deferred_probe` (zero `CGWindowList` off-app, zero `AXTitle` off-window, zero AppleScript), and deliver once via `deferred_paste_direct()` (Ghostty JXA `inputText` over UTF-8 `stdin` or `tmux paste-buffer`, never `Cmd+V`) after input release and 350 ms quiet settle.
- **No Blind Overwrite**: On `shim_paste_unconfirmed` or `tmux_paste_unconfirmed` (timeout/EOF after send), Python never retries paste or overwrites the clipboard; it returns `pasted=False, clipboard=False` so the daemon stashes WAV in `failed/`.
- **Explicit Clipboard Non-Goals**: Under rare conflicts (hung RDP/Office promised pasteboard, oversized payloads, or concurrent user copy during read), prioritize no hang/crash, no wrong-window paste, speech priority, and never overwriting fresh user content with stale snapshots—simply skip restore rather than adding recapture loops, multi-slot streaming worker pools, or post-write two-phase rollback.

## 6. Packaging & Verification Sync Points

- **Package Data Sync & Runtime Lookup** (bundled native bridge sources `win_shim.ps1`, `win_shim/*.cs`, and `mac_shim/*.swift` are located at runtime via `Path(__file__).resolve().with_name(...)`; whenever adding/renaming them, sync):
  - `pyproject.toml` (`[tool.setuptools.package-data]`) and `MANIFEST.in`.
  - `control_ipc.py` (`compute_package_build_id`) so daemon drift detection covers new bridge files.
  - `scripts/check_package.py` (`CORE_WHEEL_ENTRIES`, `CORE_SDIST_SUFFIXES`, and strict 7-bit ASCII check on Windows shims).
- **Coverage Tiers (`scripts/check_coverage.py`)**:
  - Tier 1 (`>=95%` stmt / `>=90%` branch): `app_scope`, `linux_env`.
  - Tier 2 (`>=85%` / `>=74%`): `_tmux`.
  - Tier 3: `_os_compat`, `_shim_transport`, `platform_common`, `platform_macos`, `platform_win_shim`, `platform_wsl`, `platform_windows`, `platform_linux`, `ffmpeg_recorder`, `linux_hotkeys*`.
- **Verification Entrypoints**:
  - Bridge & delivery: `tests/test_bridge_rpc_and_delivery.py`, `tests/test_app_scope_and_global_delivery.py`, `tests/test_tmux.py`, `tests/test_windows_m1a_ipc_and_transport.py`, `tests/test_windows_m1b_runtime.py`.
  - Platform suites: `tests/test_macos_platform.py`, `tests/test_linux_platform.py`, `tests/test_linux_env.py`.
  - Contracts & packaging: `tests/test_architecture_contracts.py`, `tests/test_arch_boundaries.py`, `tests/test_check_package.py`, `python3 scripts/check_package.py`.
  - Native headless checks: `mac_shim --self-check` (`run_mac_shim_self_check`), `win_shim.ps1 -Mode self-check` / `clip-self-check` (`run_win_shim_self_check`).
