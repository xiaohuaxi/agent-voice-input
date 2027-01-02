**English** | [简体中文](guide.zh-CN.md)

# User Guide, Compatibility Matrix, Hotwords & Troubleshooting

## Support & Verification Matrix

**Status Legend**:
- `✅` **Verified on hardware**: Used daily or verified end-to-end on real devices.
- `🧪` **CI & unit-tested (seeking field reports)**: Dedicated adaptation covered by offline unit tests or automated CI checks (real `tmux`, real `sshd`, `mac_shim`/`win_shim` self-checks)—feedback welcome to light up `✅`.
- `⚪` **Generic fallback**: Works out of the box under default `hotkey.scope = "all"` with refined paste and window-locked anti-crosstalk, without app-specific context.

| Category | Target | Status | Scope, Delivery & Boundaries |
| :--- | :--- | :---: | :--- |
| **Host OS** | **macOS** *(Apple Silicon / Intel)* | `✅` | Daily driver; native `mac_shim` HUD capsule + system microphone |
| **Host OS** | **Windows + WSL2** | `✅` | Daily driver; `win_shim` native WASAPI capture + Per-Monitor V2 HiDPI capsule |
| **Host OS** | **Native Windows** *(Windows 10/11, no WSL 2)* | `🧪` | Full M0–M3 support without WSL 2: local global Right Ctrl daemon, native WASAPI capture & Per-Monitor V2 HiDPI capsule, zero-UAC `install-service` autostart, Windows Terminal / PowerShell / desktop IDE & Agent read-only session routing (`integrate`), plus API keys, ChatGPT OAuth, and local `codex-cli` / `agy` refiners (`windows-latest` CI verified, seeking field reports) |
| **Host OS** | **SSH Remote Linux Host** | `✅` | Zero-install remote probe (Python `>= 3.10` only) + local crosstalk blocking; Ubuntu CI real `sshd` E2E |
| **Host OS** | **Ubuntu Desktop** *(GNOME & KDE Plasma 5/6)* | `🧪` | Ubuntu 22.04 / 24.04 LTS headless CI-verified, forward-compatible with 26.04 LTS (Wayland & X11); PulseAudio/PipeWire capture, `hotkey setup` (`F9` / `Shift+F9`), `🔴` desktop notifications; bound `tmux` pane (`Alt+V`) gives exact repo context & zero-clipboard direct paste; X11 `F9` auto-pastes with clipboard restore; Wayland `F9` copies via `wl-copy` |
| **Host OS** | **Headless Linux** | `—` | No local hotkey daemon; supports one-shot file transcription (`once --file <wav> --dry-run` — still calls your configured cloud ASR/refiner provider; `--dry-run` only skips pasting) and zero-install SSH remote targets |
| **Terminal** | **macOS Ghostty** | `✅` | JXA (`stdin`) zero-clipboard direct injection + same-split `tmux` pane anti-crosstalk + zero-hook full context *(Codex / Claude Code / AGY CLI hardware-verified)* |
| **Terminal** | **Windows Terminal (WSL2)** | `✅` | `win_shim` transient clipboard + shortcut paste (preserves clipboard) + same-window tab anti-crosstalk + hook/`tmux` precision context *(Codex / Claude Code / AGY CLI hardware-verified)* |
| **Terminal** | **Local & Remote `tmux`** | `✅` | **macOS** & **Linux bound `tmux` pane**: zero-clipboard direct injection / **WSL2**: `win_shim` transient clipboard + paste; process tree isolated by focused pane; Linux & macOS CI real `tmux` E2E |
| **Terminal** | **Other Built-in Terminals & Dedicated SSH Clients** | `🧪` | Built-in paste-chord routing, anti-crosstalk & client rules (see list below); other CLI agents (OpenCode, Aider, etc.) fall back to workspace `git`/filenames |
| **Desktop App** | **Antigravity / AGY Desktop** | `✅` *(macOS)* / `🧪` *(Windows)* | Hardware-verified on macOS for **Antigravity 2.0 standalone desktop** (read-only `conversation_summaries.db` + title matching, workspace `git`/filenames + `brain/` incremental cache, thread switching); legacy VS Code Fork also supported *(WSL2 scans WSL paths only)* |
| **Desktop App** | **ChatGPT / Codex Unified Desktop** | `✅` *(macOS)* / `🧪` *(Windows)* | Hardware-verified on macOS (`com.openai.codex`): reads `~/.codex/sqlite/codex.db` + `~/.codex/sessions/*.jsonl` read-only to promote local repo tasks to `agent` mode, keeps cloud ChatGPT chats in `general` mode, and re-verifies same-window thread switching; Windows (`ChatGPT.exe` / `Codex.exe`) provides refined paste & anti-crosstalk |
| **Desktop App** | **Claude Desktop** | `✅` *(macOS)* / `🧪` *(Windows)* | Hardware-verified on macOS (`com.anthropic.claudefordesktop`): **Code & Cowork** local session binding (bounded read-only `AXWebArea` probe, `Claude`/`Claude-3p` metadata scan, `50K` cache, pre-paste thread check), while cloud Chat stays in `general` mode; Windows `Claude.exe` provides refined paste & anti-crosstalk |
| **Desktop App** | **Grok Bot** | `✅` *(macOS)* | Hardware-verified on macOS (`com.anysphere.sand`): read-only local persistence binding promotes active conversations to `agent` mode with `50K` incremental replica cache and pre-paste bot/account switch verification, and safely falls back to `general` mode on empty conversations |
| **Desktop App** | **Other Desktop IDEs** | `🧪` | IDEs (**VS Code**, **Cursor**, **Windsurf**, **JetBrains**, **Zed**, etc.) run as `coding_gui` with workspace `git`/filenames; running CLI agents inside an IDE's integrated terminal is also treated as `coding_gui` (skips CLI `sync_session` and integrated terminal splits) |
| **Desktop App** | **Any Other Desktop App** *(browsers, IM, notes, email)* | `⚪` | Works out of the box under default `hotkey.scope = "all"` in `general` mode (personal hotwords only, refined paste + window-locked anti-crosstalk) |

<details>
<summary><b>Built-in Terminals & Dedicated SSH Clients (<code>🧪</code>)</b></summary>

- **macOS Terminals**: `Terminal.app` & `iTerm2` (`tty` tab matching & zero-prompt iTerm2 Automation), plus `WezTerm`, `Kitty`, `Alacritty`, `Warp`, `Hyper`, `Rio`, `Tabby` (process-tree / title routing)
- **Linux Terminals**: `GNOME Terminal`, `Ptyxis / Console`, `Konsole`, `Ghostty`, `Kitty`, `Alacritty`, `WezTerm`, `Foot`, `xterm` *(headless CI verified on Ubuntu 22.04 / 24.04 across GNOME & KDE Plasma; zero-clipboard direct paste applies to bound `tmux` panes)*
- **Windows Terminals**: `WezTerm`, `Alacritty`, `Ghostty`, `Tabby`, `Hyper`, `Rio`, `Warp`, `Mintty`, `PuTTY`, `KiTTY`
- **Dedicated SSH Clients**: `MobaXterm`, `Xshell`, `WindTerm`, `SecureCRT`, `Termius`, `Electerm`, `FinalShell`, `RoyalTS`

</details>

---

## Platform Details (macOS, Windows Native & WSL 2, and Ubuntu Desktop)

### macOS (`Ghostty`, `tmux` & Other Terminals)

- **Native Retina HUD & Delivery**: Compiles and caches native `mac_shim` via `/usr/bin/swiftc` (first run ~5–15s) for `RCommand` / `RControl` / `ROption` / `Fn` tap or `ptt` hold, remote-desktop hotkey yielding (`Windows App`, `Screen Sharing`, Parsec, VMware/Parallels), and Retina capsule rendering. Injects directly in **macOS Ghostty** and **macOS `tmux`** without touching your clipboard; other apps lock onto the origin window ID and paste via native `CGEvent` `Cmd+V` with clipboard snapshot/restore.
- **Zero-Hook Tab/Split & `tmux` Binding**: Reads Ghostty split `tty`/`cwd`, `Terminal.app` (`🧪`) selected tab `tty`, `iTerm2` (`🧪`, Automation preflight with PTY fallback), or child PTY trees (plus active `tmux` pane) to bind `codex`, `claude`, or `agy` sessions. Audio input defaults to system mic (`[audio] macos_device = "default"`).
- **Minimal TCC Permissions**: All TCC permissions belong to the **GUI terminal app that runs `agent-voice-input start`** (restarting from another terminal requires re-granting).
  - **Microphone** (required, for `ffmpeg`).
  - **Automation → Ghostty** (or **Terminal** / **iTerm2** for exact `tty`).
  - **Accessibility** (required for `Cmd+V` paste into desktop GUI apps / non-Ghostty terminals outside `tmux` and reading window titles/session bindings in third-party terminals & desktop apps; not needed inside Ghostty or `tmux`).
  - **Input Monitoring** is **not required** for modifier hotkeys (`RControl` / `RCommand` / `ROption` / `Fn`).

### Windows (Native & WSL 2, Including Remote Desktop & `tmux`)

- **Native Windows (No WSL 2 Required, `🧪`)**: Runs directly on Windows 10/11 (`%LOCALAPPDATA%\agent-voice-input`, loopback TCP `win_shim` bridge, zero-UAC `install-service` login autostart) with Windows Terminal / PowerShell / desktop IDE & Agent read-only session routing (`agent-voice-input integrate`), plus API keys, official ChatGPT OAuth, and local `codex-cli` / `agy` refiners (native `.exe`/`.com` and verified npm `cmd-shim` unwrapping with anti-BatBadBut fail-closed validation and Win32 Job Object process-tree cleanup).
- **Global Scope, Remote-Desktop Yielding & HiDPI Capsule**: Isolated Right Ctrl tap toggles recording across terminals, IDEs, and desktop apps (`hotkey.scope = "all"`, or `"coding"` / `"terminals"`; chords like `RControl+C` pass through untouched) with a Per-Monitor V2 HiDPI capsule. Remote desktop / VM clients (`mstsc`, `vmconnect`, Parsec, RustDesk, etc.) automatically yield triggers (`yield_remote_desktop = true`; bare `msrdc` stays unblocked for Win11 WSLg—non-WSLg AVD / Windows 365 users can add `ignore_apps = ["msrdc"]`). Even inside `tmux`, WSL2 delivers via `win_shim` transient clipboard snapshots + per-process paste shortcuts (`Ctrl+V`, `Ctrl+Shift+V` for WezTerm/Alacritty/Ghostty/Tabby/Hyper/Rio/Warp/WindTerm/SecureCRT/Termius/Electerm, `Shift+Insert` for mintty/PuTTY/KiTTY/MobaXterm/Xshell) without clobbering existing clipboard contents.
- **Native WASAPI Capture**: Resident `win_shim` captures 16 kHz audio via Windows WASAPI, avoiding WSLg `RDPSource` zero-packet deadlocks; start/stop beeps default to off to avoid RDP audio wake-up lag. First compilation + Defender scan takes ~15–60s+.
- **Zero-Config `tmux` & Terminal Hooks**: On WSL 2, tracks active `tmux` panes without editing `~/.tmux.conf`, and `agent-voice-input integrate` is only needed when running multiple standalone non-`tmux` windows in the **same directory**. On **native Windows**, `agent-voice-input integrate` is recommended to install the PowerShell `$PROFILE` prompt title reset and CLI OSC 2 hooks (see [`integrations/README.md`](../integrations/README.md)).

### Ubuntu Desktop (GNOME & KDE Plasma 5/6, Wayland & X11)

- **No-Root Desktop Shortcuts & Notifications**: Verified in headless CI on **Ubuntu 22.04 / 24.04 LTS** and forward-compatible with **26.04 LTS** (`🧪`). Register global shortcuts with `agent-voice-input hotkey setup` (or `init --setup-hotkey`; pass `--no-setup-hotkey` to skip prompts in non-interactive shells)—defaults to `F9` toggle / `Shift+F9` cancel via GNOME `gsettings` or KDE Plasma `kglobalaccel` D-Bus (note: on KDE, global `F9` shadows Dolphin's in-app `F9`; change anytime with `--binding "Meta+Shift+V"`). Recording status renders via non-blocking `🔴` desktop notifications (`gdbus`).
- **Three Delivery & Context Tiers**:
  - **Bound `tmux` pane (`Alt+V` in `~/.tmux.conf`)**: Works on both Wayland and X11 with exact repo/session context and zero-clipboard `tmux paste-buffer` direct paste.
  - **X11 global `F9`**: Uses `xprop` + `/proc` window routing and auto-pastes via `xclip` + `xdotool` with bounded clipboard restore.
  - **Wayland global `F9`**: Runs fail-closed in `general` mode and copies via `wl-copy` for manual paste.
- **Audio & Host Packages**: Captures via PulseAudio / PipeWire-Pulse (`ffmpeg`, `[audio].linux_source = "default"`, skips `*.monitor` loopback sources). Install `ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin` on Wayland, or `ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin` on X11.

---

## Hotwords & Agent-Assisted Vocabulary

Keep your personal names, project brands, and recurring ASR mishearings in `~/.agent-voice-input/hotwords/personal.txt` (locate via `agent-voice-input hotwords path`; hot-reloads automatically; directory-fd `flock` leaves zero `.lock` files):

- **Starter vocabulary & dotfiles symlink**: First `agent-voice-input init` seeds ~18 common AI/developer starter terms (editable and removable; never overwritten even by `init --force`). To sync across machines via dotfiles, **symlink the `hotwords/` directory** rather than `personal.txt` itself (single-file symlinks are rejected):
  - *Before first `init`*: `mkdir -p ~/.agent-voice-input && ln -s ~/.dotfiles/avi-hotwords ~/.agent-voice-input/hotwords`
  - *After `init` already created `hotwords/`*: back up/merge `personal.txt` into `~/.dotfiles/avi-hotwords/`, remove local `~/.agent-voice-input/hotwords`, then run `ln -s ~/.dotfiles/avi-hotwords ~/.agent-voice-input/hotwords` (running `ln -sfn` while `hotwords/` is still a real directory creates a nested link inside it).
- **Pinning (`!`) & mishearing aliases (`<-`)**: Prefix critical terms with `!` (`!Antigravity` or `agent-voice-input hotwords add Antigravity --pin`). Add mishearing aliases with `CanonicalTerm <- mishearing1, mishearing2` or `agent-voice-input hotwords add Harness --alias 哈尼斯,哈尼思` (max 5 aliases per entry; single-char aliases rejected; only 2-char pure-ASCII aliases warn, while 2-char non-ASCII aliases such as Chinese pass by default; ambiguous aliases shared by multiple terms are hidden automatically while keeping both canonical terms). Stage 1 receives canonical terms only; Stage 2 / single-hop uses aliases to fix stubborn mishearings.
- **Rejection list (`suppress.txt`) & `# keep` comments**: Optionally keep permanently rejected terms (`CommonWord`) or targeted dangerous aliases (`Claude Code <- 克的, 考的`) in `~/.agent-voice-input/hotwords/suppress.txt` (syncs alongside `personal.txt` via the `hotwords/` symlink; not loaded into ASR/refiner prompts, and when default inline voice hotword commands are enabled, voice-triggered additions perform a lock-scoped read-only check against `suppress.txt` to skip blocked entries without auto-writing `suppress.txt`; `agent-voice-input hotwords check` surfaces conflicts as non-fatal `[SUPPRESS WARN]` notices). Annotate low-frequency personal names or protected terms in `personal.txt` with an inline `# keep` comment (e.g., `ZhangMing # keep family`) so dormant-term review workflows recognize and exempt them from pruning suggestions.
- **Decoupled Stage 1 & Stage 2 budgets**:
  - **Stage 1 ASR**: Orders entries by tier (`!pinned` → `aliased` → `plain`, preserving file line order within each tier). In `general` mode, 100% of quota goes to personal terms; in `agent` mode, at least 30% of slots are reserved for dynamic repo/session terms with overflow refill (DashScope **150 terms / 1,800 chars**, Doubao **50 / 1,000**, OpenAI `keywords[]` **50**, OpenRouter `keyterms` **1,000** on `microsoft/mai-transcribe-2.5` / **50** on other verified models / omitted on unverified models, Whisper **35 / 353**; `deepseek-asr` relies on Stage 2).
  - **Stage 2 / Single-Hop Block 0 (`<vocabulary_hints>`)**: Selects up to **350 items / 3,000 chars** in the same priority-tier order (`!pinned` → effective `<-` aliased → plain, preserving top-to-bottom file order) across both `agent` and `general` modes. Inspect live budgets anytime via `agent-voice-input hotwords list [--json]`.
- **Two rules for your Agent**: **always show the diff and wait for confirmation before editing `personal.txt`**, and **never guess mishearing aliases up front—only add `<-` after observing a real ASR mistake**.

```text
# 1. Bootstrap from scratch (canonical terms only)
Read my recent projects, READMEs, and specs to draft a clean flat list of proper nouns I actually speak aloud for ~/.agent-voice-input/hotwords/personal.txt (use `!` only for top-priority terms). Do not guess mishearing aliases; show me the diff first and write only after I confirm.

# 2. Fix a real mishearing on the spot
Voice input just misheard "Harness" as "哈尼斯". Add a mishearing alias with `agent-voice-input hotwords add Harness --alias 哈尼斯` (show me the change first).

# 3. Periodic cleanup & prioritization
Run `agent-voice-input hotwords list --json`, prune low-frequency or stale entries if we are near Stage 1/2 budgets, pin my highest-frequency cross-project terms with `!`, and show me the diff before applying.
```

For periodic AI-driven incremental review from real transcripts and sessions (with `suppress.txt` and `# keep` protection), see [architecture/hotwords.md](architecture/hotwords.md).

### Managing Hotwords by Voice (Inline Voice Commands)

When `[hotwords] inline_commands = true` (enabled by default) and Stage 2 text refinement is active, you can update `~/.agent-voice-input/hotwords/personal.txt` directly by voice in **any language**—without switching windows or editing files by hand:

- **Five supported voice operations**:
  | Operation | What it does | Example voice command (EN / ZH) |
  | :--- | :--- | :--- |
  | `add_term` | Adds a new canonical term (preserves existing casing if already listed) | *"add KestrelDB to hotwords"* / *"把 KestrelDB 加进个人词库"* |
  | `add_alias` | Maps a recurring ASR mishearing (`Term <- alias`) | *"map 'koffka' to Kafka in hotwords"* / *"把卡夫卡识别成 Kafka 记进词库"* |
  | `set_case` | Updates capitalization in place while preserving `!`, `<-` aliases, and `# keep` (upserts if absent) | *"change FooBar to lowercase in hotwords"* / *"把词库里的 FooBar 改成全小写"* |
  | `remove_term` | Deletes an unprotected entry | *"remove OldTool from hotwords"* / *"从词库里删掉 OldTool"* |
  | `remove_alias` | Deletes a specific mishearing alias (allowed even on `!` / `# keep` entries) | *"remove alias 'koffka' from Kafka in hotwords"* / *"把热词库里 Kafka 的卡夫卡别名删掉"* |
- **Natural dictionary phrasing**: Supports natural English phrasing (*hotwords*, *personal dictionary*, *glossary*) and five common Chinese colloquial references (*词库*, *个人词库*, *默认词库*, *热词库*, *术语库*).
- **Three usage patterns**:
  - **Standalone command**: A valid standalone command (`>= 1` surviving op) updates `personal.txt`, never pastes or touches the clipboard, and shows a HUD toast. If every op in a batch is rejected by guardrails (e.g. `conflict`, `ungrounded`, or `short_ascii_alias`), the utterance safely falls back to normal dictation delivery so speech is never swallowed and shows a non-intrusive amber notice.
  - **Mixed utterance**: Strips only the dictionary-update clause and pastes your clean prose intact (e.g., *"check the config, and by the way add KestrelDB to hotwords"*).
  - **Cross-turn correction** *(180s / last 2 turns in the same scope, in-memory only)*: Immediately fix a mishearing from the previous turn (e.g., *"the last one wasn't X, it's Y — add it to hotwords"*).
- **What triggers vs. what stays normal dictation**:
  - **Triggers**: Explicit dictionary intent—*"change FooBar to lowercase in hotwords"*, *"把默认词库里的 FooBar 改成全小写"*.
  - **Does NOT trigger** *(pasted intact as ordinary text)*: Bare casing remarks without dictionary intent (*"FooBar should be lowercase"* / *"FooBar 应该是小写"*), recipient-facing typo clarifications (*"sorry, I meant FooBar"* / *"刚才打错了，我说的是 FooBar"*), or code/config discussions mentioning built-in dictionaries.
- **Protection, feedback & scope**:
  - `!`-pinned and `# keep` entries are protected from voice `remove_term` (`remove_alias` and `set_case` remain allowed without stripping protection); `suppress.txt` blocks voice additions and is never written by voice.
  - Toast feedback follows `[ui].language` (`zh` / `en`): batches with any successful mutation (including partial-success mixed batches) show the green `"done"` state, pure non-fatal guardrails/skips with no applied mutation (`protected`, `suppressed`, `not_found`, `conflict`, `ungrounded`, `short_ascii_alias`, `lock_busy`, `secret_blocked`) use the non-centered amber warning state, and error alerts are reserved strictly for genuine write failures.
  - **Active scope**: Works only during **Stage 2 text refinement** (both `agent` and `general` modes). Inactive under default single-hop multimodal ASR (unless `refiner.force_on_single_hop = true` is explicitly set on a non-`codex-cli`/`agy` channel) or `refiner.provider = "off"`. Set `[hotwords] inline_commands = false` to disable.

---

## Advanced Configuration, Archiving & CLI Flags

- **App home (`~/.agent-voice-input/`)**: `config.toml`, `.env`, `auth/chatgpt.json` (when signed in via `auth login`), `hotwords/personal.txt`, `general/history.json` (rolling `general`-mode dictation context, enabled by default), and opt-in `audio/` & `transcripts/` all live under `~/.agent-voice-input/` (override via `AGENT_VOICE_INPUT_HOME`). `init` writes a default-ignore `.gitignore` tracking only `hotwords/`; `init --force` overwrites only `config.toml` while preserving `.env`, `auth/`, `hotwords/personal.txt`, and `.gitignore`.
- **Provider-first defaults & HUD locale**: Leave `model = ""` to use each provider's default; overriding `provider` via CLI without `--*-model` resets to the new provider's default. `ui.language` accepts `"auto"`, `"zh"`, `"en"`, and BCP 47 tags (`"zh-CN"`, `"en-US"`).
- **Two-stage vs. single-hop (`asr.api`, `asr.doubao_resource_id`)**: `"auto"` routes dedicated STT models (`qwen3-asr-flash`, `doubao`, `deepseek-asr`, `whisper-*`, `*-transcribe`, `SenseVoiceSmall`) to Stage 1 + Stage 2, and routes local CLI native audio (`codex-cli` and explicit opt-in `agy`: `32 kbps` MP3 up to `610s` when `ffmpeg` succeeds, or `180s` serial WAV fallback when `ffmpeg` is absent or MP3 encoding fails, always serial; pure single-hop with `refiner.force_on_single_hop = true` rejected), native `gemini`, DashScope `qwen*-omni*`, official OpenAI `gpt-audio-1.5` / `gpt-audio-mini`, and explicit `asr.api = "chat-completions"` to single-hop (50K `<session_reference_log>` blocks, in-memory `64 kbps` MP3 for `>= 3s` clips and `610s` cap on non-`codex-cli`/`agy` single-hop; skips Stage 2 unless `refiner.force_on_single_hop = true` on non-`codex-cli`/`agy` channels). DeepSeek official ASR supports `asr.api = "auto"` only.
- **Stage 2 protocol, reasoning budget & opt-in Fast mode (`refiner.api`, `effort`, `fast`, `session_max_turns`)**: `refiner.api = "auto"` uses stateless HTTP `/responses` (`store=false`, `stream=true`) for `chatgpt` (official OpenAI OAuth, alias `codex`) and official `openai` (`api.openai.com`), local `codex app-server` stdio JSON-RPC for `codex-cli`, `agy acp` stdio JSON-RPC for `agy`, `:generateContent` for `gemini`, and `/chat/completions` elsewhere. `asr.effort` and `refiner.effort` default to `""` (`"low"` for `chatgpt`, `codex-cli`, `openai`, `agy`, and `openrouter` refinement as well as `codex-cli` and `agy` single-hop audio—`"none"` when `model = "gpt-6-luna"` is explicitly set on `chatgpt` / official `openai`—and `"none"` for other Stage 1 single-hop and other Stage 2 providers) and accept `"default"` or `"none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"`. `refiner.fast` defaults to `false` (strict boolean, user opt-in only): when manually set to `true`, `codex-cli` passes turn-scoped `serviceTierForTurn = "priority"` on `turn/start` only (never editing `~/.codex/config.toml`, never passing `-c service_tier` or changing `thread/start`), while `chatgpt` OAuth and official OpenAI `/v1/responses` pass `service_tier = "priority"` strictly to official `https://api.openai.com/v1/responses` (rejected for unsupported explicit providers including `agy`, custom `base_url`, or `chat-completions`; under `auto`, active only when resolved to a supported channel). For `agy` **Stage 2 text**, `refiner.session_max_turns = 0` rotates naturally on 200K eviction or vocabulary changes, whereas **`agy` audio single-hop** enforces bounded session reuse (at most `8` turns, `600s` cumulative audio, and `600s` idle TTL, rotating before exceeding `600s` and isolating single `> 600s` clips); for `codex-cli`, threads cap at 20 turns (or a smaller positive `session_max_turns`) and `120K` input tokens.
- **Extra instructions, prefix caching & cold-start fallback**: Append custom preferences via `refiner.extra_instructions` (max 20 items / 2,000 chars; both two-stage and single-hop). Dialogue up to `context_max_chars = 200000` is evicted in `50K` sealed prefix blocks ahead of `<workspace_git_status>` and `<asr_draft_to_clean>`. When an identified coding session starts empty/short, `cold_start_fallback` controls same-directory history reuse: `"auto"` supplements Stage 1 hotwords and prepends one frozen `<= 40K` `<prior_session_reference>` block from recent same-directory sessions, `"hotwords"` supplements Stage 1 hotwords only, and `"off"` disables cold-start history fallback. See [architecture.md](architecture.md), [architecture/context-routing.md](architecture/context-routing.md), and [architecture/refiner-and-caching.md](architecture/refiner-and-caching.md) for architecture details.
- **`general` mode recent dictation context (`[refiner.general_history]`, enabled by default)**: Enabled by default (`enabled = true`, `persist = "always"`). Stores confirmed pasted `general`-mode outputs (skipping any entry matching secret patterns across all modes) and attaches them as read-only `<personal_dictation_log>` prefix-cached chunks (`chunk_chars = 10000`, `500..max_chars`; `max_chars = 40000`, `1000..200000`) to your configured **Stage 2 refiner**—and, as the explicit local-CLI single-hop exceptions, seeds them on cold `:audio` thread/session creation for **`codex-cli` and `agy` native audio single-hop** (warm turns reuse the `:audio` session cache without resending, `eviction_epoch` changes trigger cold rebuild, confirmed pasted outputs write back under the shared `codex-cli` / `agy` provider fingerprint, and any secret-bearing output immediately evicts and closes/unsubscribes the `:audio` session). Strictly isolated from `agent` coding sessions, Stage 1 STT, and all other single-hop ASR providers (such as `gemini`). Disk persistence is controlled by `persist = "always" | "on_exit" | "off"` (default `"always"`), storing a gitignored `0600` receiver-isolated snapshot at `~/.agent-voice-input/general/history.json` (`"always"` persists per committed utterance, `"on_exit"` writes only on daemon exit and removes the file immediately after startup load, and `persist = "off"` switches to pure in-memory mode cleared on daemon restart; set `enabled = false` to disable completely and remove any residual snapshot on next start). Official `chatgpt` OAuth automatically isolates snapshots by account, and HTTP API-key providers isolate by provider, endpoint (`base_url`), and OpenRouter upstream vendor (without keying on raw API keys); by contrast, local CLI channels (`codex-cli` and `agy`) stay lazy at daemon startup and isolate at the provider level only—if you switch your local `codex` or `agy` login account on the same machine and want immediate isolation from older general history, first fully stop the daemon (`agent-voice-input stop`, waiting for shutdown flush to complete), delete `~/.agent-voice-input/general/history.json`, then switch your login account and start the daemon again (switching to `persist = "off"` also requires restarting the daemon to clear the current in-memory history). `scope = "global"` (default; recommended for `agy` Stage 2 text) shares confirmed pasted text across non-coding apps (so text pasted in one general app may be sent to Stage 2 or `codex-cli`/`agy` audio while dictating in another); `scope = "app"` isolates buckets by `bundle_id` / process name (never window titles; **`agy` Stage 2 text** cold-starts every turn in `app` scope, whereas both **`codex-cli` and `agy` audio single-hop** maintain per-app `:audio` sessions). For `provider = "agy"`, keep `max_chars <= ~50000` for CJK (~52K CJK cold-build ceiling under AGY's 175KB UTF-8 guard).
- **Opt-in cross-platform deferred auto-paste (`[delivery].deferred_paste_timeout_sec`)**: Disabled by default (`0`; allowed values `0` or `10..600` seconds). Buffers `focus_changed` utterances in an in-memory per-target FIFO mailbox (`<= 4` targets, `<= 4` items/target, `<= 8` total, independent dual-clock TTL + LRU eviction) for **macOS single-instance Ghostty (`surface_id`) / `tmux` panes** (zero-clipboard direct delivery + conditional residual-clipboard cleanup), **macOS single-instance session-bound Grok Bot (`com.anysphere.sand`)** (`no_fallback_write` `Cmd+V` auto-paste with `2.5s` guarded clipboard restore/clear; requires a concrete bound conversation and does not enforce brittle Electron AX input-box role checks), and **Windows / WSL 2 terminals & dedicated SSH clients** (`no_fallback_write` auto-paste with `1.2s` restore window). Delivery pauses while recording, deduplicates manual pastes by shim `fallback_id` (so cross-window dictation or copying unrelated items never cancels other waiting slots), and disarms on cancel, sleep/lock, or timeout. **Boundaries**: (1) Even when deferred auto-paste is disabled (`0`) or on unsupported platforms (Linux, generic GUI apps), consecutive cross-window clipboard fallbacks keep only the latest utterance's clean plain text and no longer concatenate prior unpasted text across windows; (2) on macOS Grok Bot, deferred auto-paste arms only when a single instance is bound to a concrete conversation (unselected Home/New Chat views and other desktop apps fall back to the clipboard with a manual-paste hint) and relies on window/session identity plus keyboard/mouse idle gates rather than Electron AX input-box focus checks; (3) on Windows Terminal, generic bare-shell tab titles without session/tab/project context (such as `Windows PowerShell`, `bash`, or `Ubuntu-24.04`) fall back to the regular clipboard instead of entering deferred auto-paste, and identical non-generic titles across two tabs in the same window cannot be distinguished automatically—run `agent-voice-input integrate` so official CLI hooks embed `[#token]` title fingerprints, or give tabs distinct titles.
- **Retries, silence trimming & opt-in local archive (`[audio]`, `max_retries`, `[archive]`)**:
  - `[audio].silence_trim = "balanced" | "conservative" | "off"` compresses long thinking pauses before upload; recordings up to 10 minutes auto-split at pauses (`> 5 min` on OpenRouter, `> 115s` on DeepSeek, `> 3 min` on other two-stage STT providers and `codex-cli`/`agy` WAV fallback when `ffmpeg` is absent or MP3 encoding fails [always serial `1` chunk at a time], `> 610s` on single-hop providers including `codex-cli` and `agy` with `ffmpeg` `32 kbps` MP3, up to `2` concurrent chunks elsewhere); failed/cancelled-in-flight clips stash (`0600`, 24h TTL, max 10) in `failed/` — inspect with `agent-voice-input retry --list`, copy persistently to clipboard by default with `agent-voice-input retry 1` (pass `--paste` to auto-paste into the active window, `--no-paste` to stay clipboard-only, or `--dry-run` to view without clipboard/paste; calls your configured cloud provider and appends to `transcripts/` when `archive.save_transcripts = true`).
  - Both stages default to `max_retries = 2` (`0..10`) under `timeout_sec` with a 9s connect/TLS cap; for single-hop providers (`gemini`, `codex-cli`, `agy`, and multimodal chat-audio) with `timeout_sec >= 10s`, clips longer than `60s` automatically scale per-chunk budget to `max(timeout_sec, 60 + audio_sec * 0.25)` (for example, `210s` for a 10-minute clip). For chunked HTTP Stage 1 providers, `timeout_sec` is a per-chunk request-and-retry budget excluding local pre-compression and multi-chunk queue wait; for `codex-cli` and `agy`, local MP3 pre-compression shares the chunk's budget (and if MP3 encoding fails on `> 180s` audio, the outer chunking pipeline automatically re-splits at `180s` and sends chunks serially with independent budgets). Stage 1 HTTP 429 serializes requests during cooldown (honoring `Retry-After`) and allows up to `max(max_retries, 5)` bounded retries within that per-chunk `timeout_sec` budget when `max_retries > 0`.
  - Under `[archive]` (both off by default, `0700` dirs / `0600` files, excluded by `.gitignore`, surfaced as `Archive:` in `status`/`doctor`/`start`): `save_transcripts = true` appends **16-field** JSONL records (ASR draft, final text, and flat metadata including `agent`, `agent_session_id`, `version`, and `build_id`, backward-compatible with legacy 12/14-field entries—never context/hotwords/secrets) to `~/.agent-voice-input/transcripts/YYYY-MM.jsonl`; `save_audio = true` archives voiced clips as `16 kHz` `64 kbps` MP3s to `~/.agent-voice-input/audio/<id>.mp3` (`audio_max_count = 1000`, `0` = unlimited). Transcripts, audio, and `diag.jsonl` share the same short utterance ID (`YYYYMMDD-HHMMSS-<4hex>`).

### Runtime CLI Override Flags

| CLI Flag | Description |
| :--- | :--- |
| `--config PATH` | Path to `config.toml` or `config.json` (also supports `AGENT_VOICE_INPUT_CONFIG` and `AGENT_VOICE_INPUT_HOME`) |
| `--asr`, `--asr-provider` | Stage 1 provider (`auto`, `codex-cli`, `agy`, `dashscope`, `doubao`, `deepseek`, `openai`, `gemini`, `groq`, `openrouter`, `siliconflow`, `openai-compatible`; aliases `volcengine`/`volc` → `doubao`, `bailian` → `dashscope`) |
| `--asr-model`, `--asr-api`, `--asr-effort` | Stage 1 upstream model ID, protocol (`auto`, `audio-transcriptions`, `chat-completions`), and thinking budget |
| `--refiner`, `--refiner-provider` | Stage 2 provider (`auto`, `chatgpt`, `codex-cli`, `agy`, `deepseek`, `dashscope`, `volcengine`, `openrouter`, `gemini`, `openai`, `groq`, `siliconflow`, `openai-compatible`, `off`; aliases `codex` → `chatgpt`, `doubao`/`volc`/`ark` → `volcengine`, `bailian` → `dashscope`) |
| `--refiner-model`, `--refiner-api`, `--refiner-effort`, `--effort` | Stage 2 upstream model ID, protocol (`auto`, `chat-completions`, `responses`), and thinking budget |

*(Environment variables are reserved for API credentials, bootstrap paths `AGENT_VOICE_INPUT_HOME` / `AGENT_VOICE_INPUT_CONFIG` / `AGENT_VOICE_INPUT_RUNTIME_DIR`, and low-level runtime/diagnostic hooks; ordinary options live in `config.toml`.)*

---

## Daily Operations & FAQ

### Auto-Start, Upgrade, Uninstall & File Locations

- **Idempotent terminal auto-start** (add to `~/.zshrc` or `~/.bashrc` **only after** manual `agent-voice-input doctor --ping && agent-voice-input start` passes; scoped to standalone primary terminals—excludes SSH, `$TMUX`, and IDE integrated terminals—and runs non-blocking in a background subshell):
  ```bash
  if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
    case "${TERM_PROGRAM:-}" in vscode|cursor|Cursor|windsurf|Windsurf|zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;; *) command -v agent-voice-input >/dev/null 2>&1 && (agent-voice-input start >/dev/null 2>&1 &) ;; esac
  fi
  ```
  > **Warning (macOS):** Never use `launchd` (`LaunchAgent`) to launch the daemon on macOS. Background `launchd` agents lose the GUI terminal's Microphone & Automation TCC attribution and silently record all-zero audio; always start from your authorized standalone GUI terminal.
- **Upgrade**: `uv tool upgrade agent-voice-input && agent-voice-input restart` (or re-run `install.sh`; git clone users: `git pull && agent-voice-input restart`). On **native Windows (PowerShell 5.1+)**, avoid `&&`: run `uv tool upgrade agent-voice-input; if ($LASTEXITCODE -eq 0) { agent-voice-input restart }` (or re-run `install.ps1`).
- **Uninstall**:
  1. **Uninstall program** *(preserves personal config & hotwords by default)*:
     - **macOS / Linux / WSL 2**:
       ```bash
       agent-voice-input stop
       agent-voice-input hotkey remove           # optional (Linux): remove managed desktop shortcuts
       agent-voice-input integrate --uninstall   # optional: remove managed CLI hooks
       uv tool uninstall agent-voice-input       # or rm ~/.local/bin/agent-voice-input
       ```
     - **Native Windows (PowerShell 5.1+)**: run `uninstall.ps1` (stops the daemon, removes the `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\AgentVoiceInput` login autostart entry via `agent-voice-input uninstall-service` + direct HKCU cleanup, and uninstalls the package; optionally run `agent-voice-input integrate --uninstall` first, or pass `-Purge` to also remove default `%LOCALAPPDATA%\agent-voice-input` data — see [`agent-setup.md`](agent-setup.md)).
  2. **Optional complete cleanup** *(if removing all personal config, `.env` API keys, `auth/` OAuth tokens, hotwords, caches, and login/shell auto-start)*:
     - Optionally run `agent-voice-input auth logout --forget-client` first
     - `~/.agent-voice-input/` *(POSIX / WSL 2)* or `%LOCALAPPDATA%\agent-voice-input\` *(native Windows — default app home including `config.toml`, `.env`, `auth/chatgpt.json`, `hotwords/personal.txt`, optional `audio/` & `transcripts/`, `runtime/`, and `cache\`; removable via `uninstall.ps1 -Purge`)*
     - `~/.cache/agent-voice-input/` *(or `$XDG_RUNTIME_DIR/agent-voice-input`)*
     - `~/Library/Caches/agent-voice-input/` *(macOS)*
     - `%LOCALAPPDATA%\agent-voice-input\cache` *(WSL 2 compiled `win_shim` cache)*
     - Remove the shell auto-start snippet from `~/.zshrc` or `~/.bashrc` *(POSIX / WSL 2)*, or remove the `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\AgentVoiceInput` entry via `agent-voice-input uninstall-service` *(native Windows)*
- **Where files live**:
  | Path | Purpose |
  | :--- | :--- |
  | `~/.agent-voice-input/` *(POSIX / WSL 2)* / `%LOCALAPPDATA%\agent-voice-input\` *(native Windows)* | App home (`config.toml`, `.env`, `auth/chatgpt.json`, `hotwords/personal.txt`, `general/history.json`, opt-in `audio/` & `transcripts/`) |
  | `~/.cache/agent-voice-input/` *(or `$XDG_RUNTIME_DIR/agent-voice-input`)* / `%LOCALAPPDATA%\agent-voice-input\runtime\` *(native Windows)* | Runtime dir (`control.sock` / `control.json`, `daemon.lock`, `daemon.log`, `diag.jsonl`, `failed/`, `sessions/`) |
  | `~/.cache/agent-voice-input/integrate-backups/` *(POSIX / WSL 2, or `$XDG_CACHE_HOME/agent-voice-input/integrate-backups/`)* / `%LOCALAPPDATA%\agent-voice-input\cache\integrate-backups\` *(native Windows)* | Pre-edit backups created by `agent-voice-input integrate` |
  | `~/Library/Caches/agent-voice-input/` *(macOS)* | Cached compiled `mac_shim` binary |
  | `%LOCALAPPDATA%\agent-voice-input\cache\` *(Windows / WSL 2)* | Cached compiled `win_shim` binary |

### Common Gotchas & FAQ

- **Why isn't bare `pip install agent-voice-input` recommended?**  
  Homebrew Python on macOS and modern Debian/Ubuntu distros enforce **PEP 668 (`externally-managed-environment`)**, causing bare `pip install` outside a virtualenv to fail. Use `install.sh` or `uv tool install --python '>=3.10' agent-voice-input` for an isolated install, or clone the repo and symlink `bin/agent-voice-input` directly with no third-party Python runtime dependencies.
- **My MacBook doesn't have a Right Ctrl key—what should I use?**  
  Both `init` and zero-`init` runtime auto-detect MacBook built-in keyboards and default to `key = "RCommand"` (Right Command), while desktop Macs (e.g., Mac mini) and Windows/WSL2 keep `key = "RControl"`. Avoid common macOS conflicts: `ROption` collides with Doubao IME, `Fn` collides with the macOS 🌐 Globe key (to use `Fn`, set System Settings → Keyboard → "Press 🌐 key to" → **Do Nothing**), and `RShift` collides with third-party Chinese IME single-tap toggling. Edit `[hotkey]` in `config.toml`, run `agent-voice-input restart`, or inspect keycodes with `agent-voice-input key-test`.
- **Why does macOS refuse or record pure silence when I start/restart the daemon over SSH?**  
  macOS binds Microphone TCC permission to the responsible GUI process; daemons started outside a local graphic session (`sshd` or `launchd`) receive silent all-zero audio frames. Cold `start` and `restart` therefore refuse to launch (and `restart` will not stop an already-healthy daemon) when macOS reports `has_graphic_session=false`. Open a **new non-`tmux` local macOS GUI terminal** (Ghostty, iTerm2, `Terminal.app`) and run `agent-voice-input start` / `restart`.
- **Stage 1 ASR works in `doctor --ping`, but Stage 2 refiner fails—can I still dictate?**  
  Yes. `doctor --ping` still exits `1` so you do not miss the broken refiner, and prints a bypass hint: on auth/quota errors you can run `agent-voice-input start` right away (failed refinement automatically falls back to delivering the raw transcript); on network timeouts, run `agent-voice-input once --duration 4 --dry-run --refiner off` or temporarily set `refiner.provider = "off"` in `config.toml` to avoid per-utterance timeout waits.
- **Why can't WSL2 auto-paste into Windows Administrator windows?**  
  Windows UIPI blocks non-elevated `win_shim` from sending `Ctrl+V` into elevated Administrator windows. The refined text is safely left on your clipboard—press `Ctrl+V` manually.
- **How do I route the background daemon through a proxy?**  
  Export `HTTPS_PROXY` (and `NO_PROXY=127.0.0.1,localhost`) in your shell or add it to `~/.agent-voice-input/.env` (shell env takes precedence), then run `agent-voice-input restart`. Because the stdlib HTTP client only supports `http://` proxies, if your proxy client only sets `ALL_PROXY=socks5://...`, also set its HTTP mixed port (`HTTPS_PROXY=http://127.0.0.1:<port>`) and verify with `agent-voice-input doctor --ping`.
- **Why does it only paste and never auto-press Enter?**  
  In terminals and SSH sessions, auto-executing a misheard command is dangerous. Paste-only lets you glance before hitting Enter, and if focus moves mid-processing, output safely falls back to your clipboard.
