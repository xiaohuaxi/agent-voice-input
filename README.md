**English** | [简体中文](https://github.com/xiaohuaxi/agent-voice-input/blob/main/README.zh-CN.md)

# agent-voice-input

[![PyPI version](https://img.shields.io/pypi/v/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![Python 3.10+](https://img.shields.io/pypi/pyversions/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![CI](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml/badge.svg)](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml) [![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE)

**Session-aware voice input for coding agents—grounded in your live dialogue, repo, and SSH hosts.**  
A lightweight local background service (not an IME) for **macOS**, **Windows (WSL 2 / WSL 3)**, and **Ubuntu desktop (GNOME & KDE Plasma)**. Built for **Codex**, **Antigravity (`agy`)**, and **Claude Code**—covering both CLI terminals and **macOS desktop apps** (Codex Desktop, Antigravity Desktop, Claude Desktop Code & Cowork; Windows desktop: 🧪)—while working out of the box in IDEs, remote SSH hosts, and everyday apps.

![agent-voice-input before and after refinement](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/hero-en.png)

- **Grounded in your live CLI & desktop agent sessions**: Automatically injects active dialogue and repository context from **Codex**, **Antigravity (`agy`)**, and **Claude Code** CLIs as well as read-only **macOS desktop app** session bindings (Codex Desktop, Antigravity Desktop, Claude Desktop Code & Cowork; Windows desktop: 🧪)—plus cold-start repo priors and zero-install remote SSH awareness—so file paths, symbols, and engineering intent land accurately.
- **Reuse your existing Codex or Antigravity subscription—zero extra refiner API cost**: Stage 2 AI refinement automatically reuses a local **`codex`** login under `auto` or opts into **`agy`** (`refiner.provider = "agy"`), backed by **50K-block stable prefix caching**. Prefer API billing? A single key (OpenRouter, OpenAI, DeepSeek, or Bailian) covers both stages, keeping monthly cost minimal.
- **Turns rambling thoughts and self-corrections into ready-to-send prompts**: Speak naturally, pause, backtrack mid-sentence, or mix Chinese and English identifiers; rough speech is rewritten into clear written instructions and pasted back for your review—**never auto-sent**.
- **Pause-to-think dictation with pure-stdlib VAD silence trimming**: Before calling speech recognition, a lightweight pure-stdlib energy VAD trims leading/trailing silence and compresses long pauses (`audio.silence_trim = "balanced"`), letting you think or check docs mid-dictation while cutting recognition latency and billed audio duration (`audio.max_duration_sec` defaults to 10 min, configurable or `0` for unlimited).
- **Evolving personal & project hotword glossary**: Pin domain terms and phonetic/mishearing aliases in `personal.txt`, and optionally let your coding agent review past records to keep project terminology accurate across speech recognition and refinement.
- **Zero-install remote SSH & zero-telemetry local architecture**: Audio capture and refinement stay on your local machine while pulling active remote agent context over SSH/`tmux` with only Python `>= 3.10` on the remote host. Built on Python `>= 3.10` stdlib, host `ffmpeg`, and thin native shims—no author servers, zero telemetry, and clipboard-preserving delivery.

---

## Why Not Built-In Voice, or a Free IME + Agent Skill / Hook?

**Built-in agent voice**: **Claude Code**, **Codex**, and **Antigravity** now ship built-in dictation or live voice modes that work well for basic single-tool input. In daily engineering workflows, however, built-in dictation mostly transcribes speech verbatim rather than rewriting mid-sentence self-corrections against live repo context; shortcuts, Chinese / mixed-language quality, and account rules vary across tools without a shared glossary; and remote SSH or WSL sessions still run into microphone isolation.

**Why not pair a free OS/third-party voice IME with an Agent Skill or Hook?** That comes up often, and runs into four practical walls:

1. **Current Agent Hooks cannot rewrite your prompt in place**: Codex, Antigravity, and Claude Code do not support replacing the user's submitted message in-place inside a submit hook. Routing cleanup through a Skill or Hook pollutes conversation history with raw misheard drafts plus extra tool calls or follow-up messages—and can add overhead to ordinary typing like `y` or pasted logs.
2. **Review before you hit Enter—never auto-send**: `agent-voice-input` writes the refined text back into your input box and **never presses Enter automatically**, so paths, shell commands, numbers, and destructive edits are always confirmed by you first. A Skill or Hook can only run *after* you have already submitted.
3. **Speech recognition itself needs hotwords and project terms**: A generic voice IME has no visibility into your personal glossary or repo symbols during Stage 1 acoustic recognition. Once a filename or code identifier collapses into the wrong homophone at recognition time, text-only post-processing often cannot recover it—and a Skill only lives inside one agent, leaving IDEs, browsers, and remote SSH terminals uncovered.
4. **Actual running cost is already very low**: Stage 2 refinement can reuse your existing local **Codex** or **Antigravity (`agy`)** subscription at zero extra refiner API cost, and Stage 1 speech recognition after local VAD silence trimming costs pennies per hour of speech.

`agent-voice-input` sits one layer lower at the OS input level—giving you one hotkey, one evolving hotword glossary, and local audio capture with context-aware refinement across every agent, SSH host, IDE, and desktop app. See the full breakdown and 2026 matrix: [Why `agent-voice-input`? — Motivation & Comparison](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.md).

---

## Platform Support

| Platform | Hotkey & HUD | Delivery & Scope |
| :--- | :--- | :--- |
| ✅ **macOS**<br>*(Apple Silicon & Intel)* | **Right Command** (`RCommand`, MacBook) / **Right Ctrl** (`RControl`, desktop) · Retina capsule HUD | Zero-clipboard injection in Ghostty & `tmux`, auto-paste elsewhere; CLI agents + macOS **Claude / Antigravity / ChatGPT · Codex** desktop apps |
| ✅ **Windows**<br>*(WSL 2 / WSL 3)* | Global **Right Ctrl** (`RControl`) across Windows · Native HiDPI capsule HUD | Run daemon inside WSL to dictate globally into **Windows Terminal and any Windows GUI app** *(native WASAPI mic capture)* |
| 🧪 **Ubuntu**<br>*(22.04 / 24.04 / 26.04 LTS)* | **GNOME** & **KDE Plasma 5 / 6** (🧪) *(Wayland & X11)*: no-root **`F9`** / **`Shift+F9`** (`gsettings` / `kglobalaccel` D-Bus) + **`🔴`** desktop notifications | `tmux` **`Alt+V`** gives exact repo context & direct paste on Wayland & X11; X11 `F9` auto-pastes with clipboard restore; Wayland `F9` uses `wl-copy` |

> **Platform boundaries**: **WSL 1** and **standalone Windows without WSL** are not supported. **Ubuntu Desktop** (22.04 / 24.04 / 26.04 LTS, GNOME & KDE Plasma 5 / 6 `hotkey setup`) is verified in VMs and headless CI (🧪), awaiting real-hardware desktop feedback to light up ✅. On **macOS**, always run `start` from a local GUI terminal *(never via SSH or `launchd`)*.

---

## Terminal & Agent Compatibility

✅ Hardware-verified on real devices · 🧪 CI or code-supported, awaiting more real-device feedback

| Category | Terminals, Clients & Notes |
| :--- | :--- |
| ✅ **CLI Agents** | **Claude Code**, **Codex CLI**, **Antigravity CLI (`agy`)** — live session & repo context, cold-start prior, and zero-install remote SSH awareness |
| ✅ **Verified Terminals** | **macOS Ghostty**, **Windows Terminal (WSL 2/3)**, **local & remote `tmux`** — daily-driven *(Ghostty & `tmux` use zero-clipboard injection on macOS/Linux)* |
| ✅ **macOS Desktop** | **Claude Desktop** *(Code & Cowork)*, **Antigravity Desktop**, **ChatGPT / Codex Desktop** — read-only local session binding *(Windows desktop editions: 🧪)* |
| 🧪 **macOS Terminals** | Terminal.app, iTerm2, WezTerm, Kitty, Alacritty, Warp, Hyper, Rio, Tabby — built-in detection (`tty` tab matching & zero-prompt iTerm2 Automation) |
| 🧪 **Linux Terminals** | GNOME Terminal, Ptyxis / Console, Konsole, Ghostty, Kitty, Alacritty, WezTerm, Foot, xterm — headless CI verified on Ubuntu 22.04 / 24.04 across GNOME & KDE Plasma (Wayland, X11 & `tmux`) |
| 🧪 **Windows & SSH** | WezTerm, Alacritty, Ghostty, Tabby, Hyper, Rio, Warp, Mintty, PuTTY, KiTTY, MobaXterm, Xshell, WindTerm, SecureCRT, Termius, Electerm — paste-chord & SSH routing |
| 🧪 **Desktop IDEs** | VS Code, Cursor, Windsurf, Zed, JetBrains, Xcode, Sublime Text — workspace `git status` & file context *(browsers, IM & notes work out of the box in `general` mode)* |

Tried a 🧪 terminal above or another Linux distro on real hardware? [Open an Issue or PR](https://github.com/xiaohuaxi/agent-voice-input/issues) and we'll gladly flip it to ✅. Full matrix: [User Guide & Compatibility Matrix](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md).

---

## Supported Models & Providers

![agent-voice-input context-aware architecture](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/architecture-en.png)

| Stage | Built-in Providers, Default Models & Auth |
| :--- | :--- |
| **ASR**<br>*Recommended* | **`dashscope`** (`qwen3-asr-flash`, 150 hotwords, best CN / mixed CN–EN · [Bailian](https://bailian.console.aliyun.com/)), **`openrouter`** (`microsoft/mai-transcribe-2`, ~$0.10/hr · [Keys](https://openrouter.ai/keys)), **`doubao`** (`bigmodel`), **`openai`** (`gpt-transcribe`), **`deepseek`** (`deepseek-asr`) — *1 vendor API key (`auto`-detected)* |
| **ASR**<br>*Single-Hop+* | **`gemini`** (`gemini-3.7-flash`, native single-hop; also Bailian `qwen3.8-omni-flash`, OpenAI `gpt-audio-1.5` / `gpt-audio-mini`), **`groq`** (`whisper-large-v3-turbo` 🧪), **`siliconflow`** (`FunAudioLLM/SenseVoiceSmall` 🧪), **`openai-compatible`** (`gpt-4o-mini-transcribe` + `base_url` 🧪) — *vendor key (none for loopback)* |
| **Refiner**<br>*Subscription* | **`codex`** (`gpt-6-luna` — auto-reused first under `auto`) · **`agy`** (`gemini-4-hydrogen` — explicit opt-in via `refiner.provider = "agy"`) — *zero extra refiner API cost via local CLI login* |
| **Refiner**<br>*API Models* | **`openrouter`** (`google/gemini-3.8-flash`), **`openai`** (`gpt-6-luna`), **`gemini`** (`gemini-3.7-flash`), **`deepseek`** (`deepseek-flash`), **`dashscope`** (`qwen3.8-flash`), **`volcengine`** (`doubao-seed-2-0-mini-260428`), **`groq`** (`llama-3.3-70b-versatile` 🧪), **`siliconflow`** (`Qwen/Qwen2.5-7B-Instruct` 🧪), **`openai-compatible`** (🧪), or **`off`** — *matching API key (1 key covers both stages on `openrouter` / `openai` / `deepseek` / `dashscope`)* |

- **Two-stage (default) vs. single-hop**: Two-stage pairs Stage 1 dedicated ASR with a Stage 2 context-aware AI refiner; single-hop sends audio + context to one multimodal model in a single call. Because single-hop currently works on only a few multimodal models (`gemini-3.7-flash`, Bailian `qwen3.8-omni-flash`, OpenAI `gpt-audio-1.5` / `gpt-audio-mini`), cannot combine dedicated ASR with local subscriptions or keep a Stage 1 transcript fallback, and can cost more on repeated calls without `< 50K` context caching, **two-stage remains recommended** for daily Chinese/technical and long dictation.
- **Reusing local subscriptions**: Under `auto`, Stage 2 automatically reuses an existing local **`codex`** ChatGPT subscription (`gpt-6-luna`). **`agy`** requires explicit opt-in (`refiner.provider = "agy"`, as the tool does not probe whether you are logged into or subscribed to AGY) and defaults to the fast, lightweight **`gemini-4-hydrogen`** model.
- Full 13-provider matrix, `auto` priority, and `config.toml` recipes: [Providers & Models Guide](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.md).

---

## Quick Start

### Option A: Let Your Coding Agent Set It Up (Recommended)

Paste this prompt into **Claude Code**, **Codex**, **Antigravity (`agy`)**, or **Cursor**:

```text
Read and follow this setup guide to install and configure agent-voice-input
on my machine (check uv and ffmpeg as needed), then walk me through a test:
https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md
```

### Option B: Manual Setup

**1. Install** *(isolates Python `>= 3.10` via `uv` with PEP 668 safety; no `sudo`, no shell rc edits)*:

```bash
(tmp=$(mktemp) && trap 'rm -f "$tmp"' EXIT && \
  curl -fsSL https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.sh \
  -o "$tmp" && sh "$tmp")
```

Already have `uv`? Run `uv tool install --python '>=3.10' agent-voice-input`. Missing host tools (such as `ffmpeg`) are detected automatically with exact install commands.

<details>
<summary>Host dependencies &amp; zero-dependency git clone install</summary>

- **macOS**: `brew install ffmpeg` and `xcode-select --install`
- **Windows (WSL 2 / WSL 3)**: `sudo apt update && sudo apt install -y ffmpeg`
- **Ubuntu (Wayland)**: `sudo apt install -y ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin`
- **Ubuntu (X11)**: `sudo apt install -y ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin`
- **Run directly from source** *(when Python `>= 3.10` is already installed)*:

```bash
git clone https://github.com/xiaohuaxi/agent-voice-input.git && mkdir -p ~/.local/bin
ln -s "$PWD/agent-voice-input/bin/agent-voice-input" ~/.local/bin/agent-voice-input
```

</details>

**2. 3-step setup & start** *(remove the leading `#` when editing `.env`)*:

```bash
# 1) Create ~/.agent-voice-input/ (config.toml, .env, hotwords/personal.txt)
agent-voice-input init

# 2) Uncomment and set 1 ASR API key in ~/.agent-voice-input/.env
#    Mainland China: DASHSCOPE_API_KEY (Bailian) or DEEPSEEK_API_KEY
#    Global:         OPENROUTER_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY

# 3) Verify connectivity & start daemon (compiles native shim on first run)
agent-voice-input doctor --ping && agent-voice-input start
```

- **macOS**: Start from a **local GUI terminal** (never SSH or `launchd`) and grant Microphone (+ Automation/Accessibility as prompted). Tap hotkey `<= 0.5s` to start/stop; hold `0.8s` to cancel.
- **Windows (WSL 2 / WSL 3)**: Run `start` in a local WSL tab to enable global **Right Ctrl** across Windows (tap to start/stop; hold `0.8s` to cancel).
- **Ubuntu (GNOME / KDE Plasma)**: Run `agent-voice-input hotkey setup` (or accept during `init`) to register `F9` / `Shift+F9` + optional `tmux` `Alt+V`, and run `start` / `restart` from a **local desktop terminal**.

---

## Privacy & Security

- **No Author Servers, Zero Telemetry**: Audio and context go straight from your machine to the provider you configure (Apache-2.0 open source).
- **No Audio or Transcripts Stored by Default**: Logs, `status`, and `diag.jsonl` redact secrets and never write speech text, context, or hotwords. Only failed or cancelled-in-flight clips stash briefly in `failed/` (`0600`, 24h TTL, max 10) for `retry`; optional `[archive]` (`save_transcripts` / `save_audio` for Agent hotword review) is off by default, `0700`/`0600`, and gitignored.
- **Least-Privilege Context Reads**: Reads only focused window metadata, plain-text CLI logs, and read-only AGY/Codex/Claude session indexes—never VS Code/Cursor `state.vscdb` or browser/chat DOMs. SSH probing queries only whitelisted hosts with zero remote credentials.

---

## Daily CLI Cheatsheet

```bash
agent-voice-input init [--asr P] [--refiner P] [--hotkey K]  # Init ~/.agent-voice-input/
agent-voice-input hotkey setup|status|remove                 # Linux GNOME/KDE shortcuts
agent-voice-input start | restart | stop                     # Manage background daemon
agent-voice-input status [--history N] [--json]              # Health, pipeline & hotwords
agent-voice-input doctor [--ping [--no-infer]] [--remote] [--json]  # Check audio, shim, keys & probe
agent-voice-input diagnose [--last N] [--json]               # Latency p50, cache & log tail
agent-voice-input retry --list                               # Stashed (retry 1 --dry-run)
agent-voice-input hotwords list|check|add|remove|path        # Manage personal.txt glossary
agent-voice-input once --duration 4 --dry-run                # Test pipeline without pasting
agent-voice-input integrate [--status] [--dry-run] [--json]  # Optional multi-window hooks
agent-voice-input key-test                                   # Inspect raw key scancodes
```

- **Personal hotwords & AI review**: Edit `~/.agent-voice-input/hotwords/personal.txt` (or run `agent-voice-input hotwords add Term --pin --alias ...`) for instant hot-reload; see [AI-driven hotword review (zh-CN)](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/hotwords-ai-driven-review.md).
- **Upgrade & uninstall**: Upgrade via `uv tool upgrade agent-voice-input && agent-voice-input restart`. Uninstall binary *(keeps config & hotwords)*: `agent-voice-input stop && uv tool uninstall agent-voice-input` *(optional: `integrate --uninstall` first)*. For full removal (`~/.agent-voice-input/`, `~/.cache/agent-voice-input/`, `~/Library/Caches/agent-voice-input/`, `%LOCALAPPDATA%\agent-voice-input\cache`), see the [uninstall checklist](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md#auto-start-upgrade-uninstall--file-locations).

<details>
<summary>Optional: Terminal auto-start snippet (<code>~/.zshrc</code> or <code>~/.bashrc</code>)</summary>

Verify manual `doctor --ping && start` first (never use macOS `launchd`). Starts only in standalone primary terminals—skipping SSH, `$TMUX`, and embedded IDE terminals:

```bash
if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && \
   [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
  case "${TERM_PROGRAM:-}" in
    vscode|cursor|Cursor|windsurf|Windsurf) ;;
    zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;;
    *) command -v agent-voice-input >/dev/null 2>&1 && \
         (agent-voice-input start >/dev/null 2>&1 &) ;;
  esac
fi
```

</details>

---

## Documentation & License

- **Guides**: [Why `agent-voice-input`?](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.md) · [AI Agent Setup](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md) · [Providers & Models](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.md) · [User Guide & FAQ](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.md) · [Multi-Window Hooks & SSH](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.md)
- **Architecture (zh-CN)**: [Context Routing](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/context-routing.md) · [Refiner & Prefix Caching](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/refiner-context-and-caching.md) · [AI Hotword Review](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/hotwords-ai-driven-review.md)
- **Templates**: [`config.example.toml`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.toml) · [`config.example.env`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.env) · [`install.sh`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/install.sh)
- **Security**: [SECURITY.md](https://github.com/xiaohuaxi/agent-voice-input/blob/main/SECURITY.md) · **License**: [Apache-2.0](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE) · **Tests**: `PYTHONPATH=src python3 -m unittest discover -s tests -v`
- **Acknowledgments**: Early exploration was inspired by [`Einstellung/voice-asr`](https://github.com/Einstellung/voice-asr) (`Qwen3-ASR` terminology context, silence gating, and loudness normalization).
