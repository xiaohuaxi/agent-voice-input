**English** | [简体中文](why-agent-voice-input.zh-CN.md) · [← Back to README](../README.md)

# Why `agent-voice-input`? — Motivation & Ecosystem Comparison

> **Snapshot**: As of December 2026 — compiled from official public documentation, public release notes, and hands-on CLI/desktop client usage.

**Codex**, **Google Antigravity**, and **Claude Code** have all steadily added built-in voice dictation or two-way live voice modes, while `agent-voice-input` operates one layer lower at the **OS input level**—turning messy, bilingual, mid-thought speech into clean written prompts grounded in live repo context across every agent, SSH host, and desktop app.

---

## Ecosystem Capability Matrix (As of December 2026)

Each ecosystem's built-in voice solves real single-tool workflows—especially **Antigravity**, which ships both CLI/App dictation, Gemini Live voice mode, recent-chat recognition hints, and an official SSH microphone relay. Even so, built-in voice features and an OS-level context-aware input pipeline address fundamentally different problems:

| Dimension | [Codex](https://developers.openai.com/codex)<br>*(CLI & Desktop)* | [Antigravity](https://antigravity.google/docs)<br>*(CLI & App)* | [Claude Code](https://code.claude.com/docs/en/voice-dictation)<br>*(CLI & Desktop)* | `agent-voice-input` |
| :--- | :--- | :--- | :--- | :--- |
| **Editable text dictation** | Desktop mic button; **none in CLI** *(early experimental dictation removed)* | CLI `F5` / `/voice dictate`; App `Ctrl+M` *(chat & inline comments)* | CLI `/voice` *(hold/tap)*; Desktop Quick Entry on macOS 14+ only *(not on Windows)* | Global hotkey → context-aware refine → auto-paste or clipboard *(never auto-sends)* |
| **Two-way live voice** | CLI `/voice` & Desktop Voice Chat | CLI `F6` / `/voice live` & App Voice mode *(Gemini Live)* | Desktop Voice Mode only *(none in CLI)* | None by design *(built for quiet, reviewable written prompts)* |
| **Context-aware LLM rewrite & self-correction** | **Not in CLI**; Desktop documents editable transcription *(backend details undisclosed)* | **No** *(App feeds recent chat & cursor text for ASR spelling, not rewriting)* | **No** *(passes project & branch names as ASR hints only)* | **Core design** — reads active dialogue snippets, `git status` & workspace filenames to merge self-corrections into clean instructions |
| **Chinese & mixed CN–EN speech** | Supported in Desktop dictation & Voice Chat; no CLI dictation | Supported across CLI & App *(with dedicated CJK spacing fixes)* | **Unsupported in CLI `/voice`** *(20 languages exclude `zh`, falls back to EN)*; Desktop non-EN Voice Mode is Beta | **First-class** — pair CN–EN ASR (`qwen3-asr-flash`, etc.) with context-aware LLM refinement |
| **Custom & evolving hotword glossary** | None | None | None | **Core design** — `personal.txt` terms, mishearing aliases & Agent-driven transcript review |
| **Remote SSH dev hosts** | **Unsupported** *(requires local audio on the CLI host)* | **Manual relay** *(`agy` on both ends + `mic-serve` + `ssh -R` raw ~32 kB/s audio)* | **Unsupported** *(documented limit for SSH, Dev Containers & Codespaces)* | **Zero-install remote context** — local mic capture & context selection, read-only SSH probe for whitelisted hosts *(Python `>= 3.10` only)* |
| **OS, Linux & WSL compatibility** | Desktop on macOS/Windows only; CLI needs local audio stack *(WSLg on WSL)* | CLI & App on macOS, Windows, Linux & WSL | macOS, Windows, Linux *(native capture, falling back to `arecord`/`rec`; WSL requires WSLg)* | Native **macOS**, **Windows (Native 🧪 & WSL 2 via host WASAPI)** & **Ubuntu desktop (GNOME & KDE Plasma, Wayland & X11)** |
| **Account & API key freedom** | Tied to supported ChatGPT / OpenAI accounts & provider policies | Personal Google accounts only; **blocked on Business/Enterprise & API keys** | Requires `claude.ai` login; **blocked on API keys, Bedrock, Vertex & Foundry** | **BYOK + subscription reuse** — 13 built-in providers (plus `off`) & zero-extra-refiner-cost `chatgpt` (OpenAI OAuth) / `codex-cli` / `agy` subscriptions |
| **Cross-tool desktop reach** | Codex / ChatGPT surfaces only | Antigravity surfaces only | Claude surfaces only | **OS-wide** — one hotkey & glossary across all CLI/desktop agents, IDEs, browsers & chat apps |

*Note on closed-source desktop clients: Where official documentation does not specify internal backend behavior—such as whether Claude Desktop's Code tab shares the exact CLI dictation backend, or whether ChatGPT/Codex Desktop applies undocumented light post-processing during dictation—we state only documented product behavior without speculation.*

---

## Four Structural Gaps in Daily Engineering Workflows

### 1. Verbatim Dictation & Voice Calls vs. Context-Driven Prompt Rewriting

Built-in voice features split into two camps: **streaming speech-to-text dictation** (transcribing words as spoken) and **two-way live voice calls** (conversational back-and-forth). When dictating real engineering tasks, however, developers rarely speak in clean prose—we pause, think out loud, mix English identifiers into Chinese sentences, and revise parameters mid-sentence (*"set the timeout to 10 seconds—actually wait, make it 15"*).

Even when an app supplies nearby text to improve ASR word recognition, verbatim transcription still dumps every hesitation and retracted clause into your input box for manual cleanup, while two-way voice calls are impractical in quiet offices or when reviewing exact file paths and constraints before sending. `agent-voice-input` pairs dedicated ASR with a fast Stage 2 LLM refiner grounded in your **active Agent dialogue snippets, read-only `git status`, and workspace filenames** (with repo-aware cold start and stable long-session context reuse), turning rough spoken thoughts directly into concise, structured prompts ready to review and send.

### 2. Fragmentation Across Multiple Agents and Everyday Apps

Many engineers work across **Codex**, **Antigravity (`agy`)**, and **Claude Code** side by side while jumping constantly between terminals, IDEs, GitHub PRs in the browser, docs, and chat apps. Relying on built-in voice means juggling incompatible shortcuts (`Space` hold vs. `F5`/`F6` vs. macOS-only `Caps Lock`), inconsistent language support (such as Mandarin failing to transcribe in Claude Code CLI), and CLI vs. desktop feature gaps—then losing voice refinement entirely the moment focus moves to a browser or Slack window.

Because `agent-voice-input` sits at the OS input layer, you build muscle memory around **one hotkey, one personal glossary, and one refinement style** everywhere. When focused on a supported CLI or macOS desktop Coding Agent, it automatically binds that session's live context; when focused on any other app, it falls back seamlessly to general context-safe refinement.

### 3. The Audio Isolation Bottleneck in SSH, WSL 2, and Headless Setups

Coupling microphone capture inside a CLI process creates immediate friction whenever compute moves off the local desktop:
- **Remote SSH & containers**: Claude Code explicitly does not support dictation over SSH, Dev Containers, or Codespaces, and Codex CLI lacks remote audio forwarding. Antigravity provides `agy mic-serve`, yet requires installing `agy` on both machines, keeping a local audio server running, maintaining per-host `ssh -R` reverse tunnels, and streaming ~32 kB/s of uncompressed raw audio over the network.
- **WSL 2 on Windows**: Running Linux CLI voice tools inside WSL typically depends on WSLg PulseAudio routing and extra audio packages, and still cannot dictate globally into native Windows GUI apps.

`agent-voice-input` inverts this architecture: **audio capture, VAD silence trimming, and context selection happen locally on the desktop that owns the microphone** (via native macOS shims, native Windows WASAPI shims from WSL 2, or PulseAudio/PipeWire on Ubuntu GNOME & KDE Plasma), then connect directly to your chosen model or subscription provider—no author servers and no phone-home or analytics. For whitelisted remote SSH boxes, it performs only a lightweight, read-only session context probe over SSH (requiring zero remote packages beyond Python `>= 3.10`) and delivers finished text straight into your terminal or `tmux` pane, with no microphone forwarding or audio tunnels required.

### 4. Evolving Project Vocabulary and Account / Provider Freedom

Internal codenames, domain abbreviations, repo-specific module names, and homophone mishearings are a constant blind spot for generic speech models, yet none of the three built-in voice ecosystems currently expose a user-editable hotword dictionary or phonetic alias map. Built-in voice is also frequently gated behind specific consumer login tiers—excluding direct API keys, cloud enterprise endpoints (Bedrock, Vertex, Foundry), or Google Workspace Business/Enterprise accounts.

`agent-voice-input` treats your vocabulary as a portable, durable asset (`~/.agent-voice-input/hotwords/personal.txt`) with pinned terms, mishearing aliases, and optional **Agent-driven incremental review** of past transcripts. At the same time, Stage 1 ASR and Stage 2 refinement are decoupled across **13 built-in providers** (plus `off`): configure one low-cost ASR key and either bring a Stage 2 API key or reuse your `chatgpt` (official OpenAI OAuth via `auth login`, auto-selected first under `auto`), `codex-cli` (zero-extra-login local `codex app-server`, auto-detected second), or `agy` (`--refiner agy`) subscription for Stage 2 refinement at zero extra refiner API cost.

---

## How It Compares to Local Open-Source ASR & Commercial Dictation Apps

- **Local open-source ASR (`whisper.cpp`, Faster-Whisper, Qwen3-ASR, SenseVoice)**: The right fit if strict 100% offline processing is your top requirement. In practice, lightweight on-device models often struggle with mixed CN–EN code identifiers, mid-sentence self-corrections, and long-session context, while larger local models draw noticeable RAM/VRAM and battery; `agent-voice-input` focuses on cloud ASR + context-aware LLM refinement while exposing an experimental `openai-compatible` loopback interface (`🧪`) for self-hosted endpoints.
- **Commercial AI dictation apps (Typeless, Wispr Flow, Superwhisper)**: Strong choices if you want a managed subscription for OS-wide dictation, personal dictionaries, and general cleanup. Unlike closed-source paid apps (often $8–$15+/month, macOS/Windows-only, and routed through vendor servers), `agent-voice-input` is Apache-2.0 open source with no phone-home or analytics, BYOK or ChatGPT/AGY subscription reuse, Ubuntu desktop & WSL 2 support, and deep binding to live CLI/desktop coding agent sessions, repo `git status`/filenames, and zero-install SSH targets.

---

## When Built-In Voice Is Already Enough

If you work inside a single supported client, prefer hands-free two-way spoken conversation, or only dictate short, straightforward English sentences on a local machine, the built-in voice features in Codex, Antigravity, or Claude may already cover everything you need with zero extra setup. `agent-voice-input` is built for the point where those boundaries start costing daily friction: when you want **quiet, ready-to-send written prompts refined from rambling or bilingual speech, a growing project glossary, flexible API/subscription choices, and one consistent hotkey across multiple agents, WSL 2, Ubuntu desktops, and remote SSH hosts**.
