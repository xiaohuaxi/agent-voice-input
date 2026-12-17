**English** | [简体中文](https://github.com/xiaohuaxi/agent-voice-input/blob/main/README.zh-CN.md)

# agent-voice-input

[![PyPI version](https://img.shields.io/pypi/v/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![Python 3.10+](https://img.shields.io/pypi/pyversions/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![CI](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml/badge.svg)](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml) [![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE)

**Session-aware voice input for coding agents—grounded in your live dialogue, repo, and SSH hosts.**  
A lightweight local background service (not an IME) for **macOS**, **Windows (WSL 2)**, and **Ubuntu desktop (GNOME & KDE Plasma)**. Built for **Codex**, **Antigravity (`agy`)**, and **Claude Code** (CLI + macOS desktop apps), while working out of the box in IDEs, remote SSH hosts, and everyday apps.

![agent-voice-input example: turns rambling speech like "In oath pie, change login timeout—wait no, refresh token expiry to 7 days and add unit tests" into a clean prompt referencing auth.py and refresh_token using live repo context, with Stage 2 AI refinement reusing ChatGPT (OpenAI OAuth / codex-cli) or Antigravity (agy) subscriptions at zero extra refiner API cost](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/hero-en.png)

- **Grounded in live sessions & repos**: Injects active dialogue, `git status`, and workspace filenames from **Codex**, **Antigravity (`agy`)**, and **Claude Code** (CLI + macOS desktop apps), with repo-aware cold start and zero-install remote SSH awareness so paths and symbols land accurately.
- **Separate ASR & refinement—reuse your ChatGPT or Antigravity (`agy`) subscription**: Stage 1 speech recognition needs only a low-cost ASR key (e.g., Alibaba DashScope / Bailian, DeepSeek, or OpenRouter). Stage 2 AI refinement reuses your **ChatGPT** subscription via official Sign in with ChatGPT (`agent-voice-input auth login`) or your local **Antigravity (`agy`)** subscription at zero extra refiner API cost—or runs both stages on one API key with stable long-session context reuse.
- **Rambling speech in, reviewable prompt out**: Pause, backtrack mid-sentence, or mix Chinese and English identifiers; speech is rewritten into clear written instructions and pasted back for review—**never auto-sent**.
- **Pause-to-think VAD silence trimming**: Built-in pure-stdlib VAD trims dead air and compresses long thinking pauses before ASR (default up to 10 min, configurable or unlimited), cutting latency and billed audio duration.
- **Evolving personal & project hotword glossary**: Pin domain terms and mishearing aliases in `personal.txt`, and optionally let your coding agent review past records to keep terminology sharp across ASR and refinement.
- **Local capture, zero-install SSH, zero telemetry**: Audio capture, silence trimming, and context selection run locally and connect straight to your chosen model/subscription provider—no author servers, zero telemetry, no remote mic forwarding over SSH (remote hosts need only Python `>= 3.10`), and no third-party Python runtime dependencies.

## Demo

Real terminal recording in **Antigravity (`agy`)** (26s, turn sound on): a natural spoken request with a mid-sentence correction, refined with live session context into an exact prompt referencing `audio_proc.py`, `keep_before_samples`, and `min_pause_samples`.

https://github.com/user-attachments/assets/7c8babf8-1fb3-45bb-a4ff-4ddf4980a36b

## Quick Start

### Option A: Let Your Coding Agent Set It Up (Recommended)

Paste this into **Antigravity (`agy`)**, **Codex**, **Claude Code**, or **Cursor**:

```text
Read and follow https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md to install and configure agent-voice-input on my machine (check uv and ffmpeg as needed).
Confirm my Stage 1 ASR provider and Stage 2 refinement quota source separately—ask whether I have a ChatGPT subscription (`agent-voice-input auth login`) or an Antigravity (agy) subscription (`--refiner agy`) to reuse—then walk me through a first test and report which refiner provider actually ran and whether it fell back to the raw ASR draft.
```

### Option B: Manual Setup

**1. Install** *(isolates Python `>= 3.10` via `uv`, PEP 668 safe; no `sudo`, no shell rc edits)*:

```bash
(tmp=$(mktemp) && trap 'rm -f "$tmp"' EXIT && curl -fsSL https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.sh -o "$tmp" && sh "$tmp")
```

Already have `uv`? Run `uv tool install --python '>=3.10' agent-voice-input`. Missing host tools (`ffmpeg`, etc.) are detected with exact install commands.

<details>
<summary>Host dependencies &amp; source-checkout install (no third-party Python runtime deps)</summary>

- **macOS**: `brew install ffmpeg` and `xcode-select --install`
- **Windows (WSL 2)**: `sudo apt update && sudo apt install -y ffmpeg`
- **Ubuntu (Wayland)**: `sudo apt install -y ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin`
- **Ubuntu (X11)**: `sudo apt install -y ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin`
- **Run from source** *(Python `>= 3.10`)*: `git clone https://github.com/xiaohuaxi/agent-voice-input.git && mkdir -p ~/.local/bin && ln -s "$PWD/agent-voice-input/bin/agent-voice-input" ~/.local/bin/agent-voice-input`

</details>

**2. Initialize, add 1 ASR key & start** *(remove `#` when editing `.env`)*:

```bash
# 1) Init config (AGY subscribers: pass `--refiner agy`)
agent-voice-input init                   # or: agent-voice-input init --refiner agy
# 2) Uncomment 1 Stage 1 ASR key in ~/.agent-voice-input/.env
#    China: DASHSCOPE_API_KEY (Alibaba DashScope / Bailian) or DEEPSEEK_API_KEY | Global: OPENROUTER_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY
# 3) Optional: ChatGPT subscribers can sign in via official OpenAI OAuth (auto-selected once signed in; hot-reloads without restart)
agent-voice-input auth login
# 4) Verify live connectivity & start daemon (compiles native shim on first run)
agent-voice-input doctor --ping && agent-voice-input start
```

> Have a **ChatGPT** or **Antigravity (`agy`)** subscription? Run `agent-voice-input auth login` to sign in with ChatGPT via official OpenAI OAuth (recommended — faster direct `https://api.openai.com/v1/responses`, stored in `0600` `~/.agent-voice-input/auth/chatgpt.json` without reading `~/.codex/auth.json`, auto-selected first under `auto`). Already signed into local **Codex CLI** with ChatGPT? Default `auto` also detects `codex-cli` out of the box via local `codex app-server` with zero extra login (and hot-switches cleanly if you run `auth login` later). For **Antigravity (`agy`)**, run `init --refiner agy` above (or set `[refiner] provider = "agy"` / ask your coding agent to switch it) so you only pay for Stage 1 ASR.

- **macOS**: Run `start` in a **local GUI terminal** (e.g., Ghostty, `Terminal.app` — never SSH or `launchd`) and grant Microphone (+ Automation/Accessibility as prompted). Tap `<= 0.5s` to start/stop; hold `0.8s` to cancel.
- **Windows (WSL 2)**: Run `start` in a local WSL 2 tab for global **Right Ctrl** across Windows (tap to start/stop; hold `0.8s` to cancel).
- **Ubuntu (GNOME / KDE Plasma)**: Run `agent-voice-input hotkey setup` (or `init --setup-hotkey`) to register `F9` / `Shift+F9` + optional `tmux` `Alt+V`, and run `start` in a **local desktop terminal**.

## Refinement Cost & Supported Models

**Two-stage (default) vs. single-hop**: Two-stage pairs a low-cost Stage 1 speech-to-text model with a Stage 2 context-aware LLM refiner (recommended for daily bilingual/technical dictation: combines dedicated ASR with ChatGPT/AGY subscriptions, keeps a Stage 1 draft fallback, and reuses stable long-session context). Single-hop sends audio and context to one multimodal model in a single call.

![agent-voice-input architecture: local audio capture, VAD silence trimming, and session/repo/SSH context routing feed either two-stage ASR plus Stage 2 ChatGPT/AGY subscription or API refiner, or single-hop multimodal models](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/architecture-en.png)

| Stage | Built-in Providers, Default Models & Billing / Auth |
| :--- | :--- |
| **Stage 1 · ASR**<br>*Recommended* | **`openrouter`** (`microsoft/mai-transcribe-2.5`, up to 1,000 `keyterms`, 64 kbps MP3 upload, ~$0.10/hr submitted audio · [Keys](https://openrouter.ai/keys)), **`dashscope`** (`qwen3-asr-flash`, 150 hotwords, fast CN / mixed CN–EN fallback · [Alibaba DashScope / Bailian](https://bailian.console.aliyun.com/)), **`doubao`** (`bigmodel`), **`openai`** (`gpt-transcribe`), **`deepseek`** (`deepseek-asr`) — *1 ASR API key (`auto`-detected)* |
| **Stage 1 · ASR**<br>*Single-Hop & More* | **`gemini`** (`gemini-3.7-flash`, native single-hop; also DashScope `qwen3.8-omni-flash`, OpenAI `gpt-audio-1.5` / `gpt-audio-mini`), **`groq`** (`whisper-large-v3-turbo` 🧪), **`siliconflow`** (`FunAudioLLM/SenseVoiceSmall` 🧪), **`openai-compatible`** (`gpt-4o-mini-transcribe` + `base_url` 🧪) — *vendor key (none for loopback)* |
| **Stage 2 · Refiner**<br>*ChatGPT Subscription* | **`chatgpt`** *(alias `codex`)* (`gpt-6.1-terra`, default `effort = "low"`) — *recommended official Sign in with ChatGPT OAuth (`agent-voice-input auth login`) over `https://api.openai.com/v1/responses`, auto-selected **first** under `auto`*; or **`codex-cli`** (`gpt-6.1-terra`, default `effort = "low"`) — *zero-extra-login local `codex app-server` (ChatGPT subscription only), auto-detected second under `auto`; zero extra refiner API cost* |
| **Stage 2 · Refiner**<br>*AGY Subscription* | **`agy`** (`gemini-4-hydrogen`) — ***explicit opt-in** via `init --refiner agy` or `[refiner] provider = "agy"`; reuses local Antigravity subscription at zero extra refiner API cost* |
| **Stage 2 · Refiner**<br>*API Models* | **`openrouter`** (`google/gemini-3.8-flash`), **`openai`** (`gpt-6.1-terra`), **`gemini`** (`gemini-3.7-flash`), **`deepseek`** (`deepseek-flash`), **`dashscope`** (`qwen3.8-flash`), **`volcengine`** (`doubao-seed-2-0-mini-260428`), **`groq`** (`llama-3.3-70b-versatile` 🧪), **`siliconflow`** (`Qwen/Qwen2.5-7B-Instruct` 🧪), **`openai-compatible`** (🧪), or **`off`** — *1 key covers both stages on `openrouter` / `openai` / `deepseek` / `dashscope`* |

Full **13 built-in providers** (plus `off`), `auto` routing priority, prefix caching, and `config.toml` recipes: [Providers & Models Guide](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.md).

## Why Not Built-In Voice, or a Free IME + Agent Hook?

**Built-in agent voice (as of late 2026)**: **Claude Code**, **Codex**, and **Antigravity** ship built-in voice for single-tool input, but dictation leans toward verbatim transcription or word-level hints rather than rewriting mid-sentence self-corrections against live repo context—with separate shortcuts, no shared glossary, and mic isolation over SSH or WSL 2.

**Free voice IME + Agent Skill / Hook** hits three structural limits:
- **Review in place before hitting Enter—across every app**: `agent-voice-input` pastes refined text back into your input box and **never auto-presses Enter**, uniformly across terminals, IDEs, browsers, and SSH hosts. Submit hooks act inside individual agents *after* submission (Claude Code and Codex cannot replace the submitted message in place; Antigravity has no `UserPromptSubmit` hook).
- **Repo terminology flows through both stages**: Generic voice IMEs don't read active repo symbols or share mishearing aliases across agents. Hotword-capable ASR models receive project terms in Stage 1 (e.g., DashScope / Bailian supports up to 150 terms), while providers like DeepSeek apply your glossary in Stage 2 refinement.
- **Low marginal cost**: Stage 2 reuses your ChatGPT (official OpenAI OAuth) or Antigravity (`agy`) subscription, while local VAD trims long pauses before Stage 1 billing (e.g., OpenRouter's `mai-transcribe-2.5` is ~$0.10/hr of submitted audio).

Full comparison—including local open-source ASR (Whisper / Qwen3-ASR) and commercial dictation apps (Typeless / Wispr Flow / Superwhisper): [Why `agent-voice-input`?](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.md).

## Platform & Terminal Compatibility

✅ Hardware-verified on real devices · 🧪 CI or code-supported, awaiting more real-device feedback

| Platform | Hotkey & HUD | Verified Delivery & Scope |
| :--- | :--- | :--- |
| ✅ **macOS**<br>*(Apple Silicon & Intel)* | **Right Command** (`RCommand`, MacBook) / **Right Ctrl** (`RControl`, desktop) · Retina capsule HUD | Zero-clipboard injection in **Ghostty** & **`tmux`** (plus opt-in `[delivery].deferred_paste_timeout_sec` deferred auto-paste on return), auto-paste with clipboard restore elsewhere; CLI agents (**Claude Code**, **Codex CLI**, **`agy`**) + **macOS desktop read-only session binding** (**Claude Desktop** Code & Cowork, **Antigravity Desktop**, **ChatGPT / Codex Desktop**, **Grok Bot**) |
| ✅ **Windows**<br>*(WSL 2)* | Global **Right Ctrl** (`RControl`) across Windows · Native HiDPI capsule HUD | Run daemon in WSL 2 to dictate globally into **Windows Terminal** and any Windows GUI app *(native WASAPI mic)*; Windows desktop **Claude / Codex** provide refined paste & window-locked anti-crosstalk *(no local session binding; WSL 2 Antigravity scans WSL paths only, 🧪)* |
| 🧪 **Ubuntu Desktop**<br>*(22.04 / 24.04 CI; 26.04 forward-compatible)* | **GNOME** & **KDE Plasma 5 / 6** *(Wayland & X11)*: no-root **`F9`** / **`Shift+F9`** + **`🔴`** desktop notifications | Bound **`tmux`** pane (`Alt+V`) gets exact repo context & zero-clipboard direct paste on Wayland & X11; X11 `F9` auto-pastes with clipboard restore; Wayland `F9` copies via `wl-copy` |

> **Boundaries**: **WSL 1** and **standalone Windows without WSL 2** are not supported. Ubuntu `22.04 / 24.04 LTS` is headless CI-verified (`26.04 LTS` forward-compatible, Plasma 6 unit-tested).

<details>
<summary>More supported terminals, SSH clients &amp; desktop IDEs (🧪)</summary>

- **macOS Terminals**: `Terminal.app` & `iTerm2` (`tty` tab matching & zero-prompt iTerm2 Automation), plus `WezTerm`, `Kitty`, `Alacritty`, `Warp`, `Hyper`, `Rio`, `Tabby` (process-tree / title routing)
- **Linux Terminals**: `GNOME Terminal`, `Ptyxis / Console`, `Konsole`, `Ghostty`, `Kitty`, `Alacritty`, `WezTerm`, `Foot`, `xterm` — headless CI verified on Ubuntu 22.04 / 24.04 across GNOME & KDE Plasma *(zero-clipboard direct paste applies to bound `tmux` panes)*
- **Windows Terminals & SSH Clients**: `WezTerm`, `Alacritty`, `Ghostty`, `Tabby`, `Hyper`, `Rio`, `Warp`, `Mintty`, `PuTTY`, `KiTTY`, `MobaXterm`, `Xshell`, `WindTerm`, `SecureCRT`, `Termius`, `Electerm`
- **Desktop IDEs & Other Apps**: `VS Code`, `Cursor`, `Windsurf`, `Zed`, `JetBrains`, `Xcode`, `Sublime Text` *(workspace `git status` & filenames; browsers, IM & notes work out of the box in `general` mode, with opt-in `[refiner.general_history]`—off by default, `global` or per-`app` scope sent to Stage 2 refiner only, persisting via `persist = "always"` (default) / `"on_exit"` / `"off"` to gitignored `0600` `~/.agent-voice-input/general/history.json`)*

Tried a 🧪 terminal or Linux desktop on real hardware? [Open an Issue or PR](https://github.com/xiaohuaxi/agent-voice-input/issues) to flip it to ✅. Full matrix: [User Guide & Compatibility Matrix](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md).

</details>

## Privacy & Security

- **No Author Servers, Zero Telemetry**: Audio capture, silence trimming, and context selection run locally, then connect straight to your configured model/subscription provider (Apache-2.0 open source).
- **Audio & Transcript Archiving Off by Default (24h Retry Stash for Failed Clips)**: Logs, `status`, and `diag.jsonl` redact secrets and never write speech text, context, or hotwords. Only voiced clips that fail or are cancelled mid-pipeline stash briefly in `failed/` (`0600`, 24h recovery window, max 10) for `retry` (clips cancelled while recording are discarded immediately); optional `[archive]` (`save_transcripts` / `save_audio`) and `[refiner.general_history]` (`~/.agent-voice-input/general/history.json`, `persist = "always" | "on_exit" | "off"`, skipping entries matching secret patterns across all modes) are off by default, `0700`/`0600`, and gitignored.
- **Least-Privilege Context Reads**: In supported coding surfaces, reads focused window metadata, relevant dialogue snippets, read-only `git status`, and workspace filenames—never VS Code/Cursor `state.vscdb` or browser/chat message DOMs (Claude Desktop reads only the top-level route URL/title). Remote SSH context runs **only for whitelisted hosts** using your existing SSH auth with zero remote credentials stored.

## Daily CLI Cheatsheet & Docs

```bash
agent-voice-input init [--asr P] [--refiner P] [--hotkey K]          # Init ~/.agent-voice-input/
agent-voice-input auth login|status|logout [--profile P]             # Sign in with ChatGPT OAuth
agent-voice-input hotkey setup|status|remove                         # Linux GNOME/KDE shortcuts
agent-voice-input start | restart [--force] | stop                   # Manage background daemon
agent-voice-input status [--history N] [--json]                      # Health, pipeline & hotwords
agent-voice-input doctor [--ping [--no-infer]] [--remote] [--json]   # Check audio, shim, keys & probe
agent-voice-input diagnose [--last N] [--json]                       # Latency p50, cache & log tail
agent-voice-input retry --list                                       # Stashed clips (retry 1 --dry-run)
agent-voice-input hotwords list|check|add|remove|path                # Manage personal.txt glossary
agent-voice-input once --duration 4 --dry-run                        # Test pipeline without pasting
agent-voice-input integrate [--status] [--dry-run] [--json]          # Optional multi-window hooks
agent-voice-input key-test                                           # Inspect raw key scancodes
```

- **Hotwords & upgrade/uninstall**: Edit `~/.agent-voice-input/hotwords/personal.txt` (or `hotwords add Term --pin --alias ...`) for instant hot-reload. Upgrade: `uv tool upgrade agent-voice-input && agent-voice-input restart`. Uninstall *(keeps config & hotwords)*: `agent-voice-input stop && uv tool uninstall agent-voice-input` — full cleanup in the [User Guide](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md#auto-start-upgrade-uninstall--file-locations).

<details>
<summary>Optional: Terminal auto-start snippet (<code>~/.zshrc</code> or <code>~/.bashrc</code>)</summary>

Verify manual `doctor --ping && start` first (never use macOS `launchd`); skips SSH, `$TMUX`, and IDE terminals:

```bash
if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
  case "${TERM_PROGRAM:-}" in vscode|cursor|Cursor|windsurf|Windsurf|zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;; *) command -v agent-voice-input >/dev/null 2>&1 && (agent-voice-input start >/dev/null 2>&1 &) ;; esac
fi
```

</details>

- **Guides**: [Why `agent-voice-input`?](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.md) · [AI Agent Setup](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md) · [Providers & Models](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.md) · [User Guide & FAQ](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md) · [Multi-Window Hooks](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.md) · [Remote SSH](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.md#5-ssh-remote-linux-hosts-zero-install--optional-title-hook)
- **Architecture**: [Overview](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture.md) · [Daemon & Pipeline](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/daemon-and-pipeline.md) · [Platform Bridges](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/platform-bridges.md) · [Context Routing](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/context-routing.md) · [Refiner & Caching](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/refiner-and-caching.md) · [Hotwords & AI Review](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/hotwords.md)
- **Templates & Info**: [`config.example.toml`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.toml) · [`config.example.env`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.env) · [`install.sh`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/install.sh) · [SECURITY.md](https://github.com/xiaohuaxi/agent-voice-input/blob/main/SECURITY.md) · [Apache-2.0](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE) · Tests: `PYTHONPATH=src python3 -m unittest discover -s tests -v`
- **Acknowledgments**: Early exploration was inspired by [`Einstellung/voice-asr`](https://github.com/Einstellung/voice-asr) (`Qwen3-ASR` terminology context, silence gating, and loudness normalization).
