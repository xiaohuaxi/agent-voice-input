**English** | [简体中文](https://github.com/xiaohuaxi/agent-voice-input/blob/main/README.zh-CN.md)

# agent-voice-input

[![PyPI version](https://img.shields.io/pypi/v/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![Python 3.10+](https://img.shields.io/pypi/pyversions/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![CI](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml/badge.svg)](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml) [![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE)

**Session-aware voice input for coding agents—grounded in your live dialogue, repo, and SSH hosts.**  
A lightweight local background service (not an IME) for **macOS**, **Windows (Native 🧪 & WSL 2)**, and **Ubuntu desktop (GNOME & KDE Plasma)**. Built for **Codex**, **Antigravity (`agy`)**, and **Claude Code** (CLI + macOS / native Windows 🧪 desktop apps), while working out of the box in IDEs, remote SSH hosts, and everyday apps.

![agent-voice-input example: turns rambling speech like "In oath pie, change login timeout—wait no, refresh token expiry to 7 days and add unit tests" into a clean prompt referencing auth.py and refresh_token using live repo context, with Stage 2 AI refinement reusing ChatGPT (OpenAI OAuth / codex-cli) or Antigravity (agy) subscriptions at zero extra refiner API cost](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/hero-en.png)

- **Live session, repo & zero-install SSH context**: Injects active dialogue, `git status`, and workspace filenames across **Codex**, **Antigravity (`agy`)**, **Claude Code**, IDEs, and remote SSH hosts (Python `>= 3.10` only).
- **Split ASR & refinement—reuse ChatGPT / AGY**: Pair one low-cost Stage 1 ASR key (OpenRouter, DashScope, DeepSeek) with your **ChatGPT** (official OAuth) or **Antigravity (`agy`)** subscription at zero extra refiner API cost, or run both stages on one key.
- **Rambling speech in, reviewable prompt out**: Rewrites mid-sentence corrections and mixed CN/EN identifiers into clean instructions and pastes them back for review—**never auto-sent**.
- **Pause-to-think VAD trimming**: Pure-stdlib VAD trims dead air and long pauses before ASR (default up to 10 min, configurable or unlimited), cutting latency and billed audio.
- **Evolving hotword glossary (with voice commands)**: Pin project terms and mishearing aliases in `personal.txt` across both stages, or add/remove terms & aliases and update capitalization in place (`set_case`) by voice in any language during Stage 2 text refinement—standalone, inline within normal dictation, or via cross-turn correction (e.g., *"add KestrelDB to hotwords"*, *"change FooBar to lowercase in hotwords"*, *"map 'koffka' to Kafka in hotwords"*, or *"the last one wasn't X, it's Y — add it to hotwords"*). On by default (`[hotwords] inline_commands = true`) with bilingual toast feedback (`zh` / `en`) and zero accidental pasting for valid pure commands (Stage 2 text refiners only—inactive under default single-hop multimodal unless `refiner.force_on_single_hop = true` on non-`codex-cli` channels, or `refiner.provider = "off"`; see [Voice Commands Guide](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md#managing-hotwords-by-voice-inline-voice-commands)), and optionally maintained by your coding agent.
- **Pure local, no phone-home, zero third-party deps**: Capture, VAD, and context routing run locally straight to your chosen providers—no author servers, no analytics, no SSH mic forwarding, and pure Python stdlib runtime.

## Demo

Real terminal recording in **Antigravity (`agy`)** (26s, turn sound on): a natural spoken request with a mid-sentence correction, refined with live session context into an exact prompt referencing `audio_proc.py`, `keep_before_samples`, and `min_pause_samples`.

https://github.com/user-attachments/assets/7c8babf8-1fb3-45bb-a4ff-4ddf4980a36b

## Quick Start

> **Using Claude Desktop `Quick Write` too?** Quick Write defaults to **Right Command** (macOS) / **Right Ctrl** (Windows), matching our defaults on MacBook (`RCommand`) and native Windows / WSL 2 (`RControl`). To run both side by side with zero conflict, change the hotkey in either tool—or set `scope = "coding"` under `[hotkey]` in `~/.agent-voice-input/config.toml` (native Windows config root: `%LOCALAPPDATA%\agent-voice-input\`) so `agent-voice-input` triggers only in terminals and code editors / IDEs.

### Option A: Let Your Coding Agent Set It Up (Recommended)

Paste this into **Antigravity (`agy`)**, **Codex**, **Claude Code**, or **Cursor**:

```text
Read and follow https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md to install and configure agent-voice-input on my machine (check uv and ffmpeg as needed).
Confirm my Stage 1 ASR provider and Stage 2 refinement quota source separately—ask whether I have a ChatGPT subscription (`agent-voice-input auth login`) or an Antigravity (agy) subscription (`--refiner agy`) to reuse—then walk me through a first test and report which refiner provider actually ran and whether it fell back to the raw ASR draft.
```

### Option B: Manual Setup

**1. Install** *(isolates Python `>= 3.10` via `uv`, PEP 668 safe; no `sudo` / UAC, no shell rc or system PATH edits)*:

```bash
# macOS / Linux / WSL 2
(tmp=$(mktemp) && trap 'rm -f "$tmp"' EXIT && curl -fsSL https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.sh -o "$tmp" && sh "$tmp")
```

```powershell
# Native Windows (PowerShell 5.1+, zero UAC; supports -Json, -NoService, -SourceDir, -Version)
& { $ErrorActionPreference='Stop'; $f=Join-Path ([IO.Path]::GetTempPath()) ("avi-install-"+[Guid]::NewGuid().ToString("N")+".ps1"); try { irm https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.ps1 -OutFile $f; powershell -NoProfile -ExecutionPolicy Bypass -File $f } finally { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue } }
```

Already have `uv`? Run `uv tool install --python '>=3.10' agent-voice-input`. Missing host tools (`ffmpeg`, etc.) are detected with exact install commands.

<details>
<summary>Host dependencies &amp; source-checkout install (no third-party Python runtime deps)</summary>

- **macOS**: `brew install ffmpeg` and `xcode-select --install`
- **Windows (Native, no WSL 2 required 🧪)**: built-in Windows PowerShell 5.1 + native WASAPI mic (`ffmpeg` is optional for MP3 compression/archiving; zero-UAC autostart via `agent-voice-input install-service`)
- **Windows (WSL 2)**: `sudo apt update && sudo apt install -y ffmpeg`
- **Ubuntu (Wayland)**: `sudo apt install -y ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin`
- **Ubuntu (X11)**: `sudo apt install -y ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin`
- **Run from source** *(Python `>= 3.10`)*: `git clone https://github.com/xiaohuaxi/agent-voice-input.git && mkdir -p ~/.local/bin && ln -s "$PWD/agent-voice-input/bin/agent-voice-input" ~/.local/bin/agent-voice-input`

</details>

**2. Initialize, add 1 ASR key & start** *(remove `#` when editing `.env`)*:

```bash
# macOS / Linux / WSL 2
# 1) Init config (AGY subscribers: pass `--refiner agy`)
agent-voice-input init                   # or: agent-voice-input init --refiner agy
# 2) Uncomment 1 Stage 1 ASR key in ~/.agent-voice-input/.env
#    China: DASHSCOPE_API_KEY (Alibaba DashScope / Bailian) or DEEPSEEK_API_KEY | Global: OPENROUTER_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY
# 3) Optional: ChatGPT subscribers can sign in via official OpenAI OAuth (auto-selected once signed in; hot-reloads without restart)
agent-voice-input auth login
# 4) Verify live connectivity & start daemon (compiles native shim on first run)
agent-voice-input doctor --ping && agent-voice-input start
```

```powershell
# Native Windows (PowerShell 5.1+ — run commands on separate lines and check $LASTEXITCODE)
agent-voice-input init                   # or: agent-voice-input init --refiner agy
# Uncomment 1 Stage 1 ASR key in %LOCALAPPDATA%\agent-voice-input\.env
# Optional (ChatGPT subscribers): runs local browser loopback login on this machine
agent-voice-input auth login
agent-voice-input doctor --ping
if ($LASTEXITCODE -eq 0) { agent-voice-input start }
```

> Have a **ChatGPT** or **Antigravity (`agy`)** subscription? Across macOS, Linux, WSL 2, and native Windows, run `agent-voice-input auth login` to sign in with ChatGPT via official OpenAI OAuth (recommended — faster direct `https://api.openai.com/v1/responses`, stored in private `~/.agent-voice-input/auth/chatgpt.json` on macOS/Linux/WSL 2 or `%LOCALAPPDATA%\agent-voice-input\auth\chatgpt.json` on native Windows without reading `~/.codex/auth.json`, auto-selected first under `auto`). Default `auto` also detects an existing local **Codex CLI** ChatGPT login via `codex app-server` with zero extra login (including safe native `.exe`, npm `cmd-shim` unwrapping, and automatic fallback to Microsoft Store ChatGPT / Codex desktop bundled `codex.exe` (`OpenAI.Codex_2p2nqsd0c76g0`) on native Windows when no standalone `codex` CLI is in `PATH`, hot-switching cleanly if you run `auth login` later), and **Antigravity (`agy`)** subscribers can run `init --refiner agy` (or set `[refiner] provider = "agy"` / ask your coding agent to switch it) so you only pay for Stage 1 ASR.

- **macOS**: Run `start` in a **local GUI terminal** (e.g., Ghostty, `Terminal.app` — never SSH or `launchd`) and grant Microphone (+ Automation/Accessibility as prompted). Tap `<= 0.5s` to start/stop; hold `0.8s` to cancel.
- **Windows (Native 🧪 / WSL 2)**: On native Windows, run `start` (or register zero-UAC login autostart via `install-service`); on WSL 2, run `start` in a local WSL 2 tab. Both provide global **Right Ctrl** across Windows (tap to start/stop; hold `0.8s` to cancel).
- **Ubuntu (GNOME / KDE Plasma)**: Run `agent-voice-input hotkey setup` (or `init --setup-hotkey`) to register `F9` / `Shift+F9` + optional `tmux` `Alt+V`, and run `start` in a **local desktop terminal**.

## Refinement Cost & Supported Models

**Two-stage (default) vs. single-hop**: Two-stage pairs a low-cost Stage 1 speech-to-text model with a Stage 2 context-aware LLM refiner (recommended for daily bilingual/technical dictation: combines dedicated ASR with ChatGPT/AGY subscriptions, keeps a Stage 1 draft fallback, and reuses stable long-session context). Single-hop sends audio and context to one multimodal model in a single call.

![agent-voice-input architecture: local audio capture, VAD silence trimming, and session/repo/SSH context routing feed either two-stage ASR plus Stage 2 ChatGPT/AGY subscription or API refiner, or single-hop multimodal models](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/architecture-en.png)

| Stage | Built-in Providers, Default Models & Billing / Auth |
| :--- | :--- |
| **Stage 1 · ASR**<br>*Recommended* | **`openrouter`** (`microsoft/mai-transcribe-2.5`, up to 1,000 `keyterms`, 32 kbps MP3 upload, 300s chunking, ~$0.10/hr submitted audio · [Keys](https://openrouter.ai/keys)), **`dashscope`** (`qwen3-asr-flash`, 150 hotwords, fast CN / mixed CN–EN fallback · [Alibaba DashScope / Bailian](https://bailian.console.aliyun.com/)), **`doubao`** (`bigmodel`), **`openai`** (`gpt-transcribe`), **`deepseek`** (`deepseek-asr`) — *1 ASR API key (`auto`-detected)* |
| **Stage 1 · ASR**<br>*Single-Hop & More* | **`codex-cli`** (`gpt-6.3-astra`, zero-API-key single-hop via local `codex app-server` ChatGPT subscription; conservatively auto-selected only when no ASR keys / OAuth / other Refiner are configured — reused-cache estimate ~13% ProLite / ~60%+ Plus weekly at 1h/day; for Plus or heavy dictation prefer a dedicated low-cost ASR such as `openrouter` `microsoft/mai-transcribe-2.5`), **`agy`** (`gemini-helium` 🧪, **explicit opt-in** via `init --asr agy` or `[asr] provider = "agy"`, requires `agy >= 1.6.7`, fast zero-API-key native audio single-hop fallback — completes even long clips in seconds, though long-form accuracy lags two-stage and pure silence may hallucinate; two-stage still recommended for heavy long-form dictation), **`gemini`** (`gemini-3.7-flash`, native single-hop; also DashScope `qwen3.8-omni-flash`, OpenAI `gpt-audio-1.5` / `gpt-audio-mini`), **`groq`** (`whisper-large-v3-turbo` 🧪), **`siliconflow`** (`FunAudioLLM/SenseVoiceSmall` 🧪), **`openai-compatible`** (`gpt-4o-mini-transcribe` + `base_url` 🧪) — *vendor key (none for `codex-cli`, `agy`, or loopback)* |
| **Stage 2 · Refiner**<br>*ChatGPT Subscription* | **`chatgpt`** *(alias `codex`)* (`gpt-6.1-terra`, default `effort = "low"`) — *recommended official Sign in with ChatGPT OAuth (`agent-voice-input auth login`) over `https://api.openai.com/v1/responses`, auto-selected **first** under `auto`*; or **`codex-cli`** (`gpt-6.1-terra`, default `effort = "low"`) — *zero-extra-login local `codex app-server` (ChatGPT subscription only), auto-detected second under `auto`; zero extra refiner API cost; optional turn-scoped `[refiner] fast = true` (off by default, never edits `~/.codex/config.toml`)* |
| **Stage 2 · Refiner**<br>*AGY Subscription* | **`agy`** (`gemini-4-hydrogen`; optional `gemini-helium`) — ***explicit opt-in** via `init --refiner agy` or `[refiner] provider = "agy"` (`agy >= 1.6.7`, isolated per-instance storage); reuses local Antigravity subscription at zero extra refiner API cost* |
| **Stage 2 · Refiner**<br>*API Models* | **`openrouter`** (`google/gemini-3.8-flash`), **`openai`** (`gpt-6.1-terra`), **`gemini`** (`gemini-3.7-flash`), **`deepseek`** (`deepseek-flash`), **`dashscope`** (`qwen3.8-flash`), **`volcengine`** (`doubao-seed-2-0-mini-260428`), **`groq`** (`llama-3.3-70b-versatile` 🧪), **`siliconflow`** (`Qwen/Qwen2.5-7B-Instruct` 🧪), **`openai-compatible`** (🧪), or **`off`** — *1 key covers both stages on `openrouter` / `openai` / `deepseek` / `dashscope`* |

Full **13 built-in providers** (plus `off`), `auto` routing priority, prefix caching, and `config.toml` recipes: [Providers & Models Guide](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.md).

## Why Not Built-In Voice, or a Free IME + Agent Hook?

Boundary comparison across common coding voice workflows *(verified 2026-12)*:

| Capability | Claude Quick Write | Claude Code `/voice` | `agent-voice-input` |
| :--- | :--- | :--- | :--- |
| **Terminals & Remote SSH** | Blocks all terminals; multiline in code editors falls back to a copy button ([Claude Help](https://support.claude.com/en/articles/18981055-use-quick-write-in-claude-desktop)) | Works in local Claude Code CLI; no SSH support and does not cover other terminals or agents | Covers Ghostty, `tmux`, iTerm2, WSL 2, remote SSH hosts, and multiple coding agents |
| **Dictation Length** | Auto-stops at 2 minutes per recording | Single-turn dictation | Built-in VAD silence trimming; default up to 10 minutes (configurable or unlimited) |
| **Coding Context** | App type and optional current window / selected text | Leans toward verbatim transcription | Injects active session dialogue, `git status`, and workspace filenames; rewrites mid-sentence corrections |
| **Custom Vocabulary** | Manual static list; up to 30 terms sent per request | No cross-tool shared glossary | Dynamic project & personal glossary (2,000-entry local cap; up to 1,000 `keyterms` on OpenRouter `MAI-Transcribe-2.5`, 150 on DashScope), maintainable with your agent |
| **Review Before Send** | Pastes into the input box for manual review | Inserts into the local CLI prompt for review | Pastes back uniformly across terminals, IDEs, and SSH for manual review—never auto-presses Enter |

**Built-in agent voice (as of late 2026)**: **Codex**, **Antigravity**, and **Claude Code** ship built-in voice for single-tool input, but dictation leans toward verbatim transcription or word-level hints rather than rewriting mid-sentence self-corrections against live repo context—with separate shortcuts, no shared glossary, and mic isolation over SSH or WSL 2.

**Free voice IME + Agent Skill / Hook** hits three structural limits:
- **Review in place before hitting Enter—across every app**: `agent-voice-input` pastes refined text back into your input box and **never auto-presses Enter**, uniformly across terminals, IDEs, browsers, and SSH hosts. Submit hooks act inside individual agents *after* submission (Antigravity has no `UserPromptSubmit` hook; Codex and Claude Code cannot replace the submitted message in place).
- **Repo terminology flows through both stages**: Generic voice IMEs don't read active repo symbols or share mishearing aliases across agents. Hotword-capable ASR models receive project terms in Stage 1 (e.g., default OpenRouter `MAI-Transcribe-2.5` supports up to 1,000 `keyterms`, and DashScope / Bailian up to 150 terms), while providers like DeepSeek apply your glossary in Stage 2 refinement.
- **Low marginal cost**: Stage 2 reuses your ChatGPT (official OpenAI OAuth) or Antigravity (`agy`) subscription, while local VAD trims long pauses before Stage 1 billing (e.g., OpenRouter's `mai-transcribe-2.5` is ~$0.10/hr of submitted audio).

Full comparison—including local open-source ASR (Whisper / Qwen3-ASR) and commercial dictation apps (Typeless / Wispr Flow / Superwhisper): [Why `agent-voice-input`?](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.md).

## Platform & Terminal Compatibility

✅ Hardware-verified on real devices · 🧪 CI or code-supported, awaiting more real-device feedback

| Platform | Hotkey & HUD | Verified Delivery & Scope |
| :--- | :--- | :--- |
| ✅ **macOS**<br>*(Apple Silicon & Intel)* | **Right Command** (`RCommand`, MacBook) / **Right Ctrl** (`RControl`, desktop) · Retina capsule HUD | Zero-clipboard injection in **Ghostty** & **`tmux`** (plus opt-in `[delivery].deferred_paste_timeout_sec` deferred auto-paste on return for **Ghostty**, **`tmux`**, and session-bound **Grok Bot** via 2.5s guarded clipboard restore—without brittle Electron AX focus-control enforcement), auto-paste with clipboard restore elsewhere; CLI agents (**Codex CLI**, **`agy`**, **Claude Code**) + **macOS desktop read-only session binding** (**Antigravity Desktop**, **ChatGPT / Codex Desktop**, **Claude Desktop** Code & Cowork, **Grok Bot**) |
| ✅ **Windows**<br>*(WSL 2)* | Global **Right Ctrl** (`RControl`) across Windows · Native HiDPI capsule HUD | Run daemon in WSL 2 to dictate globally into **Windows Terminal** and any Windows GUI app *(native WASAPI mic)*; Windows desktop **Codex / Claude** provide refined paste & window-locked anti-crosstalk *(no local session binding; WSL 2 Antigravity scans WSL paths only, 🧪)* |
| 🧪 **Windows**<br>*(Native)* | Global **Right Ctrl** (`RControl`) · Native HiDPI capsule HUD · Zero-UAC `HKCU\...\Run` autostart | Runs directly on Windows 10/11 without WSL 2 *(native WASAPI mic, reverse-TCP shim, `%LOCALAPPDATA%\agent-voice-input`)* with Windows Terminal / PowerShell / desktop IDE & Agent read-only session routing (`agent-voice-input integrate` recommended for terminal hooks) and full Stage 2 refinement: API keys, official ChatGPT OAuth, and local **`codex-cli`** / **`agy`** subscriptions *(safe `.exe`, npm `cmd-shim` unwrapping, Microsoft Store ChatGPT / Codex desktop bundled `codex.exe` fallback, BatBadBut protection, Win32 Job Object process trees & fail-closed tool interception)* |
| 🧪 **Ubuntu Desktop**<br>*(22.04 / 24.04 CI; 26.04 forward-compatible)* | **GNOME** & **KDE Plasma 5 / 6** *(Wayland & X11)*: no-root **`F9`** / **`Shift+F9`** + **`🔴`** desktop notifications | Bound **`tmux`** pane (`Alt+V`) gets exact repo context & zero-clipboard direct paste on Wayland & X11; X11 `F9` auto-pastes with clipboard restore; Wayland `F9` copies via `wl-copy` |

> **Boundaries**: **WSL 1** is not supported. Native Windows (full M0–M3 feature set: general dictation, Windows desktop/terminal session routing, and API / ChatGPT OAuth / local `codex-cli` & `agy` refinement) is CI-verified on `windows-latest` and awaiting broader real-hardware feedback. Ubuntu `22.04 / 24.04 LTS` is headless CI-verified (`26.04 LTS` forward-compatible, Plasma 6 unit-tested).

<details>
<summary>More supported terminals, SSH clients &amp; desktop IDEs (🧪)</summary>

- **macOS Terminals**: `Terminal.app` & `iTerm2` (`tty` tab matching & zero-prompt iTerm2 Automation), plus `WezTerm`, `Kitty`, `Alacritty`, `Warp`, `Hyper`, `Rio`, `Tabby` (process-tree / title routing)
- **Linux Terminals**: `GNOME Terminal`, `Ptyxis / Console`, `Konsole`, `Ghostty`, `Kitty`, `Alacritty`, `WezTerm`, `Foot`, `xterm` — headless CI verified on Ubuntu 22.04 / 24.04 across GNOME & KDE Plasma *(zero-clipboard direct paste applies to bound `tmux` panes)*
- **Windows Terminals & SSH Clients**: `WezTerm`, `Alacritty`, `Ghostty`, `Tabby`, `Hyper`, `Rio`, `Warp`, `Mintty`, `PuTTY`, `KiTTY`, `MobaXterm`, `Xshell`, `WindTerm`, `SecureCRT`, `Termius`, `Electerm`
- **Desktop IDEs & Other Apps**: `VS Code`, `Cursor`, `Windsurf`, `Zed`, `JetBrains`, `Xcode`, `Sublime Text` *(workspace `git status` & filenames; browsers, IM & notes work out of the box in `general` mode, with `[refiner.general_history]` enabled by default—rolling 40K-char recent dictation context in `global` or per-`app` scope sent to Stage 2 refiners plus `codex-cli` and `agy` native audio single-hop on cold thread start, while other single-hop ASR channels such as Gemini never receive personal history; persisting via `persist = "always"` (default) to gitignored `0600` `~/.agent-voice-input/general/history.json`, or configurable to `enabled = false` / `persist = "off"`)*

Tried a 🧪 terminal or Linux desktop on real hardware? [Open an Issue or PR](https://github.com/xiaohuaxi/agent-voice-input/issues) to flip it to ✅. Full matrix: [User Guide & Compatibility Matrix](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md).

</details>

## Privacy & Security

- **No Author Servers, No Phone-Home**: Audio capture, silence trimming, and context selection run locally, then connect straight to your configured model/subscription provider with no analytics or phone-home reporting (Apache-2.0 open source).
- **Audio & Transcript Archiving Off by Default; Bounded Local `general` History On by Default**: Logs, `status`, and `diag.jsonl` redact secrets and never write speech text, context, or hotwords. `[archive]` (`save_transcripts` / `save_audio`) stays **off by default**, and only voiced clips that fail or are cancelled mid-pipeline stash briefly in `failed/` (`0600`, 24h recovery window, max 10) for `retry` (clips cancelled while recording are discarded immediately); the running daemon also keeps a pure in-memory 5-slot `copy-last` ring buffer (`256 KiB`/entry cap, whole-entry secret filtering, cleared on exit, never written to disk) to recover missed simulated pastes. In non-coding (`general`) apps, `[refiner.general_history]` (rolling 40K-char recent dictation context) is **enabled by default** (`persist = "always"`): stored locally only at `~/.agent-voice-input/general/history.json` (`0700`/`0600`, gitignored, receiver-fingerprint isolated, never uploaded to any author server—attached only to your configured Stage 2 refiner, or on fresh `:audio` thread start for `codex-cli` / `agy` native audio single-hop, while other single-hop ASR providers such as Gemini never receive personal history), with whole-entry `redact_secrets` blocking secret-bearing entries before storage (and secret-bearing `codex-cli` / `agy` audio outputs immediately evicting and closing/unsubscribing the `:audio` thread); disable completely in one line with `enabled = false` or keep memory-only with `persist = "off"`.
- **Least-Privilege Context Reads**: In supported coding surfaces, reads focused window metadata, relevant dialogue snippets, read-only `git status`, and workspace filenames—never VS Code/Cursor `state.vscdb` or browser/chat message DOMs (Claude Desktop reads only the top-level route URL/title). Remote SSH context runs **only for whitelisted hosts** using your existing SSH auth with zero remote credentials stored.
- **Isolated `agy` Temp Storage**: When `[refiner] provider = "agy"` or `[asr] provider = "agy"` (`agy >= 1.6.7`) is enabled, each instance runs in a private temporary `<id>` directory (`0700` / protected NTFS DACL) guarded by a sibling `<id>.lock` instance lock and isolated from `~/.gemini/config/{settings,hooks,mcp_config}.json`. Retired sessions are hot-cleaned while active; under `[asr] provider = "agy"`, any transient per-turn audio files written by `agy` under `brain/<sid>/.user_uploaded/` (strictly separate from `[archive]`) are deleted without following symlinks immediately after each audio turn (retiring the worker and cold-cleaning on any cleanup failure). On worker exit, cold cleanup wipes sessions and caches inside `<iso_app>` while retaining the directory for reuse; full removal of `<id>` and its sibling `<id>.lock` happens on instance close once worker exit is confirmed (if worker shutdown cannot be confirmed, the lock is detached and the directory is preserved for later orphan cleanup). Existing `~/.gemini/antigravity-cli/` data is never auto-deleted (upgraders can preview legacy `avi-refiner` sessions via `agy conversations clean --agent avi-refiner --dry-run` and re-run without `--dry-run` to clean them manually).

## Daily CLI Cheatsheet & Docs

> **Missed a paste or pasted old clipboard text?** Run `agent-voice-input copy-last` to copy your latest completed dictation back to the clipboard immediately (`copy-last --list` to check the last 5 in-memory deliveries, `copy-last 2` for an earlier one, or `copy-last --print` to print to stdout; cleared on daemon restart—enable `[archive]` in `config.toml` for permanent history). If ASR or delivery failed/cancelled mid-pipeline, run `agent-voice-input retry --list`.

```bash
agent-voice-input init [--asr P] [--refiner P] [--hotkey K]          # Init ~/.agent-voice-input/
agent-voice-input auth login|status|logout [--profile P]             # Sign in with ChatGPT OAuth
agent-voice-input hotkey setup|status|remove                         # Linux GNOME/KDE shortcuts
agent-voice-input start | restart [--force] | stop                   # Manage background daemon
agent-voice-input status [--history N] [--json]                      # Health, pipeline & hotwords
agent-voice-input doctor [--ping [--no-infer]] [--remote] [--json]   # Check audio, shim, keys & probe
agent-voice-input diagnose [--last N] [--hours H] [--json]           # Latency p50, cache & log tail
agent-voice-input copy-last [N] [--list | --print]                   # Recover last 5 completed deliveries from RAM (never written to disk)
agent-voice-input retry --list                                       # Stashed clips (default copies to clipboard; --paste / retry 1 --dry-run)
agent-voice-input hotwords list|check|add|remove|path                # Manage personal.txt glossary
agent-voice-input once --duration 4 --dry-run                        # Test pipeline without pasting
agent-voice-input transcribe --json                                  # Stateless programmatic JSON transcription from stdin
agent-voice-input integrate [--status] [--dry-run] [--json]          # Optional multi-window hooks
agent-voice-input install-service|uninstall-service|service-status   # Native Windows zero-UAC autostart
agent-voice-input key-test                                           # Inspect raw key scancodes
```

<details>
<summary>Programmatic transcription contract (<code>transcribe --json</code> &amp; Python API)</summary>

- **CLI flags**: Accepts only `--config` (and `--json`); explicitly rejects other top-level override flags (`--asr`, `--refiner`, `--hotkey`, etc.) with `error_code="invalid_request"` and exit code `2` before reading stdin, decoding, or making any network calls.
- **Minimal stdin request & stdout single-line JSON response**:
  ```json
  {"schema_version":1,"request_id":"req-1","audio_format":"webm_opus","audio_base64":"<raw-base64>","refine":false,"hotwords":["Kubernetes"],"context":"Optional Stage 2 hint","timeout_ms":15000}
  ```
  ```json
  {"schema_version":1,"request_id":"req-1","ok":true,"text":"...","raw_text":"...","refined":false,"provider":"dashscope","model":"qwen3-asr-flash","refiner_provider":"","refiner_model":"","refine_fallback":false,"refine_error":null,"skipped_reason":null,"audio_duration_ms":1200,"latency_ms":420,"timings_ms":{"decode":8,"gate":2,"asr":410,"refine":0},"error_code":null,"error_message":""}
  ```
- **Optional `asr` override, formats & limits**: Optional `"asr":{"provider":"<name>","model":"<id>"}` (both non-empty strings; single-hop multimodal ASR is unsupported and returns `unsupported_asr_mode`). Supports `wav`, `webm_opus`, `mp4_aac`, `ogg_opus`, `mp3` (for `mp4_aac`, if pipe decoding fails or yields empty PCM, retries via a private seekable temporary file); max `6 MiB` stdin JSON, `4 MiB` decoded audio, `60 s` duration, `500` chars `context`, `1000` `hotwords`, `64` chars `request_id`, `1000..60000 ms` `timeout_ms`.
- **Python API**:
  ```python
  from agent_voice_input.transcribe import transcribe_audio
  res = transcribe_audio(audio_bytes, "webm_opus", refine=False, hotwords=["Kubernetes"])
  ```
- **Exit codes**: `0` (`ok=true`), `1` (runtime error, timeout, or cancellation), `2` (invalid request / unsupported format / decode failure / too long), `3` (gated clip: `skipped_reason` = `too_short` | `silence` | `steady_noise`).
- **Refinement fallback & `context` scope**: When `refine=true`, Stage 2 errors/timeouts return `ok=true`, `refine_fallback=true`, `refine_error`, and preserve Stage 1 `raw_text` (external cancellation always returns `ok=false`, `error_code="cancelled"`, exit `1`). `context` is read-only spelling guidance sent **only to Stage 2 refinement** (never to Stage 1 ASR; dropped when `refine=false`).

</details>

- **Hotwords & upgrade/uninstall**: Edit `~/.agent-voice-input/hotwords/personal.txt` (`%LOCALAPPDATA%\agent-voice-input\hotwords\personal.txt` on native Windows, via `hotwords add Term --pin --alias ...`, or by voice to add/remove terms & aliases or update casing in place during Stage 2 text refinement when `[hotwords] inline_commands = true` — inactive under default single-hop multimodal (unless `refiner.force_on_single_hop = true` on non-`codex-cli` channels) or `refiner.provider = "off"`, see [Voice Commands](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md#managing-hotwords-by-voice-inline-voice-commands)) for instant hot-reload (pinned `!` and `# keep` entries remain protected from voice whole-term deletion — individual aliases and casing updates stay allowed — and `suppress.txt` blocks re-adding rejected terms). Upgrade: `uv tool upgrade agent-voice-input && agent-voice-input restart` (PowerShell 5.1: run `uv tool upgrade agent-voice-input`, then `if ($LASTEXITCODE -eq 0) { agent-voice-input restart }`). Uninstall *(keeps config & hotwords)*: `agent-voice-input stop && uv tool uninstall agent-voice-input` on macOS/Linux/WSL 2, or run `uninstall.ps1` (stops daemon, removes `HKCU\...\Run` autostart, and uninstalls package; pass `-Purge` to delete default AVI data directories — custom `AGENT_VOICE_INPUT_HOME` paths must be removed manually) on native Windows — full cleanup in the [User Guide](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md#auto-start-upgrade-uninstall--file-locations).

<details>
<summary>Optional: Terminal auto-start snippet (<code>~/.zshrc</code> or <code>~/.bashrc</code>)</summary>

Verify manual `doctor --ping && start` first (never use macOS `launchd`); skips SSH, `$TMUX`, and IDE terminals:

```bash
if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
  case "${TERM_PROGRAM:-}" in vscode|cursor|Cursor|windsurf|Windsurf|zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;; *) command -v agent-voice-input >/dev/null 2>&1 && (agent-voice-input start >/dev/null 2>&1 &) ;; esac
fi
```

</details>

- **Guides**: [Why `agent-voice-input`?](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.md) · [AI Agent Setup](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md) · [Providers & Models](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.md) · [User Guide & FAQ](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md) · [Multi-Window Hooks](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.md) · [Remote SSH](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.md#6-ssh-remote-linux-hosts-zero-install--optional-title-hook)
- **Architecture**: [Overview](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture.md) · [Daemon & Pipeline](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/daemon-and-pipeline.md) · [Platform Bridges](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/platform-bridges.md) · [Context Routing](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/context-routing.md) · [Refiner & Caching](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/refiner-and-caching.md) · [Hotwords & AI Review](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/hotwords.md)
- **Templates & Info**: [`config.example.toml`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.toml) · [`config.example.env`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.env) · [`install.sh`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/install.sh) · [`install.ps1`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/install.ps1) · [`uninstall.ps1`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/uninstall.ps1) · [SECURITY.md](https://github.com/xiaohuaxi/agent-voice-input/blob/main/SECURITY.md) · [Apache-2.0](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE) · Tests: `PYTHONPATH=src python3 -m unittest discover -s tests -v`
- **Acknowledgments**: Early exploration was inspired by [`Einstellung/voice-asr`](https://github.com/Einstellung/voice-asr) (`Qwen3-ASR` terminology context, silence gating, and loudness normalization).
