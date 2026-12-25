**English** | [简体中文](README.zh-CN.md)

# Agent Terminal Title & Session Registry Integrations

> [!TIP]
> **~80% of daily workflows need zero hooks**: macOS Ghostty (`✅`), `Terminal.app` (`🧪`), and `iTerm2` (`🧪`, falls back to PTY scan without Automation permission; grant Automation in System Settings for exact `tty`), local or remote `tmux` on any platform (no `~/.tmux.conf` edits), all desktop apps, and WSL2 single-window or distinct-directory windows bind accurately out of the box.

Optional hooks are mainly useful when you run **multiple standalone non-`tmux` windows in the same project directory**—for example, Windows Terminal on WSL2 without `tmux`, or macOS terminals without a `tty` query API (WezTerm, Kitty, Alacritty, Warp). With hooks enabled, `agent-voice-input` binds to the foreground root session in **O(1) time** while strictly ignoring background subagents and headless child processes.

For the complete local, desktop IDE, and SSH remote routing matrix, see [`docs/architecture/context-routing.md`](../docs/architecture/context-routing.md).

---

## Recommended: Safe One-Command Setup (`agent-voice-input integrate`)

Instead of hand-editing JSON/TOML files (or letting an AI agent patch them manually), use the built-in non-interactive command:

```bash
agent-voice-input integrate --status     # Read-only check: detected CLIs, current hook state, and whether hooks are needed
agent-voice-input integrate --dry-run    # Preview exact changes without modifying any file
agent-voice-input integrate              # Safely install hooks for all detected CLIs
```

Supported flags:
- `--cli all|claude|codex|agy|powershell`: Target a specific CLI or Windows PowerShell `$PROFILE` (default: `all` detected targets; on native Windows `all` includes `powershell`).
- `--uninstall`: Idempotently remove only `agent-voice-input` entries (leaving all other user hooks and custom `prompt` functions intact).
- `--json`: Machine-readable output for AI agents and scripts.

**Built-in safety guarantees**:
1. **Dotfiles symlink preservation**: If a target config (e.g., `~/.claude/settings.json`) is a symlink managed by Stow, chezmoi, or a dotfiles repo, `integrate` resolves it and atomically writes to the real target without replacing the symlink (Windows PowerShell `$PROFILE` targets reject reparse points and UNC paths).
2. **Clean out-of-tree backups**: Pre-edit snapshots are saved under `<cache_dir>/integrate-backups/` (`0700`/`0600` on POSIX, private user DACL on Windows), never leaving untracked `.bak` files inside dotfiles git repositories.
3. **Idempotent merge & comment-safe TOML**: Existing user hooks (such as `PreToolUse` / `Stop`), custom PowerShell `prompt` functions & original file encodings (including UTF-16 LE BOM), and Codex TOML comments/tables are preserved; Codex edits are validated via `parse_toml()` before atomic replacement.
4. **Uninstall-safe hooks & managed Windows runner**: On POSIX (macOS/Linux/WSL2), Claude Code and AGY use self-contained `sh -c` inline commands with zero extra script dependencies. On native Windows, `integrate` deploys a managed 7-bit ASCII PowerShell runner at `<app_home>/hooks/session-hook.ps1` (default `%LOCALAPPDATA%\agent-voice-input\hooks\session-hook.ps1`, standalone copy in [`powershell/session-hook.ps1`](powershell/session-hook.ps1)) invoked via `powershell.exe -File` (no `$` variables in the outer command line), verifies its managed header (`# agent-voice-input managed session-hook`) before updating or deleting so custom user scripts are never overwritten, removes the script automatically once neither Claude nor AGY (including legacy `~/.gemini/hooks.json` and `~/.gemini/settings.json`) references it (and `uninstall.ps1 -Purge` removes external hook references first, blocking package uninstall and data purge if hook removal fails or a managed `hooks\session-hook.ps1` still remains on disk). In both modes, hooks fail silently if `agent-voice-input` is absent, Claude `stdout` stays empty, AGY always emits exact LF-terminated `{}\n`, and native Windows writes OSC 2 titles directly to `CONOUT$`.

---

## Manual Configuration Examples

If you prefer managing configs by hand (for example, inside a shared dotfiles repo), the sections below show the exact equivalent configuration for each CLI (note: the `sh -c` JSON examples in sections 2–3 target POSIX shells on macOS/Linux/WSL2; on native Windows, run `agent-voice-input integrate` to deploy the managed [`powershell/session-hook.ps1`](powershell/session-hook.ps1) runner and PowerShell `$PROFILE` block).

### 1. Codex CLI (`~/.codex/config.toml`)

Merge `terminal_title` from [`codex/config.toml`](codex/config.toml) into the `[tui]` table of `~/.codex/config.toml` (or run `agent-voice-input integrate --cli codex`):

```toml
[tui]
terminal_title = ["spinner", "project-name", "thread-title", "thread-id"]
```

Codex appends the root session's `thread-id` UUID to the terminal title, allowing `agent-voice-input` to locate the exact `rollout-*.jsonl` file immediately.

---

### 2. Claude Code (`~/.claude/settings.json`)

Add `SessionStart`, `UserPromptSubmit`, and `Stop` hooks in `~/.claude/settings.json` (or run `agent-voice-input integrate --cli claude`; see also [`claude/settings.hooks.json`](claude/settings.hooks.json) and [`claude/voice-title.sh`](claude/voice-title.sh)). The recommended inline command checks `PATH` and `$HOME/.local/bin`, runs silently, and never errors if the binary is absent:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sh -c 'b=$(command -v agent-voice-input 2>/dev/null || true); [ -x \"$b\" ] || b=\"$HOME/.local/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/opt/homebrew/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/usr/local/bin/agent-voice-input\"; [ -x \"$b\" ] && \"$b\" session-hook --cli claude --quiet >/dev/null 2>&1 || true'"
          }
        ]
      }
    ],
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sh -c 'b=$(command -v agent-voice-input 2>/dev/null || true); [ -x \"$b\" ] || b=\"$HOME/.local/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/opt/homebrew/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/usr/local/bin/agent-voice-input\"; [ -x \"$b\" ] && \"$b\" session-hook --cli claude --quiet >/dev/null 2>&1 || true'"
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sh -c 'b=$(command -v agent-voice-input 2>/dev/null || true); [ -x \"$b\" ] || b=\"$HOME/.local/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/opt/homebrew/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/usr/local/bin/agent-voice-input\"; [ -x \"$b\" ] && \"$b\" session-hook --cli claude --quiet >/dev/null 2>&1 || true'"
          }
        ]
      }
    ]
  }
}
```

What the hook does:
1. Automatically ignores background subagents carrying `agent_id` or `isSidechain` as well as headless `claude -p` / `--print` invocations (via `/proc` on Linux or `ps` parent-chain inspection on macOS);
2. Atomically writes root session metadata (including `agent_pid`/`pid`, normalized controlling `tty`, and `tmux_pane` / `tmux_socket` when inside `tmux`) to `<runtime_dir>/sessions/claude-<id8>.json` (`0600` permissions);
3. Walks the parent process chain to locate the controlling TTY character device (`/dev/pts/*` or `/dev/ttys*`) and writes an OSC 2 title (`claude [#<id8>] · <repo>` or `claude [#<id8>] · <repo> · <title>` by reading the latest local `custom-title`/`ai-title` from the session transcript)—and syncs the target pane's `#{pane_title}` inside `tmux` without switching pane focus—while keeping `stdout` empty so Claude's prompt context is never polluted.

---

### 3. Antigravity CLI (`~/.gemini/config/hooks.json`)

Add `voice-session-title` (`SessionStart`, `PreInvocation`, and `Stop`) to `~/.gemini/config/hooks.json` (or run `agent-voice-input integrate --cli agy`; see also [`gemini/hooks.json`](gemini/hooks.json); legacy `~/.gemini/hooks.json` and `~/.gemini/settings.json` remain recognized by `doctor`). The recommended inline command guarantees `{}` is always printed even if `agent-voice-input` is uninstalled:

```json
{
  "voice-session-title": {
    "SessionStart": [
      {
        "type": "command",
        "command": "sh -c 'b=$(command -v agent-voice-input 2>/dev/null || true); [ -x \"$b\" ] || b=\"$HOME/.local/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/opt/homebrew/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/usr/local/bin/agent-voice-input\"; if [ -x \"$b\" ]; then \"$b\" session-hook --cli agy --quiet >/dev/null 2>&1 || true; fi; printf \"{}\\n\"'",
        "timeout": 5
      }
    ],
    "PreInvocation": [
      {
        "type": "command",
        "command": "sh -c 'b=$(command -v agent-voice-input 2>/dev/null || true); [ -x \"$b\" ] || b=\"$HOME/.local/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/opt/homebrew/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/usr/local/bin/agent-voice-input\"; if [ -x \"$b\" ]; then \"$b\" session-hook --cli agy --quiet >/dev/null 2>&1 || true; fi; printf \"{}\\n\"'",
        "timeout": 5
      }
    ],
    "Stop": [
      {
        "type": "command",
        "command": "sh -c 'b=$(command -v agent-voice-input 2>/dev/null || true); [ -x \"$b\" ] || b=\"$HOME/.local/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/opt/homebrew/bin/agent-voice-input\"; [ -x \"$b\" ] || b=\"/usr/local/bin/agent-voice-input\"; if [ -x \"$b\" ]; then \"$b\" session-hook --cli agy --quiet >/dev/null 2>&1 || true; fi; printf \"{}\\n\"'",
        "timeout": 5
      }
    ]
  }
}
```

The hook checks `presence/<cid>.lock` file locks, the opening JSONL record, and the parent process chain (`/proc` on Linux or `ps` on macOS) to filter out background subagents and headless `agy -p` invocations—recording the normalized `tty` (and `tmux_pane` metadata when inside `tmux`) in `<runtime_dir>/sessions/agy-<cid8>.json`, updating the controlling TTY / pane title (`agy [#<cid8>] · <repo>` or `agy [#<cid8>] · <repo> · <title>` from local `annotations/<cid>.pbtxt`) without changing pane focus only for foreground interactive sessions, and always returning a clean `{}` JSON response.

---

### 4. Native Windows PowerShell `$PROFILE` (`powershell/voice-prompt.ps1`)

On native Windows, `agent-voice-input` never scans ConPTY process trees. Running `agent-voice-input integrate` (or `agent-voice-input integrate --cli powershell`) injects a pure 7-bit ASCII, PowerShell 5.1 & 7+ compatible managed block into both `Documents\WindowsPowerShell\Microsoft.PowerShell_profile.ps1` and `Documents\PowerShell\Microsoft.PowerShell_profile.ps1` (standalone copy in [`powershell/voice-prompt.ps1`](powershell/voice-prompt.ps1)):

- Idempotently wraps any existing user `prompt` function (safe across repeated `. $PROFILE` reloads without recursion);
- Emits an OSC 2 title (`pwsh | <short_cwd>`) via `[Console]::Out` only in interactive non-redirected terminals, clearing stale CLI session tags when returning to the shell prompt and enabling Layer 0 workspace context.

---

## 5. `tmux` Split Panes (Zero `~/.tmux.conf` Changes Needed)

`agent-voice-input` tracks `tmux` multi-pane workflows out of the box without enabling `set-titles on` or modifying `~/.tmux.conf`:

- **Active-Pane Locking**: Even when the outer terminal window title stays `tmux` or a shell default, the daemon queries the active attached `tmux` client's current active pane (matching the outer `window_tty`/`window_pid` directly on macOS + Ghostty) and resolves sessions strictly within that pane:
  1. **With Hooks / Codex Title UUID**: Matches `[#tag]` / UUID in `#{pane_title}` or `tmux_pane` in the runtime session registry, verifying the recorded `agent_pid` and pane process tree are still alive so exited sessions never leave stale matches.
  2. **Without Hooks**: Scopes interactive root-session discovery strictly to the active pane (`/proc` descendant process tree on Linux/WSL2, or `ps`/`lsof` controlling-TTY inspection on macOS), keeping background teammate panes and empty shell panes isolated.
- **Multi-Tab / Split Coexistence**: If `tmux` stays attached in one terminal tab/split while you switch to a regular non-`tmux` tab/split running another agent, outer `window_tty` matching (Ghostty), `[#tag]` hints, CLI/spinner/directory titles, and client activity comparison keep the foreground non-`tmux` session from being hijacked by the background `tmux` session.

---

## 6. SSH Remote Linux Hosts (Zero-Install + Optional Title Hook)

When dictating from a local macOS or Windows+WSL2 machine into a headless remote Linux server over SSH:

1. **Whitelist the host locally** in `~/.agent-voice-input/config.toml`:
   ```toml
   [remote]
   hosts = ["devbox"]
   ```
2. **Zero-Install Mode (Default)**: Nothing needs to be installed on the remote server (`python3` 3.10+ stdlib only). Standard SSH shell/tmux window titles (`user@devbox: ~/repos/my-app`), active attached remote `tmux` panes, and live remote `/proc` interactive sessions are matched automatically—while unconfigured SSH/Remote-IDE windows are strictly isolated from leaking local background sessions.
3. **Remote `tmux` Outer Title Forwarding (Recommended when running multiple SSH tabs)**: Add 2 lines to `~/.tmux.conf` on the remote host so the outer local terminal receives `[@<short_hostname>]` and pane titles:
   ```tmux
   set -g set-titles on
   set -g set-titles-string '#T [@#h]'
   ```
4. **Optional Title-Tag Multi-Session Disambiguation**:
   - If `agent-voice-input` is already on the remote host, `agent-voice-input session-hook` automatically appends `[@<short_hostname>]` (or `$AGENT_VOICE_INPUT_HOST_TAG`) when `$SSH_CONNECTION` is present.
   - Without installing `agent-voice-input` on the remote host, you can copy the single standalone script [`remote/remote-title-hook.sh`](remote/remote-title-hook.sh) to `~/.local/bin/remote-title-hook.sh` (`chmod +x`) and wire it into Claude Code (`~/.local/bin/remote-title-hook.sh claude`) or Antigravity CLI (`~/.local/bin/remote-title-hook.sh agy`).
