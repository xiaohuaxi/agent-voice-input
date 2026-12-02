**English** | [简体中文](https://github.com/xiaohuaxi/agent-voice-input/blob/main/README.zh-CN.md)

# agent-voice-input

[![PyPI version](https://img.shields.io/pypi/v/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/)
[![Python 3.10+](https://img.shields.io/pypi/pyversions/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/)
[![CI](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml/badge.svg)](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE)

**Context-aware voice input for coding agents—grounded in your live session, repo, and SSH hosts.**  
A lightweight local background service (not an IME replacement) for **macOS**, **Windows (WSL 2 / WSL 3)**, and **Ubuntu desktop**, built for **Claude Code**, **Codex**, and **Antigravity (`agy`)**, plus desktop IDEs and everyday apps.

```text
🎙️ What you say casually to your terminal:
   "Uh check the default retry timeout in session router dot py, change it from
    five seconds to ten seconds—actually wait, make it fifteen seconds—and run
    the unit tests without piping to head"

❌ Generic OS dictation:
   Uh check the default retry timeout in session router dot pie change it from 5 seconds to 10 seconds actually wait make it 15 seconds and run the unit tests without piping to head

✅ agent-voice-input (refined with your active Agent session & repo context):
   Check the default of retry_timeout_sec in session_router.py, change it to 15 seconds, and run the unit tests without piping to head.
```

- **Not an IME—a lightweight local background service**: Works alongside your existing input method with **zero dependencies** (Python `>= 3.10` stdlib only, plus host `ffmpeg` and thin native shims—no Electron), **no backend servers**, and **zero telemetry**. Delivers refined text straight into your active window without losing your existing clipboard contents.
- **Refines with real Coding Agent context**: Automatically reads live session history and project files from **Claude Code**, **Codex CLI**, **AGY CLI**, and their macOS desktop apps (including cold-start prior context on brand-new sessions and 50K-block prefix caching), turning rambling speech, mid-sentence self-corrections, and mixed CN/EN identifiers straight into send-ready prompts.
- **Let your Agent curate your hotwords**: Maintain a flat personal glossary with pinned terms and mishearing aliases (`personal.txt`), and let your Coding Agent automatically review past transcripts to extract and maintain domain terms and recurring mishearings—so dictation gets sharper on your project jargon over time.
- **Remote SSH session awareness**: When SSHing from a macOS or Windows terminal into a remote Linux dev box, add the host to your local whitelist to pull remote Agent session context into refinement with **zero remote installation** (only Python `>= 3.10` on the remote host).
- **Two-stage vs. single-hop & local subscription reuse**: Defaults to **two-stage** (dedicated ASR + context-aware LLM refiner) and also supports **single-hop** (one multimodal model goes straight from audio + context to refined text). Because single-hop currently works on only a handful of multimodal models, cannot mix dedicated ASR with local subscriptions or fall back to an ASR draft, and can cost more without `< 50K` cache writes, two-stage remains recommended for routine Chinese/technical or long dictation. For Stage 2 refinement, local **Codex** subscription login is reused automatically under `auto`, while **`agy`** requires explicit opt-in (`refiner.provider = "agy"`, since the tool never probes whether you are logged into or subscribed to AGY) and defaults to the fast, lightweight **`gemini-4-hydrogen`** model.

---

## Platform Support

| Platform | Status | Hotkey & Feedback | Delivery & Scope |
| :--- | :---: | :--- | :--- |
| **macOS** *(Apple Silicon / Intel)* | `✅` Full | **Right Command** (`RCommand` on MacBook) / **Right Ctrl** (`RControl` on desktop Mac) · Retina capsule HUD | Direct zero-clipboard injection in Ghostty & `tmux`, auto-paste elsewhere; CLI agents + macOS **Claude / Antigravity / ChatGPT·Codex Desktop** |
| **Windows (via WSL 2 / WSL 3)** | `✅` Full | Global **Right Ctrl** (`RControl`) across Windows · Native HiDPI capsule HUD | Run the daemon inside WSL 2 / WSL 3 to dictate globally into **Windows Terminal and any Windows GUI app** *(native WASAPI mic capture)* |
| **Native Ubuntu Desktop** *(22.04 / 24.04 LTS verified; 26.04 LTS forward-compatible)* | GNOME *(Wayland & X11)* | **`F9`** / **`Shift+F9`** zero-root shortcuts (`gsettings`) + native desktop notifications | `tmux` **`Alt+V`** gives exact repo context & direct `tmux` paste on both Wayland & X11; X11 global `F9` auto-pastes; Wayland global `F9` copies via `wl-copy` · **KDE Plasma** in progress |

> **Not supported / In progress**: **WSL 1** and **standalone Windows without WSL** are not supported. Native **KDE Plasma** shortcut automation is in progress *(usable today via manual System Settings shortcuts from `hotkey setup` + `tmux` `Alt+V`)*.

---

## Terminal & Agent Compatibility

`✅` Hardware-verified on real devices · `🧪` CI or code-supported, awaiting more real-device feedback

| Category | Terminals & Clients | Status | Notes |
| :--- | :--- | :---: | :--- |
| **CLI Coding Agents** | **Claude Code**, **Codex CLI**, **Antigravity CLI (`agy`)** | `✅` | Live session & repo context, cold-start prior, and zero-install remote SSH awareness |
| **Verified Terminals** | **macOS Ghostty**, **Windows Terminal (WSL 2/3)**, **Local & Remote `tmux`** | `✅` | Daily-driven on real hardware *(Ghostty & `tmux` support direct zero-clipboard injection on macOS/Linux)* |
| **macOS Desktop Apps** | **Claude Desktop** *(Code & Cowork)*, **Antigravity Desktop**, **ChatGPT / Codex Desktop** | `✅` | Hardware-verified on macOS with read-only local session binding *(Windows desktop editions: `🧪`)* |
| **Other macOS Terminals** | `Terminal.app`, `iTerm2`, `WezTerm`, `Kitty`, `Alacritty`, `Warp`, `Hyper`, `Rio`, `Tabby` | `🧪` | Built-in detection (`Terminal.app` tab `tty`, `iTerm2` zero-prompt Automation + PTY fallback) |
| **Linux Desktop Terminals** | `GNOME Terminal`, `Ptyxis` / `Console`, `Konsole`, `Ghostty`, `Kitty`, `Alacritty`, `WezTerm`, `Foot`, `xterm` | `🧪` | Ubuntu 22.04 / 24.04 headless CI verified (`Xvfb` + `openbox` + `xterm`, Weston Wayland, GNOME `gsettings`, `tmux`) |
| **Other Windows Terminals & SSH Clients** | `WezTerm`, `Alacritty`, `Ghostty`, `Tabby`, `Hyper`, `Rio`, `Warp`, `Mintty`, `PuTTY`, `KiTTY`, `MobaXterm`, `Xshell`, `WindTerm`, `SecureCRT`, `Termius`, `Electerm` | `🧪` | Built-in paste-chord routing (`Ctrl+Shift+V` / `Shift+Insert`) and remote SSH awareness |
| **Desktop IDEs** | `VS Code`, `Cursor`, `Windsurf`, `Zed`, `JetBrains`, `Xcode`, `Sublime Text` | `🧪` | Workspace `git status` & filename context via title / `AXDocument` *(browsers, IM, and notes also work out of the box in `general` mode)* |

Tried any `🧪` terminal above or another Linux distro on real hardware? Please [open an Issue or PR](https://github.com/xiaohuaxi/agent-voice-input/issues) to let us know—we'll gladly upgrade it to `✅` once confirmed. Full details: [User Guide & Compatibility Matrix](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md).

---

## Supported Models & Providers

| Stage | Group | Built-in Providers & Default Models | Key / Login |
| :--- | :--- | :--- | :--- |
| **Stage 1: ASR** *(Speech-to-Text)* | Recommended | **`dashscope`** (`qwen3-asr-flash`, 150 hotwords, best CN / mixed CN–EN · [Bailian](https://bailian.console.aliyun.com/)), **`openrouter`** (`microsoft/mai-transcribe-2`, ~$0.10/hr · [Keys](https://openrouter.ai/keys)), **`doubao`** (`bigmodel`), **`openai`** (`gpt-transcribe`), **`deepseek`** (`deepseek-asr`) | 1 vendor API key *(auto-detected via `provider = "auto"`)* |
| **Stage 1: ASR** | Single-Hop & More | **`gemini`** (`gemini-3.7-flash`, native single-hop; also DashScope `qwen3.8-omni-flash`, OpenAI `gpt-audio-1.5` / `gpt-audio-mini`), **`groq`** (`whisper-large-v3-turbo` `🧪`), **`siliconflow`** (`FunAudioLLM/SenseVoiceSmall` `🧪`), **`openai-compatible`** (`gpt-4o-mini-transcribe` + `base_url` `🧪`) | Vendor key *(loopback `openai-compatible` needs no key)* |
| **Stage 2: Refiner** *(Context Refinement)* | Zero Extra API Cost *(Local Subscription)* | **`codex`** (`gpt-6-luna` — auto-reused first under `auto` on ChatGPT subscription login) · **`agy`** (`gemini-4-hydrogen` — explicit opt-in via `refiner.provider = "agy"`) | Existing local `codex` / `agy` CLI login |
| **Stage 2: Refiner** | API Models | **`openrouter`** (`google/gemini-3.8-flash`), **`openai`** (`gpt-6-luna`), **`gemini`** (`gemini-3.7-flash`), **`deepseek`** (`deepseek-flash`), **`dashscope`** (`qwen3.8-flash`), **`volcengine`** (`doubao-seed-2-0-mini-260428`), **`groq`** (`llama-3.3-70b-versatile` `🧪`), **`siliconflow`** (`Qwen/Qwen2.5-7B-Instruct` `🧪`), **`openai-compatible`** (`🧪`), or **`off`** | Matching API key *(or 1-key two-stage via `openrouter` / `openai` / `deepseek` / `dashscope`)* |

Full 13-provider matrix, `auto` routing rules, and `config.toml` recipes: [Providers & Models Guide](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.md).

---

## Quick Start

### Option A: Let Your Coding Agent Install & Configure It (Recommended)

Paste this single sentence into **Claude Code**, **Codex**, **Antigravity (`agy`)**, or **Cursor**:

```text
Follow https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md to install and configure agent-voice-input on this machine (check ffmpeg/uv as needed), then walk me through my first voice dictation test.
```

### Option B: Manual Setup

**1. Install** *(handles Python `>= 3.10` and PEP 668 via `uv`; no `sudo`, no shell rc edits)*:

```bash
(tmp=$(mktemp) && trap 'rm -f "$tmp"' EXIT && curl -fsSL https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.sh -o "$tmp" && sh "$tmp")
```

*(Already have `uv`? Run `uv tool install --python '>=3.10' agent-voice-input`. Host tools: macOS `brew install ffmpeg` + `xcode-select --install`; Ubuntu Wayland `sudo apt install -y ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin` or X11 `sudo apt install -y ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin` — `install.sh` detects missing tools and prints the exact command; WSL 2 / WSL 3 `sudo apt update && sudo apt install -y ffmpeg`.)*

<details>
<summary>Zero-dependency install from git clone (Python &gt;= 3.10 already installed)</summary>

```bash
git clone https://github.com/xiaohuaxi/agent-voice-input.git && mkdir -p ~/.local/bin
ln -s "$PWD/agent-voice-input/bin/agent-voice-input" ~/.local/bin/agent-voice-input
```

</details>

**2. Initialize, add 1 API key & start** *(remove the leading `#` when editing `.env`)*:

```bash
# 1) Create ~/.agent-voice-input/ (config.toml, .env, starter hotwords/personal.txt)
agent-voice-input init

# 2) Uncomment and add 1 ASR key in ~/.agent-voice-input/.env
#    Mainland China: DASHSCOPE_API_KEY (Bailian) or DEEPSEEK_API_KEY
#    Global:         OPENROUTER_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY
#    (Local `codex` ChatGPT subscription login is auto-reused under `auto`;
#     to reuse local `agy` with `gemini-4-hydrogen`, set `refiner.provider = "agy"` in config.toml.)

# 3) Verify connectivity & start daemon (first run compiles native shim on macOS / WSL)
agent-voice-input doctor --ping && agent-voice-input start
```

- **macOS**: Always run `agent-voice-input start` from a **local GUI terminal** (never SSH or `launchd`), and grant Microphone (+ Automation/Accessibility as prompted) to that terminal. Tap hotkey `<= 0.5s` to start/stop; hold `0.8s` to cancel.
- **Windows (WSL 2 / WSL 3)**: Run `agent-voice-input start` in a local WSL terminal tab to enable global **Right Ctrl** dictation across Windows (tap to start/stop, hold `0.8s` to cancel).
- **Ubuntu / GNOME**: Run `agent-voice-input hotkey setup` (or accept during `init`) to bind `F9` / `Shift+F9` + optional `tmux` `Alt+V`; always run `start` / `restart` in a **local desktop terminal** (SSH/headless sessions are blocked up front without killing a live daemon).

---

## Privacy & Security

- **No Author Servers, Zero Telemetry**: Audio and context go directly from your machine to the provider you explicitly configure (Apache-2.0 open source).
- **No Audio or Transcripts Stored by Default**: Logs, `status`, and `diag.jsonl` redact secrets and never write speech text, session context, or hotwords. Only failed/cancelled-in-flight clips stash briefly in `failed/` (`0600`, 24h TTL, max 10) for `retry`; optional `[archive]` (`save_transcripts` / `save_audio`, used for Agent-assisted hotword review) is off by default, `0700`/`0600`, and gitignored.
- **Least-Privilege Context Reads**: Reads only focused window metadata, plain-text CLI logs, and read-only AGY/Codex/Claude local session indexes—never VS Code/Cursor `state.vscdb` or chat/browser DOM trees. Coding mode sends only recent active dialogue and `git status`/shallow filenames; SSH probing queries only whitelisted hosts with zero remote keys.

---

## Daily CLI Cheatsheet

```bash
agent-voice-input init [--asr P] [--refiner P] [--hotkey K]   # Initialize ~/.agent-voice-input/ (GNOME: --setup-hotkey)
agent-voice-input hotkey setup|status|remove                  # Manage native Linux GNOME shortcuts (KDE instructions)
agent-voice-input start | restart | stop                      # Manage background daemon
agent-voice-input status [--history N] [--json]               # Health, active pipeline, archive & hotwords
agent-voice-input doctor [--ping] [--remote] [--json]         # Audio, shim, credentials, hooks & live ping
agent-voice-input diagnose [--last N] [--json]                # Latency p50, cache hits & redacted log tail
agent-voice-input retry --list                                # List stashed clips (safe recover: retry 1 --dry-run)
agent-voice-input hotwords list|check|add|remove|path         # Manage personal.txt (!pin & <- aliases)
agent-voice-input once --duration 4 --dry-run                 # Test capture & refinement without pasting
agent-voice-input integrate [--status] [--dry-run] [--json]   # Optional multi-window CLI hooks
agent-voice-input key-test                                    # Inspect raw key scancodes / modifiers
```

- **Personal hotwords & AI review**: Edit `~/.agent-voice-input/hotwords/personal.txt` (or run `agent-voice-input hotwords add Term --pin --alias ...`) to pin names and fix recurring mishearings; hot-reloads immediately. See [AI-driven hotword review (zh-CN)](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/hotwords-ai-driven-review.md).
- **Upgrade / Uninstall**: Upgrade with `uv tool upgrade agent-voice-input && agent-voice-input restart`. Uninstall program *(keeps personal config & hotwords)*: `agent-voice-input stop && uv tool uninstall agent-voice-input` *(optional: `integrate --uninstall` first)*; for full cleanup (`~/.agent-voice-input/`, `~/.cache/agent-voice-input/`, `~/Library/Caches/agent-voice-input/`, `%LOCALAPPDATA%\agent-voice-input\cache`), see the [uninstall checklist](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md#auto-start-upgrade-uninstall--file-locations).
- **Terminal auto-start** *(verify manual `doctor --ping && start` first; never use macOS `launchd`)*: Add to `~/.zshrc` or `~/.bashrc` (standalone primary terminals only—skips SSH, `$TMUX`, and IDE terminals):
  ```bash
  if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
    case "${TERM_PROGRAM:-}" in vscode|cursor|Cursor|windsurf|Windsurf|zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;; *) command -v agent-voice-input >/dev/null 2>&1 && (agent-voice-input start >/dev/null 2>&1 &) ;; esac
  fi
  ```

---

## Documentation & License

- [AI Agent Setup Contract](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md) · [Providers, Models & Recipes](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.md) · [User Guide, Compatibility Matrix & FAQ](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md) · [Multi-Window Hooks & SSH Setup](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.md)
- Architecture (zh-CN): [Context Routing](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/context-routing.md) · [Refiner Context & Prefix Caching](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/refiner-context-and-caching.md) · [AI-Driven Hotword Review](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/hotwords-ai-driven-review.md)
- Templates: [`config.example.toml`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.toml) · [`config.example.env`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.env) · [`install.sh`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/install.sh)
- **Security**: [SECURITY.md](https://github.com/xiaohuaxi/agent-voice-input/blob/main/SECURITY.md) · **License**: [Apache-2.0](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE) · **Tests**: `PYTHONPATH=src python3 -m unittest discover -s tests -v`
- **Acknowledgments**: Early exploration was inspired by [`Einstellung/voice-asr`](https://github.com/Einstellung/voice-asr) (`Qwen3-ASR` with technical terminology context, silence gating, and loudness normalization).
