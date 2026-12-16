# Refiner Context Layout, Prefix Caching & Prompt-Injection Defense

> **Audience**: AI coding agents modifying Stage 2 prompts, reference block chunking, multi-API serialization, prefix caching, or output sanitization.
> **Modules**: `prompts.py`, `llm_common.py`, `general_history.py`, `general_history_store.py`, `openai_oauth.py`, `refiner_core.py`, `refiner_responses.py`, `refiner_codex_cli.py`, `refiner_agy.py`, `refiner.py`, `hotwords_budget.py`, `session_model.py`, `_remote_probe.py`.

## 1. Shared Pre-Serialization Chunk Pipeline

All Stage 2 refiners build `(context_blocks, final_block)` via `refiner_core.py:build_refiner_request_blocks` in strictly **static-to-dynamic monotonic** order.
- `AgyRefiner` adds a `175,000` B UTF-8 guard in §2.1.
- Single-hop `attach_single_hop_context` reuses `build_refiner_context_chunks`, Block 0 `<vocabulary_hints>`, and `format_workspace_git_block` without `<asr_draft_to_clean>` / `REFINER_TASK_REMINDER`.

```text
System Prompt: resolve_refiner_prompt(cfg, mode="agent"|"general", has_personal_history=bool)
  REFINER_HEADER + DICTATION_GOAL_AND_RULES + MODE_GUIDANCE [+ GENERAL_PERSONAL_HISTORY_GUIDANCE] + OUTPUT_LINE
  + [optional extra_instructions] + CODEX_NO_TOOLS_NOTE  (idempotent, all providers)
------------------------------------------------------------------------------
context_blocks[0]      (optional, agent & general, byte-constant across turns)
  <vocabulary_hints read_only="true">  <= 350 items / 3,000 chars (personal.txt)
context_blocks[1]      (optional, agent cold-start, <= min(40_000, max_chars//2))
  <prior_session_reference read_only="true" scope="same_workspace_previous_session">
context_blocks[m..k-1] (agent: forward-anchored 50K blocks; OR general opt-in: 10K blocks, 40K cap)
  <session_reference_log read_only="true">   (agent sealed + active trailing block)
  <personal_dictation_log read_only="true">  (general opt-in sealed + active trailing block)
------------------------------------------------------------------------------
final_block            (per-turn dynamic tail)
  1. [optional agent] <workspace_git_status read_only="true">
     (cwd, git status, repo_files, skills <= 2,000 chars + <= 16 / 400c dynamic terms)
  2. [optional agent & general] <vocabulary_hints read_only="true">
     (post-Stage-1 recalled long-tail personal entries overflowing Block 0, <= 16 / 500c)
  3. <asr_draft_to_clean> current ASR draft </asr_draft_to_clean>
  4. <task_reminder> sandwich tail reminder (edit latest draft only, plain text)
```

### 1.1 Block Stability, Compaction Rescue & Eviction Invariants

- **Block 0 `<vocabulary_hints>` (`hotwords_budget.py:format_stage2_vocabulary_hints`)**:
  - Projects **manual `personal.txt` only** (zero dynamic/git terms -> byte-constant cache anchor).
  - Priority: `!` pinned -> valid `<-` aliased -> plain file order; capped at **`350` items / `3,000` chars**, flattened newlines + XML-escaped.
- **Cold-Start `<prior_session_reference>` (`<= 40,000` chars)**:
  - Active when `mode == "agent"`, `cold_start_fallback == "auto"`, and `< 4` msgs (or verified local CLI turn-0).
  - Budget is `min(40_000, max_chars // 2)` on **rendered text**; oversized boundary turns tail-slice (`slice_prior_turns_tail`).
  - Picks from `rank == 2` same-dir Top-5 sessions (Claude/Codex/`agy`; `1K`-char richness buckets -> `mtime` tie-break).
  - Turn-0 block caches by `(focus_id, cli_pid, canon_cwd)` (`16` entries, `600s` TTL); turn 1 claims it only on matching non-empty `focus_id` & non-zero `cli_pid` (note: turn 0 routes via `ws:<cwd>`, turn 1 via `<cli>:<sid>`).
  - Non-empty `SessionState.cold_start_prior_chunk` sets `cold_start_prior_checked = True` and stays **frozen across turns even past 4 msgs**, retiring once (`cold_start_prior_retired = True`, never re-attached) on window overflow (`200K`), compaction, remote eviction, or `cwd` switch.
- **Forward-Anchored `50K` `<session_reference_log>` & `M-C` Compaction Rescue**:
  - Local `chunk_turns_for_refiner` and remote `trim_turns_chunk_aligned` share identical forward greedy sealing: **`50,000` chars/chunk** (`DEFAULT_REFINER_CHUNK_CHARS`, or `max_chars // 4`), **`200,000` chars** default window.
  - Overflow drops oldest sealed block(s); outer tag omits `chunk="i"` so surviving `~150K` stay byte-identical until next `~50K` fill.
  - **Cross-CLI `M-C` rescue (`apply_compaction`)**: on Claude `compact_boundary`, Codex top-level `compacted` (not `event_msg.context_compacted`), or `agy` `CHECKPOINT`, if retained text `< 6,000` chars (`COMPACTION_THIN_CHARS`), backfills pre-compaction tail up to **`40,000` chars** (`COMPACTION_RESCUE_MAX_CHARS`) ahead of compaction seed (drops only prior synthetic summary slot; preserves `retained_context`/`replacement_history`).
- **Dynamic Tail `final_block`**:
  - `<workspace_git_status read_only="true">` sits inside `final_block` (cwd, `git status --short`, `repo_files`, `skills` `<= 2,000` chars + `format_dynamic_tail_vocabulary` `Additional context terms (read-only): ...` `<= 16` items / `400` chars excluding `personal.txt` & aliases; standalone shell if no git block).
  - Post-Stage-1 recalled personal overflow entries (`hotwords_budget.py:recall_stage2_overflow_vocabulary_hints`, `<= 16` items / `500` chars for entries exceeding Block 0's `350` items / `3,000` chars) attach as a standalone `<vocabulary_hints read_only="true">` block (via `normalize_reference_block_body`) right before `<asr_draft_to_clean>`. Zero Block 0 / `context_blocks` cache busting; `has_vocabulary_hints` covers both Block 0 and tail recall for `strip_vocabulary_hints_echo`.
  - `general` mode omits `<workspace_git_status>` & dynamic workspace terms while still forwarding personal `recalled_vocabulary`. When `[refiner.general_history]` is disabled (default) or empty and no overflow recall fires, `general` keeps at most Block 0 `<vocabulary_hints>` with unchanged `REFINER_GENERAL_SYSTEM_PROMPT` and `REFINER_TASK_REMINDER`.
- **Opt-In `general` Personal Dictation History (`general_history.py` + `general_history_store.py`, Stage 2 only)**:
  - `general_history.py` remains a Tier 1 pure in-memory zero-I/O core (`GeneralHistoryStore`); optional disk persistence lives in Tier 2 `general_history_store.py` (`<app_home>/general/history.json`, `0700`/`0600`, non-blocking dir-fd `flock`, `8 MiB` hard cap, Schema v1 JSON with redacted SHA-256 `receiver_fingerprint`, no TTL). Controlled by `[refiner.general_history] persist = "always" | "on_exit" | "off"` (default `"always"`): `"always"` loads after `daemon.lock` and atomically persists after each bucket commit; `"on_exit"` deletes `history.json` immediately after startup load and flushes on graceful exit (including `SIGHUP` and urgent `SIGTERM`); `"off"` (or `enabled = false`) runs pure in-memory and removes residual snapshots without creating an empty `general/` dir. When disabled (default), the daemon does not instantiate `GeneralHistoryStore` (`None`) and all requests/prompts stay byte-identical. Strictly isolated from `agent` mode (neither read nor written when `eff_mode != "general"`), fail-closed on `origin_drifted` (both read and write blocked), skipped on single-hop passthrough reads, and never injected into Stage 1 ASR or single-hop ASR.
  - Admission runs strictly inside the ordered commit gate AFTER `try_commit()` and confirmed paste (`pasted == True`), accepting successful Stage 2 refinement (excluding unrefined short-draft empty-output backfills via `RefinerResult.draft_backfilled`) or `single_hop_passthrough`, while excluding cancel, failure, `asr_draft` fallback, focus-drifted `copied_only`, `origin_drifted`, partial ASR (`asr_missed_chunks > 0`), `selftest_wav`, `retry`, `file`, `no_paste`, `refiner=off`, empty text, and any entry matching `redact_secrets` (skipped whole across all modes including `off` before entering memory or disk). On runtime OAuth hot-reload receiver/account change, the daemon atomically freezes/replaces `GeneralHistoryStore` and deletes the old snapshot, while in-flight tasks bind `(utt_refiner, utt_history, pinned_profile, expected_account_sub)` together and fail closed on cross-account send. (External OS-keyring `agy` and lazy-loaded `codex-cli` account switches are not detected offline; see §2.1.)
  - Entries are formatted as `[MM-DD HH:MM App] body` (process/bundle display name only, never window titles) and joined with `"\n\n"` (natively aligned with `_agy_head_cut_reference_block` `"\n\n["`). Each entry runs `normalize_reference_block_body` individually on `append`, while chunk rendering and `format_personal_dictation_chunk` never re-run global lenticular bracket pairing across entries (preserving prefix monotonicity).
  - Forward-anchored `10,000`-char sealed chunks (`chunk_chars`, `500..max_chars`, default `10000`) within `40,000`-char budget (`max_chars`, allowed `1000..200000`), evicting the oldest whole sealed chunk on overflow (incrementing per-bucket `eviction_epoch`) so surviving sealed `<personal_dictation_log>` blocks remain byte-identical.
  - `scope = "global"` (default) keeps `session_key = ""` (reusing the default per-daemon shared HTTP cache key); `scope = "app"` buckets losslessly by `bp:`/`bid:`/`proc:` percent-encoded `bundle_id`/`process` (encoding both when present to prevent shared `WM_CLASS` collisions such as `Tk`, with `#<16hex>` SHA-256 suffix when overlong), passes the consistent per-bucket `avi-general:app:<id>` HTTP cache key from turn 1 onward (even when history is empty), enforces a cross-bucket LRU cap (`max(200_000, max_chars * 4)`, max 32 buckets), and skips unknown-app/Wayland utterances.
  - Priority guidance (`<vocabulary_hints> > <asr_draft_to_clean> > <personal_dictation_log>`) is injected via `REFINER_GENERAL_HISTORY_SYSTEM_PROMPT` only when `<personal_dictation_log>` is actually attached (`REFINER_TASK_REMINDER` and `GENERAL_MODE_GUIDANCE` stay unchanged).

## 2. Six Wire-Protocol Topologies & Prefix Caching

Five active refiner classes (plus `NoopRefiner`) map onto **6 wire topologies**:

- **Responses SSE**:
  - `OpenAIResponsesRefiner` (`chatgpt` / alias `codex` via official OpenAI OAuth, default official `openai` via API key, or explicit `api="responses"`).
  - System: `instructions`; `context_blocks`: `input[i]` (`role="developer"`, `input_text`); `final_block`: `input[k]` (`role="user"`).
  - Cache: `store=False`, `stream=True`, `prompt_cache_key = UUID5` sent **only** to strict official `https://api.openai.com/v1/responses`; ChatGPT OAuth adds the compliant `session-id` sticky-routing header (standard `User-Agent`, no cookie jars).
- **Google Native (`:generateContent`)**:
  - `GeminiRefiner` (`gemini` default or `googleapis.com` w/o `/openai`).
  - System: `systemInstruction.parts[0].text`; `context_blocks` + `final_block`: flat `contents[0].parts[0..k]` (`role="user"`), hitting implicit prefix cache.
- **OpenRouter Multi-Part (`cache_control`)**:
  - `OpenAICompatibleRefiner` (`openrouter` non-empty `anthropic/*`; `google/*` w/ `history_blocks >= 2`).
  - System: `messages[0]`; `messages[1].content` array `{"type":"text"}` + `cache_control: {"type":"ephemeral"}` + top-level `session_id` on `openrouter.ai`.
- **Chat Completions Flat String**:
  - `OpenAICompatibleRefiner` (`deepseek`, `dashscope`, `volcengine`, `groq`, `siliconflow`, `openai-compatible`, custom/chat `openai`, compat `gemini`, other `openrouter`).
  - System: `messages[0]`; `messages[1].content` single `"\n\n"`-joined string (`session_id` on `openrouter.ai`, `prompt_cache_key` on `api.openai.com` only).
- **AGY ACP Persistent Incremental**:
  - `AgyRefiner` (`refiner.provider = "agy"`), single persistent `agy acp` worker (`60m` idle TTL, `session/list` warmup).
  - Cold: `[avi-refiner]\n` header + `175,000` B UTF-8 guard; warm: header omitted, `compute_context_delta` suffix/new blocks only, reuses `conversation_id` KV state.
- **Codex App-Server Persistent Incremental**:
  - `CodexCliRefiner` (`refiner.provider = "codex-cli"`, also `auto`-detected after official `chatgpt` OAuth), single persistent `codex app-server --listen stdio://` worker (`60m` idle TTL, 4-step handshake warmup).
  - Cold: `thread/start(ephemeral=True)` with dual developer-layer instructions (`baseInstructions` + `developerInstructions`) and full `context_blocks + final_block`; warm: `compute_context_delta` incremental suffix/new blocks only (no `175K` head-cut needed).

### 2.1 Critical Per-Topology Invariants

#### Responses SSE (`refiner_responses.py`)
- **Locked `role="developer"`**: OpenAI `/v1/responses` (`store=False`) indexes leading `developer` blocks for prefix caching (`~91%`–`99%` hit rate; downgrading to `role="user"` dropped prefix cache hits to `0%` in earlier `/responses` benchmarks). Never downgrade to `user`.
- **Strict official endpoint & privacy key**: `_derive_session_uuid` hashes `session_key` (`ws:<cwd>` fallback, then instance UUID; scoped as `chatgpt:<account_sub>:<raw_key>` for ChatGPT OAuth) via `UUID5` (zero raw path leak). `prompt_cache_key` is emitted **only** when `_is_strict_official_openai_responses_url` matches official `https://api.openai.com/v1/responses` so local session identifiers never leak to third-party gateways.
- **ChatGPT OAuth (`provider = "chatgpt"`, alias `codex`)**: Pinned strictly to `https://api.openai.com/v1/responses` (`tools=[]`, `tool_choice="none"`, `parallel_tool_calls=False`, standard `User-Agent`, compliant `session-id` sticky-routing header; `base_url`, `api_key_env`, and `chat-completions` disallowed). Built-in default model is `gpt-6.1-terra` with default `refiner.effort = "low"` across `chatgpt`, `codex-cli`, and `openai` (explicit `model = "gpt-6-luna"` on `chatgpt` and official `openai` still defaults to `effort = "none"`).
- **Pinned `401` single refresh & `429 subscription_sharing_*` fast fallback**: On HTTP `401`, ChatGPT OAuth performs at most one forced refresh pinned to the exact same `(oauth_profile, account_sub)` and refuses retry if the account switched or the rejected token repeats. On HTTP `429` or SSE errors carrying whitelisted `subscription_sharing_*` codes (e.g., `subscription_sharing_usage_limit_exceeded`), fails fast (`retry_kind="never"`) and degrades directly to raw ASR draft (pointing usage-limit errors to `https://chatgpt.com/settings/usage`).

#### Google Native (`refiner.py:_build_gemini_contents`)
- Single `role="user"` turn with flat `parts`; **no synthetic `model: "Understood."` turn** (prevents `<50K` Block 0/`prior` invalidation & chat continuation).

#### OpenRouter & Official Host Whitelist (`llm_common.py:openrouter_cache_breakpoints`)
- `anthropic/*` (non-empty `context_blocks`): `sealed = offset - 1` (`history_blocks <= 1`) else `offset + history_blocks - 2`; breakpoints on `(sealed, total - 1)` filtered by **`idx >= 0`** (avoids `-1` indexing without Block 0).
- `google/*`: single breakpoint at `offset + history_blocks - 2` **only when `history_blocks >= 2`** (truly sealed block); `<= 1` falls back to the Chat Completions Flat String topology to avoid `20s+` synchronous `cachedContents` rebuilds.
- Never injects `session_id` / `prompt_cache_key` into custom `openai-compatible` gateways (avoids strict-schema `400`).

#### AGY ACP (`refiner_agy.py`)
- **`175,000` B UTF-8 hard guard (`_AGY_MAX_PROMPT_BYTES`)**: prevents `agy acp` (v1.5.21) silent tail truncation above `192,000` B UTF-8 (drops `<asr_draft_to_clean>`/`<task_reminder>` while returning `end_turn`), enforced before send and at `_run_acp_session` entry.
- **Cold & warm tail degradation (`_agy_fit_full_prompt` / warm resume)**:
  - Mandatory `[avi-refiner]\n + sys_prompt` + `final_block` (if optional tail blocks push cold base or warm `delta_blocks + final_block` over `175,000` B, degrades step-wise: keep `recalled_vocabulary` without `<workspace_git_status>` -> bare draft-only `final_block`; only falls back to cold rebuild on warm over-budget or raises non-retryable `payload_too_large` -> `asr_draft` if bare draft still exceeds the limit).
  - Keeps intact Block 0 (`has_input_vocab` tracks static `context_blocks[0]` only; if dropped for huge draft, refines normally but **never commits `conversation_id`**).
  - Keeps newest history blocks; first overflowing reference block is UTF-8 head-cut (`_agy_head_cut_reference_block`, tail `>= 2048 B`, aligned `"\n\n["` -> `"\n"`, intact tags).
- **Logical watermark & state hygiene**:
  - `_AgyThreadState.sent_blocks` keeps **untrimmed** `tuple(context_blocks)` (`has_prior` tracks `kept_prior`).
  - `_compute_agy_context_delta` sends newline-aligned tail suffix + new blocks (`96%+` `<5m` warm hit).
  - Over-budget warm delta switches in-attempt to bounded cold rebuild (never sends partial delta to old CID).
  - Clears CID/`sent_blocks`/`has_prior` only after positive bytes written to `session/prompt` or explicit `source == "conversation"` miss (pre-write failures preserve CID for warm retry); commits only on non-fallback, non-cancelled, in-budget turns with intact Block 0.
- **`general` thread policy (`refiner_agy.py`)**:
  - When `[refiner.general_history]` is disabled (default), uses `scope = "app"` (no multi-app ACP pool), or carries no `<personal_dictation_log>` blocks, `AgyRefiner.refine` keeps every `general` turn isolated in a fresh ACP session (`thread_state = None`).
  - When opted in (`general_history.enabled = True`), `scope == "global"`, `eff_mode == "general"`, and `<personal_dictation_log>` is attached, `AgyRefiner` reuses a single persistent ACP thread `("avi-general:global", "general")` capped at `60` turns (`_AGY_GENERAL_HISTORY_MAX_TURNS`, or smaller positive `refiner.session_max_turns`), with `_compute_agy_context_delta` + `_agy_head_cut_reference_block` support for `<personal_dictation_log>`.
  - **Deliberate state boundary**: Strict post-paste admission governs `GeneralHistoryStore` (committed log). By contrast, the single persistent `AgyRefiner` ACP conversation is a same-process single-user attempt log—deliberately kept outside the ordered commit gate and free of cross-thread invalidation callbacks so `N=2` concurrent bursts stay non-blocking. Un-admitted turns (e.g., focus-drifted `copied_only`) remain inside the ACP attempt log and yield an empty warm delta on the next turn until natural rollover (60 turns or whole-chunk eviction). Both `sent_blocks` byte-prefix mismatch and per-bucket `eviction_epoch` increment trigger automatic cold rebuild (handling even identical-text eviction when `max_chars == chunk_chars`); a cold build whose `<personal_dictation_log>` was head-cut under `175,000` B refines normally without committing CID/`sent_blocks` so the logical watermark never drifts.

#### Codex App-Server (`refiner_codex_cli.py`)
- **`auto` routing & single-probe pass-through**: `config.py` stays zero-subprocess in routing (`needs_codex_cli_auto_probe` short-circuits whenever provider is neither `auto`/`codex-cli`, or explicit `base_url`/`api_key_env`/non-auto `api` or official `chatgpt` OAuth locks `auto`). Synchronous entrypoints (`daemon.py`, CLI commands, `diagnose.py`, and `voice-eval` scripts) resolve credentials, ChatGPT OAuth status, `codex-cli` probe (`resolve_codex_cli_status`: skipped in hermetic test envs without `CODEX_BIN`, `3.0s` hard timeout with `killpg`, allowlisted child env scrubbing API keys/base URLs/shell hooks), and refiner provider through the single composed entry `refiner.py:resolve_pipeline_snapshot` (returning an internal `PipelineSnapshot` with lazy `.explain(...)`; non-blocking guards like `daemon.py`'s `allow_codex_probe=False` and ASR-only checks stay outside it). `auto` priority: explicit hints -> official `chatgpt` OAuth -> `codex-cli` (`state == "chatgpt"` selected; `state == "error"` fail-closed locked to `codex-cli` with `ready=False` to prevent silent paid API billing; `missing_cli`/`skipped`/`not_logged_in`/`other_auth` fall through) -> `REFINER_AUTO_PRIORITY` -> `off`. Daemon OAuth hot-reload seamlessly switches `codex-cli <-> chatgpt` on `auth login`/`auth logout`, retiring the old worker and freezing/clearing `GeneralHistoryStore` on receiver fingerprint change.
- **Launch isolation & 4-step worker handshake**: Spawns `codex app-server --listen stdio://` in a dedicated empty `0700` `<runtime_dir>/codex-cli-refiner/empty` directory with allowlisted child env, `-c model_provider="openai"`, `-c project_doc_max_bytes=0`, `-c project_doc_fallback_filenames=[]`, `-c web_search="disabled"`, and 13 `-c features.<name>=false` flags (never passes `service_tier`/`serviceTier`/`serviceTierForTurn` and never `--strict-config`). Handshake executes (5s/step): (1) `initialize` (`experimentalApi: False`, `optOutNotificationMethods` for deltas) + `initialized`; (2) `account/read(refreshToken=False)` strictly requiring `account.type == "chatgpt"` (tracks irreversible SHA-256 prefix of `userId` to flush the in-memory thread pool on cross-account worker restart; never logs email/raw `userId`); (3) `config/read(cwd=empty_dir, includeLayers=True)` rejecting non-`openai` `model_provider` or non-empty `openai_base_url` (anti-hijack billing gate) and collecting all `mcp_servers` across merged config + layers to pass `{name: {"enabled": False}}` on every `thread/start`; (4) `model/list(modelProvider="openai")` with `nextCursor` pagination, selecting default `gpt-6.1-terra` (limited fallback to `gpt-6-luna` only when model is implicit; explicit `refiner.model` requires exact match) and default effort `"low"` (validated against `supportedReasoningEfforts`).
- **Ephemeral thread LRU, rollover & cleanup**: Single `_worker_lock` serialization with `ephemeral=True`, `approvalPolicy="never"`, `sandbox="read-only"`, dual developer-layer instructions (`baseInstructions` + `developerInstructions` overriding user-layer `~/.codex/AGENTS.md`), and zero `~/.codex/sessions` pollution. Coding threads cache by `(session_key, mode)` (LRU cap `32`); `general` threads reuse `("avi-general:global", "general")` only when `general_history.enabled` + `scope == "global"` + `<personal_dictation_log>` attached. Rollover triggers on `max_turns` (`min(cfg_max_turns, 20)` or `20`), `last.inputTokens >= 120_000` (from `thread/tokenUsage/updated.last`, never cumulative `total`), `eviction_epoch` change, or delta mismatch; never calls `thread/revert`. Disused/evicted/one-shot threads call best-effort `thread/unsubscribe`, and the worker rotates when idle after `128` created threads (plus `60m` idle timer).
- **Fail-closed tool sentinels & cancellation**: Consumes only notifications matching `(active_thread_id, active_turn_id)`, takes final text strictly from `item/completed` `agentMessage`, and whitelists only `{"userMessage", "agentMessage", "reasoning"}` across `item/started`, `item/completed`, and `turn/completed`. Any non-whitelisted item or server reverse request (`id` + `method`) immediately replies with JSON-RPC rejection, issues `turn/interrupt`, invalidates the thread, and raises non-retryable `source="tool"`/`"denied"` -> `asr_draft`. User cancellation sends `turn/interrupt` with a `500ms` grace window (keeping the worker alive on clean `interrupted` completion, escalating to `stop_process_group` on timeout/desync).
- **Bidirectional runtime status sync (`CodexRuntimeStatus`)**: `CodexCliRefiner` tracks the latest persistent runtime availability snapshot (`runtime_status() -> CodexRuntimeStatus | None`, protected by `_state_lock`) without altering `RefinerResult`: persistent failures (`missing_cli`, `auth` -> `not_logged_in`/`other_auth`/`error`, `config`, `usage_limit`) record `ready=False` while keeping `state` strictly within the existing 6-state `codex_cli_state` closed set (`usage_limit` and `config_error` use `state="error"` + `status_category`, never inventing new `codex_cli_state` values); successful refinement flips back to `ready=True, state="chatgpt", status_category=""`. Transient/single-utterance events (cancel, lock timeout, ordinary turn timeout, tool sentinel, echo rejection, draft backfill) never alter `runtime_status`, and `ready=False` is purely observational (never blocks next-utterance recovery or falls back to paid APIs). `VoiceInputDaemon._sync_codex_cli_pipeline_status` bidirectionally syncs `active_pipeline["refiner"]` (`ready`, `codex_cli_state`, `status_category`, `model`, redacted `reason`) and rebuilds `summary` under `_lock` after verifying `self.refiner is refiner` (blocking late writes from retired instances), and `cli_common._format_pipeline_rows` surfaces `status_category` with backward compatibility for legacy snapshots.
- **`general_history` fingerprint boundary**: `normalize_receiver_base_url("codex-cli", ...) -> "codex-app-server"` and `compute_receiver_fingerprint` hashes `["v1", "codex-cli", "codex-app-server"]` (matching `agy`'s provider-level `["v1", "agy", "agy-acp"]`, and strictly isolated from `chatgpt` OAuth accounts and API providers). Both local CLI channels intentionally stay at provider-level fingerprinting without startup synchronous subprocess probing (which would break `config.py` / daemon zero-subprocess lazy startup, add blocking startup latency, or read external credential stores such as `~/.codex/auth.json` or the OS keyring) and without mid-run `GeneralHistoryStore` clearing when a lazy `codex-cli` worker later observes a `userId` hash change on restart (which flushes only the in-memory worker thread pool, avoiding unexpected mid-session history wipes or cross-thread store churn). Users who switch local `codex` / `agy` accounts and want immediate isolation can delete `<app_home>/general/history.json` or temporarily set `persist = "off"`.

## 3. Prompt-Injection Defense, Fidelity & Hard Red Lines

### 3.1 Framing, Zero Deliberation & Sandwich Boundary (`prompts.py`, `config.py`)
- History uses third-person `[Speaker]` / `[CLI Agent]` (avoids `User`/`Assistant` turn-taking bias).
- `CODEX_NO_TOOLS_NOTE` appended idempotently everywhere; unset `refiner.effort` defaults to `"low"` for `chatgpt`, `codex-cli`, `openai`, `agy`, and `openrouter` (`"none"` when explicitly set to `gpt-6-luna` on `chatgpt` / official `openai`), or `"none"` elsewhere.
- **Rule 4**: protects A-not-A questions (`是不是/有没有/能不能`) from polarity-flipping deletion or answering.
- **Rule 6**: preserves native proper nouns unless an explicit `<-` alias in `<vocabulary_hints>` overrides spelling; never wraps identifiers/filenames/commands in unsolicited backticks.
- **Trailing `<task_reminder>` (`build_final_refiner_block`)**: always immediately follows `<asr_draft_to_clean>`, leveraging recency bias to edit only the latest draft.

### 3.2 `7 + 1` Reserved Boundary Tag Neutralization (`_remote_probe.py:_neutralize_reserved_boundary_tags`)
- Applied via `normalize_reference_block_body` in `format_prior_session_reference_chunk`, `format_session_reference_chunk`, `format_workspace_git_block`, single-hop `attach_single_hop_context`, and per-entry in `GeneralHistoryStore.append` (plus idempotent boundary neutralization in `format_personal_dictation_chunk`; Block 0 uses full XML escaping).
- Whitelist (8 tags, case-insensitive, single-line followed by whitespace/`/`/`>`/EOL): `vocabulary_hints`, `prior_session_reference`, `session_reference_log`, `personal_dictation_log`, `workspace_git_status`, `asr_draft_to_clean`, `task_reminder`, `session_context` -> replaces opening `<` with `&lt;`.
- **Three invariants**:
  1. **Never** escape `&` or ordinary `<` (`Vec<T>`, `a < b`, existing `&lt;`) -> strictly idempotent & prefix-monotonic (re-wrapping `AgyRefiner` suffix never creates `&amp;lt;`).
  2. **Never** escape user draft inside `<asr_draft_to_clean>`.
  3. **Never** run global `html.unescape` on output.

### 3.3 Echo Rejection, Passthrough & Hard Red Lines (`refiner_core.py`)
- **Unified protocol-block echo rejection**: `_run_refiner_retry_loop` (all 5 active refiners) calls `_is_protocol_block_echo(out_txt, clean_draft)` against `_TASK_REMINDER_PHRASE_MARKERS`, `_PROTOCOL_HEADER_MARKERS` (incl. `"additional context terms (read-only):"`, `"skills (spelling reference only):"`), `read_only="true"` tags, standalone/tail `</personal_dictation_log>`, and mimicked `[MM-DD HH:MM ...]` personal-log entry prefixes absent from `clean_draft`. Hits raise `_RefinerAttemptError("refiner echoed protocol block", retry_kind="never")` -> `used_fallback="asr_draft"`, fallback HUD, blocks `AgyRefiner` / `CodexCliRefiner` thread watermark commit.
- `_clean_out` strips benign outer `<asr_draft_to_clean>` / `<vocabulary_hints>` only when absent from `clean_draft`.
- **Passthrough & fallback no-strip invariant**: `NoopRefiner`, `single_hop_passthrough`, and `_fallback_result` run only `strip_lenticular_artifacts(clean_draft).strip()` (drops empty `【】`), **bypassing `_clean_out`** so dictated tag literals survive intact.
- **Hard Red Lines**:
  - Refiner is strictly plain-text no-tools (no tool calls or approvals; `codex-cli` enforces fail-closed event-stream interception on built-in CLI tool declarations and immediately interrupts/discards any tool attempt).
  - Dual ChatGPT subscription paths: `chatgpt` (alias `codex`) runs solely via standalone official OpenAI OAuth (`openai_oauth.py`, `0600` `<app_home>/auth/chatgpt.json`) directly to `https://api.openai.com/v1/responses`; `codex-cli` delegates solely to local official `codex app-server` after verifying ChatGPT subscription via `account/read` + `config/read`. Neither path ever reads/symlinks `~/.codex/auth.json`.
  - **NEVER enable Fast mode** (`service_tier="fast"` or any param/config/env; `codex-cli` never passes `service_tier`/`serviceTier`/`serviceTierForTurn` and only inherits whatever tier the user configured in Codex).
  - **NEVER call or probe any `chatgpt.com/backend-api/*` route** (`is_forbidden_chatgpt_backend_api_url` / `_is_forbidden_chatgpt_backend_api_url` unconditionally blocks all `chatgpt.com/backend-api/*` URLs across config, refiner, and transport layers).
