# AI Agent Setup & Troubleshooting Guide (`agent-voice-input`)

> **Audience**: Coding agents (Antigravity CLI `agy`, Codex, Claude Code, Cursor, etc.) installing, configuring, or troubleshooting `agent-voice-input` for a user.  
> **Design Contract**: Subcommands are non-interactive by default and support `--json` on diagnostic/integration commands. On native Linux GNOME / KDE Plasma interactive TTYs, pass `--setup-hotkey` or `--no-setup-hotkey` to `agent-voice-input init` to guarantee zero `y/n` prompts.

## Hard Safety Rules (Read First)

1. **Never leak secrets or guess keys**: Never print, echo, log, commit, or fabricate API keys. Ask the user to edit `<app_home>/.env` locally themselves (`0600` `~/.agent-voice-input/.env` on POSIX/WSL 2, `%LOCALAPPDATA%\agent-voice-input\.env` on native Windows, or `$AGENT_VOICE_INPUT_HOME/.env` when overridden)—remind them **not** to paste raw API keys into the chat box.
2. **Never run silent `sudo` or mutate shell rc unasked**: Do not run `sudo` behind the user's back or silently edit `~/.zshrc`/`~/.bashrc`. If `ffmpeg` or Linux desktop packages require `sudo apt install` on WSL 2 or Ubuntu desktop, print the exact one-liner for the user to run (or ask explicit permission first).
3. **Never enable Fast mode or private `chatgpt.com/backend-api/*` routes**: Do not set `service_tier="fast"` or enable Fast mode via any config, flag, or environment variable, and never configure `chatgpt.com/backend-api/*` as a `base_url`.
4. **Never hand-edit third-party CLI hook files**: Do **not** manually patch `~/.claude/settings.json`, `~/.gemini/config/hooks.json`, or `~/.codex/config.toml`. Always use `agent-voice-input integrate`.
5. **Local desktop session rule (macOS & native Linux)**:
   - **macOS**: Never run `agent-voice-input start` or `restart` over SSH (`$SSH_CONNECTION` / `$SSH_TTY`), via a `launchd` LaunchAgent, inside a desktop IDE integrated terminal (Cursor / VS Code / Zed / JetBrains) or desktop Agent app, or inside a restricted coding-agent sandbox (e.g., Codex seatbelt / Claude Code sandbox). Daemons launched there lose standalone GUI terminal Microphone/Automation TCC attribution or inherit sandbox network isolation; finish setup up to `doctor --ping --json` and hand the exact `start` / `restart` command to the user to run in their standalone local GUI terminal (e.g., Ghostty, `iTerm2`, or `Terminal.app`).
   - **Native Linux Desktop (Ubuntu GNOME / KDE Plasma)**: Run `hotkey setup` and `start` / `restart` from a local graphical desktop session (`$WAYLAND_DISPLAY` or local `$DISPLAY`), never over SSH or headless sessions.

---

## Deterministic Setup Decision Tree

Follow these steps in order—keep the same `uv` install path for both Python and non-Python users so there are no PEP 668 or system Python 3.9 detours.

### Step 1: Detect Host Platform

Check `uname -s`, `/proc/version`, `$XDG_SESSION_TYPE`, `$XDG_CURRENT_DESKTOP`, `$WAYLAND_DISPLAY`, and `$DISPLAY`:
- **macOS (Apple Silicon / Intel)**: Full daemon + Retina HUD + system mic. If `$SSH_CONNECTION` or `$SSH_TTY` is set, complete Steps 2–4 and `doctor --ping --json`, then stop before `start` and instruct the user to run `agent-voice-input start` in a standalone local GUI terminal.
- **Native Windows (no WSL 2 required 🧪)**: Full support with built-in PowerShell 5.1, native WASAPI capture, Per-Monitor V2 HUD, global `RControl` hotkey, Windows Terminal / PowerShell / desktop IDE & Agent read-only session routing (`agent-voice-input integrate` recommended for terminal OSC 2 + `$PROFILE` hooks), full Stage 2 refinement (API keys, official ChatGPT OAuth via loopback browser on the same machine, and local `codex-cli` / `agy` subscriptions with safe `.exe` & npm `cmd-shim` unwrapping, BatBadBut injection protection, Win32 Job Object process trees, and fail-closed built-in tool interception), zero-UAC `install.ps1` / `uninstall.ps1`, and zero-UAC `HKCU\...\Run` login autostart (`agent-voice-input install-service`). `ffmpeg` is optional (only needed for MP3 pre-compression/archiving).
- **Windows + WSL 2** (`/proc/version` matches `microsoft` / `WSL`; confirm the distro is **WSL 2**, not WSL 1, before running `start`): Full daemon + WASAPI capture + Per-Monitor V2 HUD + live WSL 2 CLI/tmux/SSH session routing. Windows `powershell.exe` is auto-resolved even when `appendWindowsPath` is off.
- **Native Linux Desktop (Ubuntu 22.04 / 24.04 LTS headless CI-verified, forward-compatible with 26.04 LTS; GNOME & KDE Plasma 5 / 6, Wayland & X11)**: Supported (`🧪`). Uses no-root desktop global shortcuts via `agent-voice-input hotkey setup` (`F9` toggle / `Shift+F9` cancel via GNOME `gsettings` or KDE `kglobalaccel` D-Bus), `🔴` desktop notifications (`gdbus`), PulseAudio / PipeWire-Pulse capture (`ffmpeg`), and optional `tmux` `Alt+V` pane shortcut for exact repo context & zero-clipboard direct paste on Wayland & X11. If currently connected over SSH (`$SSH_CONNECTION`), finish up to `doctor --ping --json` and hand `hotkey setup` + `start` to the user in their local desktop terminal.
- **Headless Linux (no graphical desktop)**: No local hotkey daemon. Supports one-shot file transcription (`agent-voice-input once --file <wav> --dry-run` — still calls your configured cloud ASR/refiner provider; `--dry-run` only skips pasting) or serving as a zero-install SSH remote target (needs `python3 >= 3.10` only—do not install the package on remote SSH hosts unless explicitly requested).

### Step 2: Install CLI via `install.sh` or `uv` & Verify Host Tools

1. **Install the package** (one deterministic path—handles Python `< 3.10`, PEP 668, and Ubuntu missing `python3-venv`):
   - First locate `uv` across `PATH` and official user install directories (`$UV_INSTALL_DIR`, `$XDG_BIN_HOME`, `$XDG_DATA_HOME/../bin`, `$HOME/.local/bin`, `$HOME/.cargo/bin`, `/opt/homebrew/bin`, `/usr/local/bin`), assigning the discovered path to `UV_BIN` and always invoking `"$UV_BIN"`:
     ```bash
     UV_BIN="$(command -v uv 2>/dev/null || true)"
     for c in "${UV_INSTALL_DIR:+$UV_INSTALL_DIR/uv}" "${XDG_BIN_HOME:+$XDG_BIN_HOME/uv}" "${XDG_DATA_HOME:+$XDG_DATA_HOME/../bin/uv}" "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
       [ -n "$UV_BIN" ] && break
       [ -n "$c" ] && [ -x "$c" ] && UV_BIN="$c"
     done
     ```
   - If `UV_BIN` is found, install via `"$UV_BIN"`:
     ```bash
     "$UV_BIN" tool install --upgrade --python '>=3.10' agent-voice-input
     ```
   - Otherwise, download and run the repository's thin auditable installer (installs user-level `uv` with `UV_NO_MODIFY_PATH=1`, installs `agent-voice-input`, and checks host tools without `sudo`; download-then-execute preserves non-zero failure exit codes):
     ```bash
     (tmp=$(mktemp) && trap 'rm -f "$tmp"' EXIT && curl -fsSL https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.sh -o "$tmp" && sh "$tmp")
     ```
   - On **Native Windows (PowerShell 5.1+)**, download to a unique temp file and run `install.ps1` (supports `-Json`, `-NoService`, `-SkipDoctor`, `-DryRun`, `-Version`, `-SourceDir`; zero UAC, never modifies Machine PATH):
     ```powershell
     & { $ErrorActionPreference='Stop'; $f=Join-Path ([IO.Path]::GetTempPath()) ("avi-install-"+[Guid]::NewGuid().ToString("N")+".ps1"); try { irm https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.ps1 -OutFile $f; powershell -NoProfile -ExecutionPolicy Bypass -File $f -Json } finally { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue } }
     ```
   - *(Source-checkout alternative with no third-party Python runtime dependencies: symlink `<repo>/bin/agent-voice-input` into `~/.local/bin/agent-voice-input` if `python3 >= 3.10` is already present.)*
2. **Verify installed binary & `PATH`**:
   - **macOS / Linux / WSL 2**: Resolve the tool bin directory via `BIN_DIR="$("$UV_BIN" tool dir --bin)"` (default `~/.local/bin` if `UV_BIN` was installed by `install.sh`; re-resolve `UV_BIN` via the same directory list above if needed) and confirm `"$BIN_DIR/agent-voice-input" --version` succeeds. If `BIN_DIR` is not in `PATH`, use `"$BIN_DIR/agent-voice-input"` for remaining commands and print a one-liner with `BIN_DIR` expanded to the actual resolved directory path (leaving `$PATH` literal for their shell rc, e.g., `printf 'export PATH="%s:$PATH"\n' "$BIN_DIR"` — never write literal `$BIN_DIR` into `~/.zshrc` or `~/.bashrc`). If `command -v agent-voice-input` points to a stale path (e.g., an old symlink), alert the user.
   - **Native Windows (PowerShell 5.1+)**: Read `bin_path`, `bin_dir`, `in_path`, and `app_home` from `install.ps1 -Json` (default `app_home` is `%LOCALAPPDATA%\agent-voice-input`). If `in_path` is `false`, invoke `& "<bin_path>"` directly or run `uv tool update-shell` (zero UAC) and open a new terminal; run dependent commands on separate lines and check `if ($LASTEXITCODE -eq 0)` (PowerShell 5.1 has no `&&`, and bare `;` ignores failures).
3. **Check host prerequisites**:
   - **macOS**: Check `ffmpeg` (`PATH`, `/opt/homebrew/bin/ffmpeg`, `/usr/local/bin/ffmpeg`) and Command Line Tools via `xcode-select -p >/dev/null 2>&1 && xcrun --find swiftc >/dev/null 2>&1` (do not rely on `[ -x /usr/bin/swiftc ]`, which is an executable stub on fresh Macs without CLT).
     - If `ffmpeg` is missing and `brew` is available, install with `brew install ffmpeg` (no `sudo`) or ask the user to run it; if `brew` is absent, give the `brew install ffmpeg` / Homebrew link.
     - If `swiftc` is missing, instruct the user to run `xcode-select --install` (GUI prompt) and resume once installed.
   - **Native Windows (no WSL 2)**: Built-in Windows PowerShell 5.1 and native WASAPI capture work out of the box (`ffmpeg` is optional for MP3 pre-compression/archiving). Default app data lives in `%LOCALAPPDATA%\agent-voice-input` (`.env` at `%LOCALAPPDATA%\agent-voice-input\.env`). Use `agent-voice-input install-service` / `service-status` / `uninstall-service` for zero-UAC `HKCU\...\Run` login autostart.
   - **Windows (WSL 2, Ubuntu/Debian)**: Check `command -v ffmpeg`. If missing, do **not** run silent `sudo`; give the user the exact command:
     ```bash
     sudo apt update && sudo apt install -y ffmpeg
     ```
   - **Native Linux Desktop (Ubuntu GNOME / KDE Plasma)**: Check Wayland (`$WAYLAND_DISPLAY` / `XDG_SESSION_TYPE=wayland`) vs. X11, and verify required tools without running silent `sudo`:
     - **Wayland** (`ffmpeg`, `pactl`, `wl-copy`, `gdbus`):
       ```bash
       sudo apt update && sudo apt install -y ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin
       ```
     - **X11** (`ffmpeg`, `pactl`, `xprop`, `xclip`, `xdotool`, `gdbus`):
       ```bash
       sudo apt update && sudo apt install -y ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin
       ```

### Step 3: Initialize, Choose Refiner Source & Respect Platform Hotkeys

```bash
# macOS / WSL 2 (add `--refiner agy` if reusing an Antigravity subscription):
agent-voice-input init

# Native Linux GNOME / KDE Plasma (ALWAYS pass --setup-hotkey or --no-setup-hotkey
# in agent shells so interactive PTYs never hang on a [Y/n] prompt):
agent-voice-input init --setup-hotkey       # or --no-setup-hotkey (and optional --refiner agy)
```

Optional flags: `--asr <provider>`, `--refiner <provider>`, `--hotkey <key>`, `--setup-hotkey` / `--no-setup-hotkey`, `--force` (`--force` overwrites `config.toml` only; always preserves `.env`, `hotwords/personal.txt`, and `.gitignore`).

- **MacBook built-in keyboards**: Auto-detected to `key = "RCommand"` (Right Command). Avoid `ROption` (Doubao IME), `Fn` (macOS 🌐 Globe key unless set to Do Nothing), and `RShift` (Chinese IME toggle).
- **Desktop Macs** (Mac mini, Mac Studio, iMac, or external 87/104-key keyboard) & **Windows/WSL 2**: Keep `key = "RControl"`. Do **not** overwrite `RControl` to `RCommand` on desktop Macs or external keyboards.
- **Native Linux Desktop (GNOME & KDE Plasma)**: `hotkey.key` in `config.toml` is ignored. Desktop global shortcuts (`F9` toggle / `Shift+F9` cancel) are registered via `agent-voice-input init --setup-hotkey` or `agent-voice-input hotkey setup` (verify with `agent-voice-input hotkey status --json`). If `tmux` is installed, offer the optional `~/.tmux.conf` `Alt+V` pane shortcut printed by `init` so the user gets exact repo context and zero-clipboard direct paste on both Wayland and X11. (On KDE Plasma, note that global `F9` shadows Dolphin's in-app `F9`; users can pick another binding via `hotkey setup --binding "Meta+Shift+V"`.)

Read `init`'s stdout carefully: it runs a zero-network local check of existing env keys, local ChatGPT OAuth status (`auth/chatgpt.json`), and local `agy` binary tips.

### Step 4: Confirm Stage 1 ASR & Stage 2 Refiner Separately (Credentials, Subscriptions & Proxy)

- **`asr.provider = "auto"`** priority: prefers the owning provider when an explicit `asr.model` unambiguously belongs to a provider with configured credentials (and `base_url` / `api_key_env` are unset); otherwise selects the first configured credential in order `openrouter -> dashscope -> doubao -> deepseek -> openai -> gemini -> groq -> siliconflow`; if no ASR API keys are configured (with `asr.api = "auto"`, no explicit ASR hints/model, `force_on_single_hop = false`, no ChatGPT OAuth lock or other explicit Refiner, and local `codex login status` confirmed as a ChatGPT subscription), conservatively falls back to `codex-cli` native audio single-hop.
- **`refiner.provider = "auto"`** priority (billing-safe): if `refiner.base_url` or `refiner.api_key_env` is explicitly set, explicit configuration still takes precedence. Otherwise (when `base_url` and `api_key_env` are unset), checks official ChatGPT OAuth (`<app_home>/auth/chatgpt.json`, created via `agent-voice-input auth login`; never reads `~/.codex/auth.json`) first when signed in (Fast mode defaults to `false` and is only sent per turn when the user manually sets `[refiner] fast = true`—agents must never enable it on the user's behalf); when ChatGPT OAuth is not configured or cleanly `logged_out` and `refiner.api == "auto"`, probes local `codex login status` once and selects `codex-cli` (`codex app-server`) if confirmed as a ChatGPT subscription (falling through cleanly only when `codex` is missing, not logged in, or using an API key); falls through to API-key providers `openrouter -> deepseek -> dashscope -> gemini -> volcengine -> openai -> groq -> siliconflow` or `"off"` **only** when neither subscription channel is active. With `base_url` and `api_key_env` unset, any signed-in, `reauth_required`, missing-scope, permission, or store-corruption state (and runtime quota limits) stays fail-closed on `chatgpt`, and any unexpected `codex login status` probe error or timeout stays fail-closed locked on `codex-cli` (attempting an independent `codex app-server` handshake during live dictation to recover, or degrading to raw ASR drafts) rather than silently billing a paid API key.
- **`agy` is explicit opt-in only**: `agy` is excluded from `auto` (for both `[refiner]` and `[asr]`) because its OS-keyring login and subscription vs. pay-as-you-go billing state cannot be verified offline without spawning `agy acp`. If an Antigravity subscriber leaves `refiner.provider = "auto"` with an ASR key (such as `DASHSCOPE_API_KEY` or `OPENROUTER_API_KEY`), `auto` will silently bill that API key for Stage 2 refinement instead of reusing AGY!
  - If the user has **no ASR API key** and explicitly wants a zero-API-key fast fallback via local `agy >= 1.6.7`, you may offer explicit `agent-voice-input init --asr agy` (`[asr] provider = "agy"`, default `gemini-helium`, skips Stage 2 automatically)—but disclose honestly that long-dictation accuracy lags two-stage ASR + refiner and pure silence may occasionally hallucinate, so two-stage remains recommended for heavy daily dictation.

**Two-part confirmation checklist (do NOT stop as soon as one ASR key is found)**:
1. **Confirm Stage 1 ASR provider & key**:
   - If `init` already found a valid Stage 1 key, confirm with the user that they want to use it.
   - Otherwise, ask which Stage 1 ASR provider they want and guide them to uncomment and set the key in `0600` `~/.agent-voice-input/.env` (`%LOCALAPPDATA%\agent-voice-input\.env` on native Windows — **remind them to remove the leading `#`**):
     - **Mainland China**: `DASHSCOPE_API_KEY` (Alibaba DashScope / Bailian: strongest CN/EN two-stage, 150-term / 1,800-char Stage 1 hotwords), `DEEPSEEK_API_KEY` (budget 1-key two-stage; Stage 1 audio-only, applies hotwords in Stage 2), or `DOUBAO_SPEECH_API_KEY` (50-term / 1,000-char hotwords).
     - **Global / Overseas**: `OPENROUTER_API_KEY` (two-stage `microsoft/mai-transcribe-2.5` ~$0.10/hr submitted audio, up to 1,000 `keyterms` + `google/gemini-3.8-flash`), `OPENAI_API_KEY` (`gpt-transcribe` + `gpt-6.1-terra`), or `GEMINI_API_KEY` (native single-hop; bypasses Stage 2 unless configured for two-stage).
     - *Gotcha*: `ARK_API_KEY` (`volcengine`) is **Stage 2 only** and cannot drive Stage 1 ASR.
2. **Confirm Stage 2 Refiner quota source (actively check ChatGPT OAuth & Antigravity `agy` subscriptions)**:
   - Check `agent-voice-input auth status --json` (offline, zero network) and whether `agy` (`command -v agy`) is installed locally (and note if you yourself are running inside Antigravity or Codex).
   - **Actively ask the user whether they already have a ChatGPT subscription or an Antigravity (`agy`) subscription** they want to reuse for Stage 2 refinement at zero extra refiner API cost.
   - **If reusing ChatGPT subscription (official OpenAI OAuth or local `codex-cli`)**: Note that `agent-voice-input` does **not** automatically read `~/.codex/auth.json`. Guide the user to run `agent-voice-input auth login` (uses standard OAuth 2.0 + PKCE + OIDC; on POSIX/WSL 2 `--no-browser` is auto-enabled over SSH and accepts a pasted callback URL, while on native Windows sign-in completes via a browser on the same machine reaching the `127.0.0.1` loopback callback; stores private credentials in `<app_home>/auth/chatgpt.json` — `~/.agent-voice-input/auth/chatgpt.json` on POSIX/WSL 2 or `%LOCALAPPDATA%\agent-voice-input\auth\chatgpt.json` on native Windows — and hot-reloads into a running daemon with no restart). Once signed in, default `refiner.provider = "auto"` selects `chatgpt` first, or pin explicitly via `--refiner chatgpt` / `[refiner] provider = "chatgpt"` (alias `codex`; `base_url`, `api_key_env`, and `api = "chat-completions"` are disallowed). If `auth login` is not configured, default `auto` also detects an existing local **Codex CLI** ChatGPT login via `codex app-server` across macOS, Linux, WSL 2, and native Windows (on Windows, supports native `.exe` and safely unwrapped npm `cmd-shim` entries with BatBadBut protection, Win32 Job Object process trees, and fail-closed built-in tool interception).
   - **If reusing Antigravity (`agy`) subscription**: Supported across macOS, Linux, WSL 2, and native Windows (requires `agy >= 1.6.7` for isolated per-instance storage; includes BatBadBut protection, Win32 Job Object process trees, and fail-closed built-in tool interception on Windows; Stage 2 default model `gemini-4-hydrogen`, optional `gemini-helium`). Confirm their local `agy` CLI is logged in under a subscription (not pay-as-you-go API billing), then run `agent-voice-input init --refiner agy` (fresh two-stage setup with a Stage 1 ASR key) or set `[refiner]\nprovider = "agy"` in `<app_home>/config.toml` (`~/.agent-voice-input/config.toml` on POSIX/WSL 2 or `%LOCALAPPDATA%\agent-voice-input\config.toml` on native Windows; preserves `.env` and `hotwords/`). For a zero-API-key fast single-hop fallback without any external ASR key, they can explicitly opt into `agent-voice-input init --asr agy` (`[asr] provider = "agy"`, default `gemini-helium`, skips Stage 2; note that two-stage remains recommended for heavy long-form dictation accuracy).
   - **If using an API key for Stage 2**: A single key on `openrouter`, `openai`, `deepseek`, or `dashscope` covers both stages.
3. **Proxy**: Pure-stdlib HTTP client supports `HTTP_PROXY` / `HTTPS_PROXY` (`http://...`) plus `NO_PROXY=127.0.0.1,localhost`. If only `ALL_PROXY=socks5://...` is set, configure the proxy's HTTP mixed port in `HTTPS_PROXY` before `doctor --ping` and `start`/`restart`.

### Step 5: Optional CLI Hooks (Do Not Over-Configure)

Inspect read-only status first: `agent-voice-input integrate --status --json`.

- **SKIP `integrate` (~80% of setups)**: macOS Ghostty / `Terminal.app` / `iTerm2`, any `tmux` session (including Linux `tmux` `Alt+V`), all desktop apps (Antigravity 2.0, ChatGPT/Codex Desktop, Claude Desktop, VS Code, Cursor, browsers, IM), and WSL 2 single-window or distinct-directory windows.
- **RUN `integrate` when needed**: Native Windows terminals (recommended to install PowerShell `$PROFILE` prompt title reset + CLI OSC 2 hooks), WSL 2 Windows Terminal without `tmux` running multiple windows in the **same project directory**, macOS terminals without `tty` APIs (WezTerm, Kitty, Alacritty, Warp) or Linux X11 terminals outside `tmux` with same-directory windows, or when explicitly requested:
  ```bash
  agent-voice-input integrate --dry-run --json
  agent-voice-input integrate --json
  ```

### Step 6: Health Check, Start & First Dictation Verification

```bash
# macOS / Linux / WSL 2
# 1. Verify audio, shim/desktop tools, credentials, hotwords & live endpoint ping
agent-voice-input doctor --ping --json

# 2. Start daemon (ONLY in a local GUI/desktop terminal on macOS & Linux; never over macOS SSH)
agent-voice-input start
```

```powershell
# Native Windows (PowerShell 5.1+)
agent-voice-input doctor --ping --json
if ($LASTEXITCODE -eq 0) { agent-voice-input start }
```

Wait through first-run native shim compilation (~5–15s on macOS; ~15–60s+ on Windows/WSL 2 with Defender). Note that `doctor --ping` runs a short live inference probe by default (pass `--no-infer` for zero-inference connectivity checks). Fix any `FAIL` items first (if host checks and Stage 1 ASR pass and **only** Stage 2 refiner fails, `doctor` still exits `1`, though you can verify voice immediately with `agent-voice-input once --duration 4 --dry-run --refiner off` or start the daemon to auto-fallback to raw drafts on auth/quota errors), then verify without blind-recording:
1. **Isolated mic + pipeline check (do not run blindly inside a blocking tool)**: If your command execution tool buffers `stderr` until exit, the user will **not** see `Recording 4.0s — speak now...` in real time and will miss the 4-second window. Ask the user to run `agent-voice-input once --duration 4 --dry-run` directly in their standalone local GUI terminal—or verify directly via the live hotkey below (`--dry-run` only skips pasting and still calls your configured cloud ASR/refiner provider).
2. **Live hotkey + paste check**: Once `start` is running in the user's local desktop terminal, ask the user to focus a scratch input box/prompt and dictate one sentence:
   - **macOS / Windows (Native & WSL 2)**: Tap hotkey (`RCommand` on MacBook, `RControl` on desktop Mac / Windows / WSL 2, `<= 0.5s`) to start, tap again to stop and confirm refined paste (never auto-presses Enter).
   - **Ubuntu Desktop (GNOME / KDE Plasma)**: Press `F9` (or `Alt+V` inside `tmux` for exact repo context & direct paste) to start, press again to stop; Wayland global `F9` copies via `wl-copy` for manual paste.
3. **Always report three signals separately** (do **not** conflate exit code `0` or visible pasted text with full two-stage success—`once --dry-run` still exits `0` when Stage 2 falls back to `fallback=asr_draft`):
   - **Capture & Stage 1 ASR**: transcribed text received vs. silent / `too_short` / error;
   - **Stage 2 Refiner (provider & fallback)**: report **which refiner provider actually ran** (e.g., `chatgpt`, `agy`, `dashscope`, `openrouter`, or `off`) and whether it refined cleanly or fell back to the raw ASR draft (`fallback=asr_draft`);
   - **Delivery**: pasted directly into the target window vs. clipboard-only fallback (e.g., Wayland `F9`, missing macOS Accessibility, or focus switched).

### Daily Operations Reference

- **Idempotent terminal auto-start** (add to `~/.zshrc` / `~/.bashrc` **only after** manual `doctor --ping && start` passes; scoped to standalone primary terminals—excludes SSH, `$TMUX`, and IDE integrated terminals—and runs non-blocking in a background subshell; never use macOS `launchd`):
  ```bash
  if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
    case "${TERM_PROGRAM:-}" in vscode|cursor|Cursor|windsurf|Windsurf|zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;; *) command -v agent-voice-input >/dev/null 2>&1 && (agent-voice-input start >/dev/null 2>&1 &) ;; esac
  fi
  ```
- **Upgrade**: `uv tool upgrade agent-voice-input && agent-voice-input restart` (PowerShell 5.1 on native Windows: run `uv tool upgrade agent-voice-input` then `if ($LASTEXITCODE -eq 0) { agent-voice-input restart }`)
- **Uninstall**:
  1. **Remove program** (preserves personal config & hotwords by default):
     - **macOS / Linux / WSL 2**: `agent-voice-input stop`, optionally `agent-voice-input hotkey remove` (Linux) and `agent-voice-input integrate --uninstall`, then `uv tool uninstall agent-voice-input` (or `rm ~/.local/bin/agent-voice-input`).
     - **Native Windows (PowerShell 5.1+)**: Run `uninstall.ps1` (stops daemon, removes `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\AgentVoiceInput` autostart via `agent-voice-input uninstall-service` + direct HKCU cleanup, and uninstalls the package; pass `-Purge` to also remove default `%LOCALAPPDATA%\agent-voice-input` data — custom `AGENT_VOICE_INPUT_HOME` / `AGENT_VOICE_INPUT_RUNTIME_DIR` directories are refused by `-Purge` and must be removed manually).
  2. **Optional complete cleanup** (removes personal config, `.env` API keys, `auth/` OAuth tokens, hotwords, caches & shell/login auto-start): optionally run `agent-voice-input auth logout --forget-client` first, then delete `~/.agent-voice-input/` (or `%LOCALAPPDATA%\agent-voice-input` on native Windows via `uninstall.ps1 -Purge`), `~/.cache/agent-voice-input/` (or `$XDG_RUNTIME_DIR/agent-voice-input`), `~/Library/Caches/agent-voice-input/` (macOS), `%LOCALAPPDATA%\agent-voice-input\cache` (Windows/WSL 2), and remove any manual auto-start line from `~/.zshrc` / `~/.bashrc` (or HKCU Run entry via `agent-voice-input uninstall-service`).

---

## Fast Troubleshooting Cheatsheet

| Symptom | Cause & Fix |
| :--- | :--- |
| `agent-voice-input: command not found` (or not recognized in PowerShell) | Tool `bin` directory is missing from `PATH`. **POSIX/WSL 2**: add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc` or `~/.bashrc` and open a new shell. **Native Windows**: invoke `& "<bin_path>"` from `install.ps1 -Json` directly, or run `uv tool update-shell` (adds `%USERPROFILE%\.local\bin` to User `PATH`, zero UAC) and open a new terminal. |
| macOS records silence / empty audio | ① Started over SSH (`sshd`) or `launchd`: stop and run `start` in a local GUI terminal. ② Missing Microphone permission: System Settings → Privacy & Security → Microphone → enable the terminal starting the daemon, then restart that terminal. |
| macOS paste fails in GUI apps / non-Ghostty terminals | Grant **Accessibility** to the starting terminal (also needed for window titles/session bindings in third-party terminals & desktop apps) and **Automation** for Ghostty / `Terminal.app` / `iTerm2`. **Input Monitoring** is **not** required for modifier hotkeys. |
| WSL 2 cannot auto-paste into Administrator windows | Windows UIPI blocks non-elevated `win_shim` from pasting into elevated windows. The refined text is on the clipboard—press `Ctrl+V` manually. |
| Ubuntu GNOME / KDE shortcut not firing or Wayland paste | Run `agent-voice-input hotkey status --json` and `hotkey setup` in a local desktop terminal (on KDE, change conflicting `F9` via `--binding "Meta+Shift+V"`). On Wayland, global `F9` copies via `wl-copy` by design; use the `tmux` `Alt+V` shortcut for exact repo context and zero-clipboard direct paste. |
| `status` or `doctor` reports `code_drift` | Package upgraded while an older daemon was running. Run `agent-voice-input restart` (in a local GUI/desktop terminal on macOS/Linux). |
| Missing keys, wrong refiner, or proxy in daemon | Check `<app_home>/.env` (`~/.agent-voice-input/.env` on POSIX/WSL 2; `%LOCALAPPDATA%\agent-voice-input\.env` on native Windows — uncomment `#`, optional `HTTPS_PROXY`), `agent-voice-input auth status --json` (re-run `auth login` for ChatGPT OAuth—hot-reloads without restart), and `[refiner] provider` in `config.toml` (API keys, ChatGPT OAuth, local `codex-cli`, and explicit `"agy"` are supported across macOS, Linux, WSL 2, and native Windows; on Windows, ensure any custom `CODEX_BIN` / `AGY_BIN` points to a safe `.exe` or npm `cmd-shim` rather than a `.bat` script), then run `agent-voice-input restart` if config/env changed. |
| Slow responses, cache misses, or failed clips | Run `agent-voice-input diagnose --json` for latency p50, per-mode cache hit rate, and redacted logs; run `agent-voice-input retry --list` then `agent-voice-input retry 1` to copy recovered text persistently to the clipboard without auto-pasting (pass `--paste` to auto-paste, or `--dry-run` to view without clipboard/paste; calls configured cloud provider). |
