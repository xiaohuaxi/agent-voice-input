# Architecture Overview

Cold-start architecture map for coding agents and maintainers working on `agent-voice-input`.
Read the matching subsystem doc in `docs/architecture/` before modifying code.

## End-to-End Pipeline & Dataflow

```text
Global Hotkey / CLI IPC (`control.sock` / Windows `control.json`: toggle | rec_start | rec_stop | cancel)
       |
       v
[Capture Lane: single-owner `avi-capture-lane` thread (`daemon.py`)]
  Start: debounce & scope gate -> capture lightweight origin window
         -> start platform recorder (AVFoundation / WASAPI / PulseAudio)
         -> async `_OriginWindowProbe` + `RemoteSshManager` prefetch
         -> arm `max_duration_sec` timer & `InitialSilenceMonitor`
  Stop : drain & stop recorder -> enqueue `_QueuedUtterance` (FIFO, cap 8)
       |
       v
[Pipeline Workers: up to `PIPELINE_MAX_CONCURRENCY = 2` (`daemon.py`)]
  1. Audio Gate (`audio_proc.py`, lock-free):
       16k mono PCM -> duration / voiced / sparse-click / steady-noise gates
       -> VAD silence trim (`balanced`|`conservative`, 10ms crossfade)
       -> RMS normalize (-20 dBFS, <=40 dB gain, 0.99 peak limit)
  2. Stage 1 (`daemon_pipeline.py`, serialized by `_stage1_lock`):
       origin probe -> `SessionTracker` context + hotwords
       -> split >180s (300s OpenRouter / 115s DeepSeek / 610s single-hop incl. codex-cli & agy 32 kbps MP3; 180s serial WAV fallback on codex-cli / agy if ffmpeg is absent or MP3 encoding fails) WAV -> parallel ASR (<=2 chunks; serial 1 for codex-cli / agy)
  3. Stage 2 (`refiner*.py`, concurrent outside `_stage1_lock`):
       skip if `refiner.provider=off` or single-hop (unless `force_on_single_hop`)
       -> prefix-cached LLM refinement (raw Stage 1 fallback on error)
  4. Ordered Commit Gate (`_commit_cv` FIFO by `seq_id`) & Delivery (`_deliver_lock`):
       `CancelToken.try_commit()` -> focus & key-release guards
       -> zero-clipboard (`tmux paste-buffer` / Ghostty direct input)
          OR same-window clipboard paste + delayed restore
          OR focus-changed / modifier-held persistent clipboard fallback
       -> `failed/` WAV stash on error/partial/cancel; optional async `[archive]`
```

## Module Map

### Daemon & Pipeline

| Module | Responsibility |
| --- | --- |
| `daemon.py` | `VoiceInputDaemon`: capture lane, 2-worker pipeline, commit gate, HUD diff, shutdown. |
| `daemon_pipeline.py` | `run_pipeline_once`, Stage 1/2 wiring, chunked ASR, `_OriginWindowProbe`, selftest/probe. |
| `cancel.py` | `CancelToken` (`ACTIVE -> CANCELLED \| COMMITTED`), `OperationCancelled`, deadlines. |
| `control_ipc.py` | Local control IPC (POSIX `AF_UNIX` `control.sock`; Windows `127.0.0.1:0` loopback TCP + 64-hex token in `control.json`), `daemon.lock`/`daemon.pid`, `build_id`/`config_sig` drift, `diag.jsonl`. |
| `audio_proc.py` | 16k WAV decode, bounded multi-format decode (`decode_audio_bytes_to_wav`), silence/noise gates, VAD trim, pause chunking, `failed/`, `[archive]`. |
| `ffmpeg_recorder.py` | `FfmpegWavRecorder`, stall watchdog, `InitialSilenceMonitor`, startup error taxonomy. |
| `hud.py` | HUD layers (`control`/`main`/`toast`), bilingual copy, pure `derive_main_hud` diffing. |
| `diagnose.py` | Read-only live health, `diag.jsonl` allowlist & anomaly flags, redacted log tail. |

### Platform Bridges & Delivery

| Module / Asset | Responsibility |
| --- | --- |
| `platform_common.py` | `ForegroundWindow`, `PasteOutcome`, `PasteHoldDeadlineTracker`, `JsonlShimMixin`, `_ShimWriter`, `silence_peak_threshold`. |
| `_shim_transport.py` | Unified non-blocking 3-state frame writer (`write_nonblocking_frame`) and single-owner authenticated reverse-TCP shim transport (`ReverseTcpShimTransport`, `spawn_reverse_tcp_shim_transport`). |
| `_os_compat.py` | Layer-4 narrow cross-platform OS primitives (reparse/symlink checks, POSIX private permissions & Windows NTFS protected DACL / owner-SID verification and atomic private writes backed by vendored `py_zerokit.private_fs` & `atomic_io.replace_file`, PID liveness, directory mutex). |
| `local_cli.py` | Local CLI binary discovery (`codex`/`agy`), Windows npm `cmd-shim` static unpacking (anti-BatBadBut), and read-only Microsoft Store Codex package detection (depends solely on `_os_compat.py`). |
| `platform_macos.py` | macOS adapter: `swiftc` compile/cache, AVFoundation capture, Ghostty/tmux/Cmd+V, TCC. |
| `mac_shim/*.swift` | Swift helper (`BridgeMain`, `HotkeyEngine`, `WindowProbe`, `ClipboardGuard`, `AudioMonitor`, `HudPanel`, `HudLayout`, `SelfCheck`). |
| `platform_win_shim.py` | Shared `win_shim` JSONL RPC base (`WinShimPlatformBase`): WASAPI capture generation tracking, HUD/beep dispatch, clipboard protection, `SendInput` paste choreography, anti-cross-talk foreground rechecks. |
| `platform_wsl.py` | Thin WSL2 subclass (`WslPlatform(WinShimPlatformBase)`): `powershell.exe` lookup, `wslpath`, standalone probe, optional WSLg PulseAudio fallback. |
| `platform_windows.py` | Native Windows subclass (`WindowsPlatform(WinShimPlatformBase)`): hard-pinned PS 5.1, reverse-TCP `win_shim` transport, Win32 `KILL_ON_JOB_CLOSE` Job Object, read-only WSL2/dual-bridge hotkey conflict detection. |
| `win_shim.ps1` + `win_shim/*.cs` | 7-bit ASCII PS 5.1 host + C# DLL (`NativeBridge`, `HotkeyEngine`, `WasapiRecorder`, `ClipboardGuard`, `HudPill`, `SelfCheck`). |
| `platform_linux.py` | Linux desktop: session validation, PulseAudio, `tmux`/X11/Wayland delivery, `gdbus` HUD. |
| `linux_env.py` | Pure parsers for Linux session, PulseAudio sources, `gsettings`, `xprop`, X11 modifiers. |
| `linux_hotkeys*.py` | Linux shortcuts (`linux_hotkeys`, `_common`, `_gnome` `gsettings`, `_kde` `kglobalaccel`). |
| `app_scope.py` | Window classification (`all`/`coding`/`terminals`), remote-desktop yield, paste chords. |
| `_tmux.py` | `tmux` server/socket discovery, pane/client snapshots, `load-buffer` / `paste-buffer`. |
| `deferred_paste.py` | Cross-platform per-target FIFO pending delivery mailbox (`PendingDeliveryMailbox`) for macOS Ghostty / `tmux` (zero-clipboard direct delivery) and Windows / WSL2 terminals + dedicated SSH clients (`no_fallback_write` auto-paste). |

### Context & Session Routing

| Module | Responsibility |
| --- | --- |
| `session_ctx.py` | `SessionTracker`: local/desktop/remote session resolution, incremental JSONL context. |
| `session_model.py` | Immutable `SessionSnapshot`, window title hint parser, refiner turn chunking. |
| `session_discovery.py` | Stateless `/proc`, TTY, Darwin PTY tree, and CLI local storage session discovery. |
| `session_registry.py` | Runtime session registry persistence, validation, pruning, non-`/proc` fallback. |
| `session_title.py` | OSC 2 terminal title & registry helper for Claude Code and Antigravity CLI. |
| `integrate.py` | Idempotent CLI hook installer for Claude Code, Codex CLI, and Antigravity CLI. |
| `workspace_ctx.py` | Git status, shallow workspace scan, workspace hotwords, shared desktop helpers. |
| `workspace_{agy,claude,codex,grokbot}.py` | Desktop binding: Antigravity IDE, Claude Desktop (Code/Cowork), Codex Desktop, macOS Grok Bot. |
| `remote_foreground.py` | Local SSH foreground detection, title/argv host parsing, hostname matching. |
| `remote_ssh.py`, `_remote_probe.py` | Allowlisted zero-install `ssh <host> python3 -` probe, circuit breaker, async prefetch. |

### ASR, Refiner & HTTP Transport

| Module | Responsibility |
| --- | --- |
| `asr_base.py` | `AsrError`, `BaseAsrProvider`, shared context/hotword/single-hop helpers. |
| `asr_providers.py`, `asr_doubao.py` | Cloud/local ASR factory (`openrouter`, `dashscope`, and official `openai` 32kbps MP3 pre-compression w/ WAV fallback, `doubao`, `gemini`, `deepseek`, `groq`, `siliconflow`, `openai-compatible`, `codex-cli`, and explicit opt-in `agy` native audio single-hop). |
| `refiner.py`, `refiner_core.py` | Stage 2 factory, prompt/context chunk builders, retry loop, Stage 1 raw fallback. |
| `general_history.py` | Pure in-memory `general`-mode personal dictation history (10K sealed chunks, 40K cap, global/app scope, zero disk I/O). |
| `general_history_store.py` | Atomic single-file persistence (`general/history.json`), receiver SHA-256 fingerprint isolation, and non-blocking directory locking for `GeneralHistoryStore`. |
| `refiner_responses.py` | `OpenAIResponsesRefiner` for official OpenAI Responses API (`openai` API key) and official Sign in with ChatGPT OAuth (`chatgpt`, alias `codex`, pinned to `https://api.openai.com/v1/responses`). |
| `openai_oauth.py` | Standalone stdlib-only OpenAI / ChatGPT OAuth 2.0 + PKCE + OIDC client (RS256 JWKS verification, `0600` `auth/chatgpt.json` via vendored `py_zerokit.private_fs`, local-first logout, 14-day keepalive, zero business-module or `ctypes` imports). |
| `refiner_codex_cli.py` | Local official Codex CLI (`codex app-server`) Stage 2 refiner subprocess (ChatGPT subscription only, 4-step handshake, dynamic MCP disable, ephemeral thread LRU, fail-closed tool sentinels). |
| `refiner_agy.py` | Local Antigravity CLI (`agy acp`) Stage 2 refiner and explicit opt-in native audio single-hop (`audio_mode=True`) subprocess in per-instance isolated storage. |
| `prompts.py`, `llm_common.py` | Zero-internal-import dictation prompts; cross-stage `AsrResult` & LLM helpers. |
| `http_transport.py`, `http_retry.py` | Pure-stdlib HTTP/1.1 Keep-Alive client, split timeouts, `CancelToken` abort, pacing. |

### Hotwords, Config & CLI

| Module | Responsibility |
| --- | --- |
| `hotwords.py` | Personal hotwords & suppress-table model, parser, stat-validated loader cache. |
| `hotwords_budget.py` | Provider Stage 1/2 item/char quota projection and prompt hint formatting. |
| `hotwords_edit.py` | Directory-locked atomic editor and CAS replacement for hotword/suppress files. |
| `inline_hotwords.py` | Deterministic core for multilingual AI-native voice-managed personal hotwords (TTL recent-utterance ring buffer with boundary-safe truncation, strict single-trailing-sentinel & grounding validation, anti-swallow fallback, bounded-lock CAS updates). |
| `config.py`, `config_toml.py` | `config.toml` loader (vendored `py_zerokit.toml` / `tomli`), `CREDENTIAL_ENV_ORDER`, `redact_secrets`. |
| `_entry.py`, `__init__.py` | Pre-import Python 3.10+ guard, POSIX-only fast `control.sock` IPC (`toggle`/`cancel`; Windows falls back to standard CLI), timeout constants. |
| `cli.py`, `cli_common.py` | Top-level CLI parser/dispatch (including early lazy `transcribe --json` dispatch, which accepts only `--config` and explicitly rejects other global override flags before stdin/decode/network) and shared formatting/path/credential helpers. |
| `transcribe.py` | Stateless programmatic audio transcription (`from agent_voice_input.transcribe import transcribe_audio` & `transcribe --json` CLI; optional `asr={"provider":"<name>","model":"<id>"}` two-stage override; never writes desktop state, archive, general history, failed queue, or diagnostic logs, and never reads `personal.txt`; only `mp4_aac` seekable temp-file fallback when pipe decoding fails or returns empty PCM, isolated `0700` per-request temp workdirs for local CLI refiners, or OAuth token refresh may touch controlled private temp/auth files). |
| `cli_{run,setup,auth,doctor,ping,hotwords,service}.py` | Subcommands (`start`/`stop`/`restart`/`once`/`retry`, `init`/`integrate`/`hotkey`, `auth login\|status\|logout`, `doctor`, `ping`, `hotwords`, `install-service`/`uninstall-service`/`service-status`). |

## Global Invariants & Non-Goals

### Runtime & Host Dependencies
- **Stdlib-only Python 3.10+**: `src/agent_voice_input/` and `bin/agent-voice-input` use zero third-party Python packages; vendored zero-dependency helpers live under `src/agent_voice_input/_vendor/py_zerokit/` (`atomic_io`, `file_lock`, `private_fs`, `toml`; prefer reuse; upgrade/drift-check via `py-zerokit-vendor sync` / `check`).
- **Host binaries**:
  - `ffmpeg`: audio capture, decoding, STT upload (`openrouter`, `dashscope` `>= 3s`, official `openai` `>= 15s`, and `codex-cli` / `agy` audio at `32 kbps`) & single-hop (`64 kbps`) MP3 pre-compression (graceful WAV fallback when absent), and optional MP3 archive encoding (optional on native Windows where WASAPI captures 16 kHz PCM WAV natively).
  - `powershell.exe` (Windows / WSL2): Windows PowerShell 5.1 host for native hotkey, WASAPI capture, HUD, and clipboard bridge (hard-pinned to `%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe` on native Windows; never falls back to `pwsh`).
  - `swiftc` + `osascript` (macOS): on-demand `mac_shim` compilation and Ghostty scripting.
  - `tmux`, `xclip`, `xdotool`, `wl-copy`, `gdbus`, `gsettings` (Linux): delivery, HUD, and shortcuts.
  - Optional Stage 2 CLI refiners: `codex` (`>= 0.177.3`, uses `codex app-server` which upstream currently marks `[experimental]`) and `agy` (`>= 1.6.7`, isolated per-instance `agy acp`).

### Trust Boundary, Privacy & Storage Layout
- **Single-user desktop model**: Defend cross-trust inputs (OSC 2 titles, HTTP responses, SSH probe JSON), validate `config.toml` syntax/ranges, and enforce other-UID privacy on managed private runtime/audio dirs (`0700`) and credential/state/audio files (`0600`, `O_NOFOLLOW`, atomic writes).
- **Non-goals**: No anti-tamper lockouts against same-UID local processes.
- **Env compatibility**: Preserve `nvm`/`fnm`/Homebrew non-interactive `PATH`, macOS system symlinks, inherited `setgid`/`sticky` bits, enterprise/team subscription accounts, and nullable upstream fields.
- **Transient-error recovery**: Prefer exponential backoff and cooldown recovery for upstream network or local helper process transient errors rather than permanent lockout on a single timeout.
- **Zero-prose diagnostics**: `redact_secrets` scrubs logs, exceptions, `status`, and `diag.jsonl`. Never write speech prose, session context, or hotword terms into `status`, `daemon.log`, or `diag.jsonl`.
- **App dir** (`~/.agent-voice-input` on POSIX / `%LOCALAPPDATA%\agent-voice-input` on Windows, or `AGENT_VOICE_INPUT_HOME`):
  - `config.toml`, `.env`, `auth/` (`0700`, containing `0600` `chatgpt.json` and `jwks_cache.json` for official OpenAI OAuth; completely isolated from `~/.codex/auth.json`), `hotwords/personal.txt` (when `init` targets `<app_dir>` and no `.gitignore` exists yet, it creates a default `/*` whitelist `.gitignore` allowing only `.gitignore` and `hotwords/` and ignoring `.env`, `auth/`, `config.toml`, `audio/`, `transcripts/`, and `general/`; external config paths do not create `.gitignore`, and pre-existing user `.gitignore` files are left unmodified).
  - Opt-in `[archive]` (`archive.save_audio` and `archive.save_transcripts` both default `false`, controlled independently):
    - `audio/<id>.mp3` (`audio_max_count=1000`, `0` disables pruning; falls back to `.m4a` / `.wav` if `ffmpeg` or MP3 encoding fails).
    - `transcripts/YYYY-MM.jsonl` (strict 16-field transcript schema only; details in `docs/architecture/daemon-and-pipeline.md` §5).
  - Default-on `[refiner.general_history]` (`enabled=true`, `persist="always" | "on_exit" | "off"`, default `"always"`; set `enabled=false` to disable or `persist="off"` for in-memory only): `general/history.json` (`0700`/`0600`, Schema v1 JSON, receiver SHA-256 fingerprint & `scope` isolated, `8 MiB` cap, no TTL, whole-entry `redact_secrets` gate across all modes; details in `docs/architecture/daemon-and-pipeline.md` §5 and `docs/architecture/refiner-and-caching.md` §1.1).
- **Runtime dir** (`get_runtime_dir()` / `AGENT_VOICE_INPUT_RUNTIME_DIR`, `0700` on POSIX / protected private NTFS DACL on Windows):
  - `daemon.lock`, `daemon.pid`, `control.sock` (POSIX) or `control.json` (Windows loopback TCP endpoint), `daemon.log` (+ `.1`), `diag.jsonl` (<=10 MB).
  - `failed/*.wav` (`0600`, 24h TTL, max 10) for recoverable post-capture errors and in-pipeline cancels.

### Concurrency, Config & Hard Redlines
- **Single-owner concurrency**:
  - `avi-capture-lane` owns capture state transitions.
  - `_ShimWriter` owns native shim writes and close (POSIX stdio pipe or `ReverseTcpShimTransport` loopback TCP + `proc.stdin` parent-death fuse).
  - macOS `PasteboardGuard` writes/restores strictly on `DispatchQueue.main`.
- **Atomic writes**: Persistent state, configs, hotwords, caches, and `failed/` WAVs write a same-dir `0600` temp file then atomically `os.replace` (or `os.link` + unlink).
- **Config vs env vars**: Keep user knobs in `config.toml` (and required CLI flags); do not mirror every setting to `AGENT_VOICE_INPUT_*`.
  - Env vars are reserved for provider credentials (`CREDENTIAL_ENV_ORDER`, suffix form first, legacy prefix aliases second), bootstrap paths (`AGENT_VOICE_INPUT_HOME`, `AGENT_VOICE_INPUT_CONFIG`, `AGENT_VOICE_INPUT_RUNTIME_DIR`), platform cache override (`AGENT_VOICE_INPUT_CACHE_DIR`), and low-level process coordination/diagnostic hooks.
- **Redlines**:
  - Refiners (including `codex-cli` and `agy` native audio single-hop input) run strictly plain-text without invoking or approving tools (`codex-cli` and `agy` enforce fail-closed event-stream interception on built-in CLI tool declarations).
  - `[refiner] fast` defaults strictly to `false` (user opt-in only; agents must never enable it or edit user config to turn it on). When `false`, `service_tier` / `serviceTier` / `serviceTierForTurn` are completely omitted (`codex-cli` inherits user-configured Codex settings untouched). Only when the user explicitly sets `[refiner] fast = true` does `codex-cli` pass turn-scoped `serviceTierForTurn = "priority"` on `turn/start` (never `-c service_tier`, never `thread/start`, never editing `~/.codex/config.toml`) and `chatgpt` / official OpenAI `/v1/responses` pass `service_tier = "priority"` strictly to official `https://api.openai.com/v1/responses`.
  - Never call or probe any consumer ChatGPT `backend-api/*` route anywhere (unconditionally blocked across config, refiner, and transport layers) and never read or symlink `~/.codex/auth.json`; ChatGPT OAuth (`chatgpt`, alias `codex`) is pinned strictly to `https://api.openai.com/v1/responses`, while `codex-cli` delegates auth/transport strictly to local official `codex app-server` after verifying ChatGPT subscription.

### Cross-File Sync Points
- **Module inventory**: Add/rename/delete `src/agent_voice_input/*.py` -> update tier tables in `scripts/check_coverage.py`.
- **Bridge assets**: Changes to `win_shim.ps1`, `win_shim/*.cs`, or `mac_shim/*.swift` -> sync:
  - `pyproject.toml` (`[tool.setuptools.package-data]`)
  - `MANIFEST.in`
  - `control_ipc.py` (`compute_package_build_id`)
  - `scripts/check_package.py`
- **Config / credentials**: Schema or env changes -> sync:
  - `config.example.toml` and `config.example.env`
  - `README.md` and `README.zh-CN.md`
- **CLI session hooks**: Hook or routing changes -> cross-check `session_title.py`, `session_registry.py`, `session_ctx.py` and sync `integrations/` and `integrations/README*.md`.

## Task-to-Doc Routing Index

| Task Domain | Read First |
| --- | --- |
| Daemon state machine, capture lane, VAD/gates, `CancelToken`, `failed/` retry, `[archive]`, `control.sock` | `docs/architecture/daemon-and-pipeline.md` |
| Native shims (`mac_shim`, `win_shim`), `JsonlShimMixin`, clipboard restore, Linux desktop/hotkeys, packaging | `docs/architecture/platform-bridges.md` |
| Session matching, OSC 2 hooks, IDE/desktop binding, `tmux` routing, SSH remote probe & anti-cross-talk | `docs/architecture/context-routing.md` |
| Refiner prompts, context chunking, prefix cache reuse, Responses / ChatGPT OAuth / `agy` refiner, single-hop ASR | `docs/architecture/refiner-and-caching.md` |
| Personal hotwords, suppress rules, provider quotas/budgeting, AI-driven incremental review | `docs/architecture/hotwords.md` |
| Agent-assisted installation, onboarding, and environment setup | `docs/agent-setup.md` |
| Offline test commands, coverage/mock policy, macOS/WSL2/Linux live verification, packaging & CI matrix (`docs_only`) | `docs/verification.md` |
| Coverage tiers, branch/statement thresholds, and parallel test runner (`--require-branch` / `--no-coverage`) | `scripts/check_coverage.py` |

## Fast Verification Entrypoints

- Full offline parallel suite + tiered coverage gate: `python3 scripts/check_coverage.py --require-branch` (or `--no-coverage` without `coverage`).
- Packaging & 7-bit ASCII shim verification: `python3 scripts/check_package.py`.
- Targeted unit test module: `PYTHONPATH=src python3 -W error::ResourceWarning -m unittest tests/test_<name>.py -v`.
