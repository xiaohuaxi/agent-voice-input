# Context Routing & Cross-Context Isolation

> **Audience**: AI coding agents modifying window classification, terminal/IDE session binding, cold-start history selection, or SSH remote probing.
> **Modules**: `app_scope.py`, `session_title.py`, `session_registry.py`, `session_model.py`, `session_discovery.py`, `session_ctx.py`, `_tmux.py`, `workspace_ctx.py`, `workspace_codex.py`, `workspace_claude.py`, `workspace_agy.py`, `workspace_grokbot.py`, `remote_foreground.py`, `remote_ssh.py`, `_remote_probe.py`.

## 1. Global Routing Matrix

On hotkey start, `SessionTracker` resolves **app category**, **workspace `cwd`**, and **target session** without stealing focus:

| Environment | Focus & `cwd` Acquisition | Session Resolution | Isolation / Config |
| :--- | :--- | :--- | :--- |
| **Local Terminal** (WSL2 WT, macOS Ghostty / Terminal.app / iTerm2, Linux X11) | **WSL2**: `win_shim.ps1` proc + title. **macOS**: Ghostty AppleScript `tty`/`cwd`/`pid`/`surface_id`; Terminal.app tab `tty`; iTerm2 zero-prompt TCC precheck -> `tty` or PTY-tree fallback. **Linux X11**: `xprop` (`_NET_ACTIVE_WINDOW`, `_NET_WM_PID`, `WM_CLASS`, title; proc from `/proc/<pid>/exe` or `cmdline[0]`, not 15-char `comm`), `LINUX_TERMINALS` -> unique TTY/`tmux` or `tty_ambiguous`. | Tier 1: `[#id8]` / `[§id6+]` / UUID -> `sessions/` registry or live prefix scan. Tier 2: focus `tty`/`cwd` + title score (`rank=2` > `rank=1`); generic title w/o `tty`/`cwd` -> `max(pts_mtime, jsonl_mtime)`. | Zero-config; optional `session-hook` for non-`tmux` multi-window same-dir setups. |
| **Linux Wayland Global Hotkey** | Compositor hides focus; `tmux 3.2a` `CLIENT_FOCUSED` unreliable -> **fail-closed** (`ForegroundWindow()` empty). | Skips `tmux`, `sync_session`, workspace hotwords, remote prefetch -> `general` + `wl-copy`. | Zero repo leak; use `tmux` pane hotkey for CLI context. |
| **Local `tmux`** (WSL2 / macOS / Linux) | Queries attached client active pane (`pane_id`, `pane_pid`, `pane_tty`, `pane_current_path`, `pane_title`); **`pane_current_path` overrides stale `win.cwd`**. Linux pane hotkey passes `--tmux-socket/--tmux-pane/--tmux-client-tty` (same-UID socket verified). | Pane `#{pane_title}` or registry `tmux_pane`; zero-hook scan strictly scoped to active pane descendants + positive-evidence gates. Linux hotkey verifies pane active -> `tmux paste-buffer -d -p` (else clipboard). | Zero-config (WSL2/macOS/X11); `~/.tmux.conf` binding on Wayland. |
| **Desktop IDE (`coding_gui`)** | Skips terminal `sync_session`. `resolve_ide_workspace_cwd` via macOS `AXDocument` (`file://`) or title path/project name. | Workspace `git status` / `repo_files` / `shallow_files`. **Antigravity 2.0**: `conversation_summaries.db` (`ide_db_title`) -> `brain/<cid>`; legacy fork falls back to `ide_brain`. | Zero-config; isolated from background terminals. |
| **Everyday GUI (`general_gui`)** | Classified `general_gui`; skips terminal & workspace scans. | `general` mode (`personal.txt` only). **Exceptions**: ChatGPT/Codex (`codex_desktop_db`), Claude Desktop (`claude_desktop_code` / `claude_desktop_cowork`), and macOS Grok Bot (`grokbot_selection`) elevate to `agent` when verified local session matches. | Zero-config; cloud chats & empty Grok Bot chats stay `general`. |
| **Remote Desktop / VM** | `hotkey.yield_remote_desktop = true` matches `REMOTE_CLIENT_PATTERNS` (`mstsc`, Windows App, Parsec, RustDesk, VMware; exempts WSLg `msrdc.exe`). | Yields hotkey silently to remote desktop. | Zero-config. |
| **SSH Remote Linux** | **Phase 0 Remote Veto**: remote IDE, dedicated SSH client, remote title tag, or foreground interactive `ssh`. | Unlisted -> clean veto. Whitelisted `[remote] hosts` -> async `ssh -- <target> python3 -` probe (ETag + `50K` trim). | Veto zero-config; probe needs `[remote] hosts`. |

## 2. Local Terminal CLI Resolution

Supported CLIs: **Codex CLI**, **Claude Code**, **Antigravity CLI (`agy`)**.
All scanners exclude subagents (Claude `isSidechain`/`agentId`; AGY head `[Message]`/`<subagent_reminder>`/`[agy-run]`) and headless runs (`-p`, `--print`, `exec`, `app-server`, `mcp`, `acp`).

### 2.1 Tier 1: Title Fingerprints & Registry (`session_title.py`, `session_registry.py`)

- **OSC 2 / `#{pane_title}` formats**: `[claude:#id8]`, `[agy:#id8]`, `[codex:#id8]`, `[#id8]`, `[§id6+]` (6–36 hex or UUID), Codex `thread-id` full UUID.
- **Registry (`<runtime_dir>/sessions/<cli>-<id8>.json`)**: atomic `0700`/`0600` (`O_NOFOLLOW` + UID check on read), storing `session_id`, `jsonl_path`, `cwd`, `tty`, `tmux_pane`, `agent_pid`.
  - **`>= 8`-char tag**: O(1) registry hit; verifies live `agent_pid > 0` & CLI type (`agy` also checks `presence/<cid>.lock`).
  - **`6–7`-char tag** or hookless UUID: falls back to live `/proc` root sessions + storage scan, requiring live CLI confirmation.
- **WSL2 without `tmux`**: `win_shim.ps1` reads Windows Terminal title; `session-hook` or Codex `thread-id` gives O(1) Tier 1 binding across standalone tabs.

### 2.2 Tier 2: Heuristics, Positive Evidence & Broad-Root Refusal

#### Focus & PTY/Pane Scoping (`session_discovery.py`, `_tmux.py`)
- **macOS**: Ghostty `focused terminal` (`tty`/`cwd`/`pid`/`surface_id`); Terminal.app tab `tty`; iTerm2 `AEDeterminePermissionToAutomateTarget` precheck -> `tty`, or `collect_darwin_window_pty_tree` truncated at first controlling PTY.
- **Local `tmux`**: multi-client disambiguation via outer `window_tty`/`window_pid`, title markers, and client activity; scans active pane subtree only; `pane_current_path` overrides `win.cwd`.
- **Linux X11**: shared-server (`gnome-terminal-server`) or multi-tab `konsole`/`yakuake` w/o unique TTY -> `tty_ambiguous`; `xterm`/`urxvt`/`st` (`LINUX_NO_CTRL_SHIFT_V_TERMINALS`) copy to clipboard instead of Ctrl+Shift+V.

#### Unified Positive-Evidence Gates (Local + Remote)
- Process start time comes from `ps -o etime=` or `/proc/stat` `btime` + `/proc/<pid>/stat`; `PROC_START_TOLERANCE_SEC = 2.0` (`mtime >= proc_start - 2s`).
- **Claude `--resume <UUID>` / `--session-id <UUID>` (no `--fork-session`)**: explicit UUID outranks any open `.jsonl` FD.
- **Claude `--fork-session`**: excludes parent UUID on all paths (incl. `tmux` title check if any pane Claude proc excludes parent UUID w/o non-fork owner); requires `mtime >= proc_start - 2s` or unique new root FD.
- **Claude `--resume <name>` / `--continue` / `-c`**: w/o exact hook/title or unique open root `.jsonl` FD, **fail-closed** across Linux `/proc`, macOS TTY/`ps`/`tmux`, and SSH `/proc` (no same-dir guessing, no stale title, no turn-0 gate; multiple open root FDs stay ambiguous; macOS TTY/`ps`/`tmux` skips PID pinned to another UUID). Non-`tmux` SSH with explicit Tier 1 tag still falls back to storage (§4.3).
- **Fresh Claude** (incl. `--session-id <new-UUID>`): enforces `mtime >= proc_start - 2s`; opens local turn-0 gate until flushed.
- **Codex CLI**: observed open FDs with no `rollout-*.jsonl` -> turn-0 (no disk fallback); else verifies `source == "cli"`.
- **Antigravity CLI (`agy`) & Symmetric Deep-Read Floor**:
  - Reads `~/.gemini/antigravity-cli/conversation_summaries.db` (SQL JSON boundary filter, bounded remaining budget).
  - Deep reads sort by `jsonl_mtime` desc; on timeout with `< 2` valid candidates (0, or 1 being self), grants up to `2` symmetric floor reads across sources (skips `> 16 MiB`, reserves final slot for remaining eligible sources).
  - CID lookup preserves subagent veto + symlink alias match; DB lock/error skips AGY disk fallback without freezing incomplete state; partial-source timeout freezes healthy text while keeping hotword-scan retry cooldown.

#### Directory Disambiguation & Broad-Root Refusal
- **Broad-root deny list (`_BROAD_SYSTEM_DIRS_LOW` + `~`)**: rejects `~`, `/`, `/tmp`, `/var`, `/Users`, `/home`, `/mnt`, `/etc`, `/opt`, `/usr`, `/root`, `/srv`, `/Library`, `/System`, `/Applications`, `/private/*`, and WSL2 `/mnt/` slow mounts/symlinks (`is_wsl_slow_mount_path`).
- **Ranking**: exact (`rank=2`) > non-broad parent/child (`rank=1`), scored by title CLI word, basename, and Codex `thread_name`. Non-intersecting title or explicit Windows `cmd`/`PowerShell` -> empty (w/o `tty`/`cwd`, distinct paths sharing a basename still match by basename + recency).
- **Generic / bare-CLI titles w/o `tty`/`cwd`**: `Ubuntu`, `bash`, `zsh`, or bare CLI/spinner (`codex`, `✳ ...`) select `max(pts_mtime, jsonl_mtime)`; bare CLI/spinner skips unfocused background SSH probe.

#### Workspace Skeleton (`S1`) & Cold-Start Fallback
- **Git (`workspace_ctx.py`, `_remote_probe.py`)**: `git status --short` + single `git ls-files -z` (`256 KiB` cap drops trailing partial entry). Extracts `.agents/skills/<skill>/SKILL.md` (`skill_names`, max `16`, Stage 1 priority `6`) before compact `repo_files` (max `20`, `S1_MAX_TOTAL_CHARS = 2000`, `300s` cache; Stage 1 stems strip `/` and cap at `8`). Dirty cold cache does 1-level `.agents/skills` scandir w/o extra `git`.
- **Non-Git**: `read_workspace_shallow_files` (`os.scandir` root + 1 level, `<= 200` entries, top `20` files, `300s` cache; broad-root + WSL `/mnt/` refused).
- **Cold-Start (`refiner.cold_start_fallback = "auto" | "hotwords" | "off"`)**:
  - **Layer 0**: terminal miss (non-vetoed, safe focus `cwd`, `pane_current_path` > `win.cwd`) injects workspace skeleton + hotwords.
  - **Layer 1**: valid `workspace_cwd` and `!= "off"` (incl. `>= 4`-msg sessions & IDEs) injects `cold_start_prior_hotwords` from `rank == 2` Top-5 sessions (`60s` cache), ranked after manual/`skills`/`git`/current hotwords and before `BUILTIN_AGENT_HOTWORDS`.
  - **Layer 2**: `agent` + `"auto"` + `< 4` msgs -> freezes `<prior_session_reference>` (`<= min(40_000, max_chars // 2)`, 1K-bucket richness Top-5 across Claude/Codex/`agy`; AGY IDE isolated to `brain/`). Never enters `clean_turns`; retires on overflow/compaction.
  - **Turn 0 -> 1 Handoff**: turn-0 prior allowed **only** for unique live interactive local CLI w/o flushed log (refused on empty shell, multi-CLI ambiguity, desktop apps, remote `workspace`), passing `session_key = ""`. Cached by `(focus_id, cli_pid, canon_cwd)` (`16` entries, `600s` TTL). Turn 1 (`new_sid != cached_sid`) claims cached bytes **only** if non-empty `focus_id` matches and (if `cli_pid != 0`) consumer proves identical `cli_pid`.

## 3. Desktop GUI Routing (`coding_gui` & `general_gui`)

`classify_window_category` maps windows to `terminal`, `coding_gui`, or `general_gui` via process name + macOS `bundle_id` / X11 `WM_CLASS`.

### 3.1 `general_gui` Isolation & Desktop AI Elevations

Everyday apps skip `sync_session` and run `general` (`personal.txt` only). Three desktop clients dynamically elevate to `agent` unless `mode = "general"` is forced:

- **ChatGPT / Codex Desktop (`workspace_codex.py`, `matched_by = "codex_desktop_db"`)**:
  - Match (non-terminal): macOS `com.openai.codex`, or w/o `bundle_id` proc `ChatGPT` / titled `Codex`.
  - **Fail-closed DB**: reads `~/.codex/sqlite/codex.db` `local_thread_catalog` (`mode=ro`, WAL-safe, rejects symlinks & WSL `/mnt/`). Locked/corrupt/bad-schema `codex.db` -> **fail-closed** (never bypasses cloud veto). Only if absent, falls back to `~/.codex/state_5.sqlite` `threads` (`archived = 0`, `originator IN ('Codex Desktop', 'codex_work_desktop')`).
  - **Cloud veto & rollout check**: matches raw & suffix-stripped title (`- ChatGPT`/`- Codex`; rejects `ChatGPT`/`Codex`/`New Chat`; exact or `...`/`…` prefix). Any cloud hit (`source_kind == 'chatgpt'`, `host_id != 'local'`, empty `cwd`) or multi-repo tie vetoes immediately. Requires single non-broad local `cwd` + same-UID non-symlink `rollout-*.jsonl` matching `session_meta.id` (non-subagent, respects `state_5` `archived = 1`).
  - **Paste guard**: `same_window_verifier` re-checks title/session before paste -> `focus_changed` clipboard fallback.
- **Claude Desktop (`workspace_claude.py`, `matched_by = "claude_desktop_code" | "claude_desktop_cowork"`)**:
  - **macOS bounded AX BFS (`mac_shim`)**: runs only on `ptt_start`/`toggle`/`fg_window` for `com.anthropic.claudefordesktop` (skipped on `ptt_stop`/`cancel`). Read-only background BFS (`maxDepth = 12`, `maxNodes = 96`, `80ms` budget, `<= 5ms` early exit, never writes `AXManualAccessibility`) crosses shell `AXWebArea` (depth 8) to content `AXWebArea` (depth 9), emitting sanitized `AXTitle` + `page_url` (`scheme://host/path`, `<= 512` chars).
  - **URL-first routing**: trusted origins `app://localhost` or `https://claude.ai` + 36-char UUID -> `/cowork/local_<uuid>` (`local-agent-mode-sessions`), `/epitaxy/local_<uuid>` or `/code/local_<uuid>` (`claude-code-sessions`), verifying `sessionId == local_<uuid>` with zero dir scan. `/new`, `/chat/...`, bare routes, untrusted origins fail-closed. Without `page_url`: bare `" - Claude"` fails closed; `" - Claude Code"` uses `(mtime_ns, size)` cache fallback (transient I/O not negatively cached; unread/multi-session/cross-repo ties fail-closed).
  - **Dual-dir & JSONL validation**: scans `~/Library/Application Support/Claude` & `Claude-3p` (`<= 1 MiB`, non-symlink, `!isArchived`). Primary JSONL & Cowork `audit.jsonl` validate bounded `512` lines / `512 KiB` for matching `sessionId`/`session_id` + valid turns (rejects sidechain/conflicting SID; corrupt existing primary blocks `audit.jsonl` fallback).
  - **Cowork isolation & paste guard**: ignores `.../outputs`; parses `userSelectedFolders` + `resolvedFolderKinds` (single local dir binds `cwd`; unresolved keeps empty `cwd` + raw folders for conflict check); sets `authoritative_cwd` (blocks `/private/var/empty`, skips cross-CLI prior); `audit.jsonl` dedupes by `uuid` and `(message.id, role, cleaned_text)`. `same_window_verifier` re-fetches `page_url` + title via `fg_window` even if title unchanged (no second AX BFS in Cmd-V stage).
- **macOS Grok Bot (`workspace_grokbot.py`, `matched_by = "grokbot_selection"`)**:
  - **Window match & early desktop route**: matches `bundle_id == "com.anysphere.sand"` (non-terminal; process `"grok bot"` fallback when `bundle_id` absent). `_resolve_pipeline_window_routing` routes Grok Bot directly to the desktop path before explicit `agent` or terminal `cwd`/`tty` shortcuts (unless `window_title_override` is explicitly supplied), preventing background terminal `sync_session`, remote prefetch, or IDE `workspace_cwd` fallback.
  - **O(1) Base32 KV lookup & recording-start lock (no directory scan)**: reads `~/Library/Application Support/Grok Bot/sand-client-persistence/` with non-symlink directory checks and `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` bounded regular-file reads (`64 KiB` metadata / `8 MiB` replica). Resolves `sand.client.slice.client-meta.account-slot` -> `urllib.parse.quote(slot, safe="!'()*")` (aligned with JS `encodeURIComponent`) -> `selection.last-agent` (strict UUID) -> `transcript.replicas.<uuid>` via lowercase unpadded RFC 4648 Base32 `.blob` filenames; never scans `.blob` directories or picks by `mtime`/`lastActivityAt` (prevents background scheduled bots from cross-talking). At recording start, `VoiceDaemon` / `_OriginWindowProbe` captures the initial `(account_encoded, agent_id)` O(1); if the selection has already changed by Stage 1 (mid-recording or queued switch), Stage 1 marks `origin_drifted = True`, skips binding the new bot's context, and delivery falls back safely to clipboard.
  - **Active-tail overlap sync & `50K` sealed-chunk protection**: extracts strictly `kind == "message"` (`role == "user"`, `content: str`, ignoring `richText`) and `kind == "send-message"` (`message.type == "text"`, `message.content: str`; messages exceeding `64 Ki` chars are tail-truncated rather than dropped; skips `widget`/`auto-review-approval`/`secret-request`/`event`/`user-attachment`). `_ingest_grokbot_replica` short-circuits O(1) on unchanged 5-tuple `verified_stat` and tracks `(epoch_hint, last_max_seq)` (`SessionState.replica_cursor`), parallel `replica_turn_seqs`, bounded recent raw-entry identities (`replica_entry_identities`, at most 200 `(seq, id, timestampMs)` tuples covering non-text events without storing message body), and monotonic `replica_sealed_boundaries`: it rebuilds only on non-empty `epochHint` change or when `max_seq < last_seq` without consistent entry-identity overlap against tracked history (so deleting the current max-seq tail turn in a slid 200-entry window—even in event-heavy windows while a draft completes—drops only that turn without wiping out-of-window turns or earlier sealed chunks, while a real same-epoch reset with coincidental common phrases still rebuilds cleanly); otherwise it preserves slid-out turns (`seq < min_seq`), reconciles the overlapping 200-entry window in-place, keeps already-sealed `50K` prefix chunks immutable when only the open tail changes (even if a tail turn shrinks), and rolls back `replica_sealed_boundaries` only from the first mutated index when a late-completing streaming reply updates inside a previously sealed chunk (leaving all earlier unaffected `50K` chunks byte-identical); preserves prior state on transient unreadable/corrupt JSON.
  - **Account-scoped state isolation, decoupled paste guard, & zero local `cwd`**: `SessionMatch.account_scope` carries an opaque 12-hex SHA-256 digest of `account_encoded` so internal `SessionTracker._states` and refiner session/cache keys (`state_key = grokbot:<uuid>@<digest>`) stay isolated across accounts even on identical UUIDs, while public `session_key` (`diag.jsonl` / `status` -> `grokbot:<uuid>`, masked at display/probe boundaries) and opt-in transcript archives (`"agent": "grokbot"`) stay clean. Sets `cwd = ""` and registers `"grokbot_selection"` in `_AUTHORITATIVE_DESKTOP_MATCHED_BY` (skips git/repo/shallow/skill scans and cold-start priors); context loading is decoupled from delivery safety: `mode = "agent"` elevation happens only when context is enabled (`explicit_mode != "general"`) and `bool(snap.clean_turns)`, while identity binding and `same_window_verifier` still run even under explicit `general` mode or empty/missing replicas. When a Grok Bot window is focused but neither recording-start capture nor Stage 1 can read a valid `(account_encoded, agent_id)`, Stage 1 marks `origin_drifted = True` so delivery stays safely on the clipboard instead of auto-pasting blindly. `same_window_verifier` runs before the title-unchanged shortcut and re-reads `account-slot` + `selection.last-agent` O(1) to verify both account and `agentId == bound_sid` (without checking replica `mtime`, avoiding false clipboard fallbacks when the bot replies mid-refinement).

### 3.2 `coding_gui` & Antigravity Desktop (`workspace_ctx.py`, `workspace_agy.py`)

- **IDE workspace (`resolve_ide_workspace_cwd`)**:
  1. macOS `AXDocument` (`file://`) bounded upward walk to title project name or `.git`.
  2. Explicit title path (JetBrains `[~/repos/app]`, Sublime) or project-name match across active cwds & `~/repos`, `~/projects`, `~/code`, `~/Developer`, `~/Documents` deduped by `(st_dev, st_ino)` (unique `.git` wins; WSL2 avoids `lstat` on `/mnt/` and remote URIs).
- **Antigravity 2.0 (`ide_db_title`)**: isolated from `antigravity-cli`; reads `~/.gemini/antigravity` & `antigravity-ide` `conversation_summaries.db` (`mode=ro`, non-symlink), filtering `source != 'CORTEX_TRAJECTORY_SOURCE_CLI'`, `parent_conversation_id = ''`, `nesting_depth = 0`, `agent_name != 'avi-refiner'`. Rejects generic titles (`New Chat`, `New Conversation`, `Agent Manager`, `Welcome`); exact then `...`/`…` prefix (`>= 4` CJK / `>= 8` ASCII); tie-break `annotations/<cid>.pbtxt` -> `last_modified_time` -> `transcript` mtime. `_decode_structured_workspace_uri` accepts local `file://` & WSL `vscode-remote://wsl+...` only; attaches `same_window_verifier`.
- **Legacy Antigravity Fork (`ide_brain`)**: requires workspace clue; scans `brain/` `6h` (`64` entries, top `16` non-subagent) over 3 tiers: (1) `subagents/*.json` `workspaceUris`/`cwd`; (2) latest `<ADDITIONAL_METADATA>` majority; (3) `tool_calls` paths (`>= 2` hits & `>= 60%`).
- **Desktop Turn-0 Boundary**: all four desktop AI apps refuse local repo binding on turn-0 empty chats until first message creates title, route ID, or non-empty transcript.

## 4. SSH Remote Linux Routing (`remote_foreground.py`, `remote_ssh.py`, `_remote_probe.py`)

### 4.1 Phase 0 Remote Veto (Zero-Config)

Even with `[remote] hosts = []`, `detect_remote_foreground` vetoes all local sessions/`tmux`/caches on any of 4 triggers:
1. **Remote IDE**: `[SSH: host]` / Codespaces / Tunnel title, or non-`wsl+` `vscode-remote://` / `ssh://` URI (veto only, no SSH probe).
2. **Dedicated SSH client**: `PuTTY`, Windows `KiTTY` (distinct from macOS `net.kovidgoyal.kitty`), `MobaXterm`, `WindTerm`, `SecureCRT`, `Xshell`, `Termius`, `FinalShell`, `Electerm`.
3. **Remote title tag**: `[@host]`, `user@host:cwd`, `[user@host dir]$`, `ssh user@host` (excluding `collect_local_hostnames()`).
4. **Foreground interactive `ssh`**: focus TTY / window subtree / active `tmux` pane foreground pgrp (`pgrp == tpgid` Linux, `+` macOS) is interactive `ssh` (ignores `git`, `scp`, `BatchMode=yes`; WSL2 unfocused newer non-CLI SSH TTY -> neutral veto). Windows `ssh.exe` inside WT whose TUI wipes title needs remote `tmux set-titles` or `remote-title-hook.sh`.

### 4.2 Stateless Probe (`v=2`), ETag Short-Circuit & `400ms` Prefetch Budget

- **Transport (`build_safe_ssh_argv`)**: `ssh -T -x -a -o BatchMode=yes -o RequestTTY=no -o RemoteCommand=none -o ClearAllForwardings=yes ... -- <target> python3 -` feeds compressed stdlib `_remote_probe.py` on `stdin` (remote needs Python 3.10+ only; macOS/Linux short-path `ControlMaster`; WSL2 optional `ssh_bin = "ssh.exe"`).
- **Protocol `v=2` (v1-compatible)**:
  - Positive-evidence miss downgrades to `cli = "workspace"` / `matched_by = "remote_cwd_only"` with **`session_key = ""`** (prevents `AgyRefiner` ACP thread sharing).
  - **ETag short-circuit**: remote JSONL `(st_dev, st_ino, st_mtime_ns, st_size)` unchanged -> `not_modified` (skips full read/clean, refreshes `git status` as needed).
  - **`50K` aligned trim + single-trip cold-start**: `trim_turns_chunk_aligned` matches local `chunk_turns_for_refiner` byte-for-byte (`50K` chunks, `200K` window, `<6K -> 40K` compaction rescue). Same trip returns `prior_hotwords` (always if non-off), `prior_turns` (`<= min(40_000, max_chars // 2)` on real `< 4`-msg agent session in `auto` mode), `git status`, `repo_files`, `skill_names`, or `shallow_files` (remote broad-root refused).
- **Async Prefetch & Per-Host Breaker (`RemoteSshManager`)**:
  - Unlocked prefetch starts at `start_recording`; `sync_session` hits memory within `PREFETCH_FRESH_TTL_SEC = 15.0s`, else waits remaining `timeout_ms` (`400ms` default, `0..10000ms`; `0` = non-blocking) after subtracting local parse time before degrading smoothly.
  - Per-host breaker: `2` consecutive connect timeouts -> `60s` cooldown (`BREAKER_CONN_COOLDOWN_SEC`); auth/HostKey failure -> immediate `300s` cooldown (`BREAKER_AUTH_COOLDOWN_SEC`).

### 4.3 Remote `tmux` Ownership, Hook & Security Boundary

- **Remote `tmux` ownership**: checks `cwd_hint` match, title prefix `tmux`/`[tmux]`, non-generic `pane_title`, `pane_cwd` basename, or matching `#T [@#h]` pass-through tag.
  - **Unowned** (or explicit title tag absent from pane title/subtree/registry): skips remote `tmux`, runs non-`tmux` disambiguation or Tier 1 lookup (remote registry -> `/proc` -> storage).
  - **Owned**: verifies tags inside bound pane subtree/registry first (never global hijack of neighbor panes); unverified pass-through tag or idle shell downgrades terminally to `workspace` / `remote_cwd_only`.
  - Recommended remote `~/.tmux.conf`: `set -g set-titles on` and `set -g set-titles-string '#T [@#h]'`.
- **Optional `integrations/remote/remote-title-hook.sh`**: zero-dep OSC 2 hook emitting `<cli> · <dir> [#id8] [@host]` (updates `#{pane_title}` in `tmux`) for multi-connection / same-dir multi-session remote setups.
- **Security boundary**: SSH runs **only** on explicit `[remote]` whitelist match; fixed `-- <target> python3 -` blocks `-oProxyCommand` injection; `decode_probe_stdout` enforces `2 MiB` streaming compressed/decompressed cap (`MAX_DECOMPRESSED_STDOUT_BYTES`) + field whitelist.
