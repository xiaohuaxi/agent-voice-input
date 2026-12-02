**English** | [简体中文](why-agent-voice-input.zh-CN.md) · [← Back to README](../README.md)

# Why `agent-voice-input`? — Motivation & Ecosystem Comparison

> **Snapshot**: As of December 2026 — compiled strictly from official public documentation, public release notes, and hands-on CLI/desktop client usage.

**Claude Code**, **Codex**, and **Google Antigravity** have all steadily added built-in voice dictation or two-way live voice modes, while `agent-voice-input` operates one layer lower at the **OS input level**—turning messy, bilingual, mid-thought speech into clean written prompts grounded in live repo context across every agent, SSH host, and desktop app.

---

## Ecosystem Capability Matrix (As of December 2026)

Each ecosystem's built-in voice solves real single-tool workflows—especially **Antigravity**, which already ships both CLI/App dictation, Gemini Live voice mode, recent-chat recognition hints, and an official SSH microphone relay. Even so, built-in voice features and an OS-level context-aware input pipeline address fundamentally different problems:

| Dimension | Claude Code<br>*(CLI & Desktop)* | Codex<br>*(CLI & Desktop)* | Antigravity<br>*(CLI & App)* | `agent-voice-input` |
| :--- | :--- | :--- | :--- | :--- |
| **Editable text dictation** | CLI `/voice` *(hold/tap)*; Desktop Quick Entry on macOS 14+ only *(not on Windows)* | Desktop mic button; **none in CLI** *(early experimental dictation removed)* | CLI `F5` / `/voice dictate`; App `Ctrl+M` *(chat & inline comments)* | Global hotkey → context-aware refine → auto-paste or clipboard |
| **Two-way live voice** | Desktop Voice Mode only *(none in CLI)* | CLI `/voice` & Desktop Voice Chat | CLI `F6` / `/voice live` & App Voice mode *(Gemini Live)* | None by design *(built for quiet, reviewable written prompts)* |
| **Context-aware LLM rewrite & self-correction** | **No** *(passes project & branch names as ASR hints only)* | **Not in CLI**; Desktop documents editable transcription *(backend details undisclosed)* | **No** *(App feeds recent chat & cursor text for ASR spelling, not rewriting)* | **Core design** — reads active session & repo files to merge self-corrections into clean instructions |
| **Chinese & mixed CN–EN speech** | **Unsupported in CLI `/voice`** *(20 languages exclude `zh`, falls back to EN)*; Desktop non-EN Voice Mode is Beta | Supported in Desktop dictation & Voice Chat; no CLI dictation | Supported across CLI & App *(with dedicated CJK spacing fixes)* | **First-class** — pair CN–EN ASR (`qwen3-asr-flash`, etc.) with context-aware LLM refinement |
| **Custom & evolving hotword glossary** | None | None | None | **Core design** — `personal.txt` terms, mishearing aliases & Agent-driven transcript review |
| **Remote SSH dev hosts** | **Unsupported** *(documented limit for SSH, Dev Containers & Codespaces)* | **Unsupported** *(requires local audio on the CLI host)* | **Manual relay** *(`agy` on both ends + `mic-serve` + `ssh -R` raw ~32 kB/s audio)* | **Zero-install remote context** — local mic & refine, read-only SSH probe *(Python `>= 3.10` only)* |
| **OS, Linux & WSL compatibility** | macOS, Windows, Linux (`arecord`/`rec`); WSL needs WSLg + manual `sox` PulseAudio packages | Desktop on macOS/Windows only; CLI needs local audio stack *(WSLg on WSL)* | CLI & App on macOS, Windows, Linux & WSL | Native **macOS**, **Windows (WSL 2/3 via host WASAPI)** & **Ubuntu desktop (GNOME & KDE Plasma, Wayland & X11)** |
| **Account & API key freedom** | Requires `claude.ai` login; **blocked on API keys, Bedrock, Vertex & Foundry** | Tied to supported ChatGPT / OpenAI accounts & provider policies | Personal Google accounts only; **blocked on Business/Enterprise & API keys** | **BYOK + subscription reuse** — 13 ASR/LLM providers plus zero-extra-cost local `codex` / `agy` logins |
| **Cross-tool desktop reach** | Claude surfaces only | Codex / ChatGPT surfaces only | Antigravity surfaces only | **OS-wide** — one hotkey & glossary across all CLI/desktop agents, IDEs, browsers & chat apps |

*Note on closed-source desktop clients: Where official documentation does not specify internal backend behavior—such as whether Claude Desktop's Code tab shares the exact CLI dictation backend, or whether ChatGPT/Codex Desktop applies undocumented light post-processing during dictation—we state only documented product behavior without speculation.*

---

## Four Structural Gaps in Daily Engineering Workflows

### 1. Verbatim Dictation & Voice Calls vs. Context-Driven Prompt Rewriting

Built-in voice features split into two camps: **streaming speech-to-text dictation** (transcribing words as spoken) and **two-way live voice calls** (conversational back-and-forth). When dictating real engineering tasks, however, developers rarely speak in clean prose—we pause, think out loud, mix English identifiers into Chinese sentences, and revise parameters mid-sentence (*"set the timeout to 10 seconds—actually wait, make it 15"*).

Even when an app supplies nearby text to improve ASR word recognition, verbatim transcription still dumps every hesitation and retracted clause into your input box for manual cleanup, while two-way voice calls are impractical in quiet offices or when reviewing exact file paths and constraints before sending. `agent-voice-input` pairs dedicated ASR with a fast Stage 2 LLM refiner grounded in your **live Agent dialogue and repository file tree** (with cold-start session priors and 50K-block prefix caching), turning rough spoken thoughts directly into concise, structured prompts ready to send.

### 2. Fragmentation Across Multiple Agents and Everyday Apps

Many engineers work across **Claude Code**, **Codex**, and **Antigravity (`agy`)** side by side while jumping constantly between terminals, IDEs, GitHub PRs in the browser, docs, and chat apps. Relying on built-in voice means juggling incompatible shortcuts (`Space` hold vs. `F5`/`F6` vs. macOS-only `Caps Lock`), inconsistent language support (such as Mandarin failing to transcribe in Claude Code CLI), and CLI vs. desktop feature gaps—then losing voice refinement entirely the moment focus moves to a browser or Slack window.

Because `agent-voice-input` sits at the OS input layer, you build muscle memory around **one hotkey, one personal glossary, and one refinement style** everywhere. When focused on a supported CLI or desktop Coding Agent, it automatically binds that session's live context; when focused on any other app, it falls back seamlessly to general context-safe refinement without losing your clipboard.

### 3. The Audio Isolation Bottleneck in SSH, WSL2, and Headless Setups

Coupling microphone capture inside a CLI process creates immediate friction whenever compute moves off the local desktop:
- **Remote SSH & containers**: Claude Code explicitly does not support dictation over SSH, Dev Containers, or Codespaces, and Codex CLI lacks remote audio forwarding. Antigravity thoughtfully provides `agy mic-serve`, yet requires installing `agy` on both machines, keeping a local audio server running, maintaining per-host `ssh -R` reverse tunnels, and streaming ~32 kB/s of uncompressed raw audio that degrades on high-latency or lossy links.
- **WSL 2 / WSL 3 on Windows**: Running Linux CLI voice tools inside WSL typically depends on WSLg PulseAudio routing and extra audio packages, and still cannot dictate globally into native Windows GUI apps.

`agent-voice-input` inverts this architecture: **audio capture and LLM refinement always happen locally on the desktop that owns the microphone** (via native macOS shims, native Windows WASAPI shims from WSL 2/3, or PulseAudio/PipeWire on Ubuntu GNOME & KDE Plasma). For whitelisted remote SSH boxes, it performs only a lightweight, read-only session context check over SSH (requiring zero remote packages beyond Python `>= 3.10`) and injects finished text straight into your terminal or `tmux` pane—zero audio tunnels, zero packet-loss dropouts.

### 4. Evolving Project Vocabulary and Account / Provider Freedom

Internal codenames, domain abbreviations, repo-specific module names, and homophone mishearings are a constant blind spot for generic speech models, yet none of the three built-in voice ecosystems currently expose a user-editable hotword dictionary or phonetic alias map. Built-in voice is also frequently gated behind specific consumer login tiers—excluding direct API keys, cloud enterprise endpoints (Bedrock, Vertex, Foundry), or Google Workspace Business/Enterprise accounts.

`agent-voice-input` treats your vocabulary as a portable, durable asset (`~/.agent-voice-input/hotwords/personal.txt`) with pinned terms, mishearing aliases, and optional **Agent-driven incremental review** of past transcripts. At the same time, Stage 1 ASR and Stage 2 refinement are fully decoupled across **13 providers**: bring any supported API key, or reuse an existing local `codex` or `agy` CLI subscription for Stage 2 refinement at zero extra API cost.

---

## When Built-In Voice Is Already Enough

If you work inside a single supported client, prefer hands-free two-way spoken conversation, or only dictate short, straightforward English sentences on a local machine, the built-in voice features in Claude, Codex, or Antigravity may already cover everything you need with zero extra setup. `agent-voice-input` is built for the point where those boundaries start costing daily friction: when you want **quiet, ready-to-send written prompts refined from rambling or bilingual speech, a growing project glossary, flexible API/account choices, and one consistent hotkey across multiple agents, WSL 2/3, Ubuntu desktops, and remote SSH hosts**.
