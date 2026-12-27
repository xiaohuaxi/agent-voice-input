# Hotwords Projection & AI-Driven Incremental Review

> **Audience**: AI coding agents modifying runtime hotword parsing/budgeting, CLI edits, `suppress.txt`, `hotwords-review.json`, or `.agents/skills/manage-hotwords/`.
> **Modules**: `hotwords.py`, `hotwords_budget.py`, `hotwords_edit.py`, `inline_hotwords.py`, `cli_hotwords.py`; skill `.agents/skills/manage-hotwords/scripts/{review_state,review_cycle,validate_hotwords,extract_corpus}.py`.

## 1. Data Layout, Single-Writer Ownership & Symlink Contract

All personal state lives under `~/.agent-voice-input/` (`AGENT_VOICE_INPUT_HOME` override; `.gitignore` ignores everything except `hotwords/`):

| File | Cap | Writer / Reader | Ownership & Isolation |
| :--- | :--- | :--- | :--- |
| `hotwords/personal.txt` | `256 KiB` / `2,000` | User / CLI / `apply` / daemon inline commands (§7, locked CAS); stat-validated hot-reload | **Runtime truth**. Plain WYSIWYG (`!pin`, `Term <- alias`, `#` comment). No machine metadata. |
| `hotwords/suppress.txt` | `256 KiB` / `2,000` | User / `apply` (`reject`) | **Permanent blocklist** (term or alias). **Never read on Stage 1/2 hot paths**. |
| `hotwords-review.json` | `2 MiB` (`0600`) | `review_cycle.py` exclusive | **Local-only state** (git-ignored). Deleting spares `personal.txt`/`suppress.txt`, resets pending/`defer`/ages/`local_note` to 30d scan. |

- **Symlink contract**: whole `hotwords/` or app home may symlink to same-UID dotfiles; individual files **must never be symlinks** (`lstat` + `O_NOFOLLOW`).

## 2. Dual-Track Runtime Projection (`hotwords.py`, `hotwords_budget.py`)

Storage stays decoupled from narrow ASR caps via deterministic runtime projection:

### 2.1 Stage 1: ASR Acoustic Bias (`project_stage1_hotwords`, `budget_hotwords_for_provider`)
- Priority: `!` pinned -> valid `<-` aliased canonical -> plain (preserves file order; skips oversized terms and backfills shorter ones).
- In `agent` mode, reserves **`30%` term slots** for dynamic session/workspace terms (first-pass personal char cap `70%`); when a dynamic reserve candidate collides case-insensitively with an overflowed `personal.txt` term, Pass 2 promotes it using the personal spelling while preserving dynamic reserve accounting; unused slots backfill with overflow personal terms then `BUILTIN_AGENT_HOTWORDS`.
- **Provider quotas (`HOTWORDS_QUOTA_SPECS`)**:
  - `dashscope` (`qwen3-asr-flash`): **`150` terms / `1,800` chars** (`\n` sep, newline-isolated under `常用技术术语：\n` with `\n\n` section separation to break enumeration recitation inertia)
  - `doubao`: `50` terms / `1,000` chars (`max_term_chars = 60`, `collapse_file_ext = True`)
  - `openai_keywords` (`gpt-transcribe`): `50` terms (native `keywords[]`, `sanitize_openai_keywords = True`)
  - `openrouter_keyterms` (verified models): **`1,000` terms** on `microsoft/mai-transcribe-2.5` (`50` terms on other verified OpenRouter models; `max_term_chars = 100`)
  - `whisper`: `35` terms / `353` chars (`、` sep)
  - `single_hop`: `350` terms / `3,000` chars (`, ` sep)
  - Unverified OpenRouter STT & DeepSeek ASR: `0` terms (rely on Stage 2).

### 2.2 Stage 2 & Single-Hop Block 0 (`format_stage2_vocabulary_hints_with_overflow`, `recall_stage2_overflow_vocabulary_hints`)
- Projects **manual `personal.txt` only** (zero dynamic terms -> byte-constant prefix-cache anchor).
- Priority: `!` pinned -> valid `<-` aliased -> plain file order, capped at **`350` items / `3,000` chars**, expanding `<-` with XML escaping.
- Dynamic project terms append to `final_block` via `format_dynamic_tail_vocabulary` (`<= 16` items / `400` chars, excluding `personal.txt` & aliases).
- **Post-Stage-1 Long-Tail Overflow Recall (`recall_stage2_overflow_vocabulary_hints`)**: personal entries overflowing Block 0 (`> 350` items or `> 3,000` chars) are captured per utterance and scanned deterministically in sub-millisecond time after Stage 1 ASR produces a draft (two-tier edge-aware ASCII word-boundary matching: explicit `<-` aliases first, then non-exact canonical case/form variants; capped at `<= 16` items / `500` chars). Hits are injected into `final_block` as a standalone `<vocabulary_hints read_only="true">` block immediately before `<asr_draft_to_clean>`—leaving Block 0 / `context_blocks` byte-identical (zero prefix-cache busting) and active in both `agent` and `general` modes (without leaking workspace dynamic terms).

## 3. Sandwich AI-Driven Review Pipeline (`review_cycle.py`)

Ordinary dictation without an explicit inline hotword command (§7) never auto-edits `personal.txt`. Offline evolution runs a 3-stage sandwich:

1. **Deterministic Unlocked `prepare`**:
   - Scans `transcripts/` + Claude/Codex/AGY root sessions from `cursor - 48h` (`CURSOR_OVERLAP_HOURS = 48`; cold default `30d`).
   - Runs `redact_secrets`, strips code/paste/logs/paths/URLs, drops `refiner_fallback = true` and `is_asr_hotword_loop_dirty` (prevents ASR loop recitation from skewing counts or masking dormant terms).
   - Runs `deduplicate_and_align_events` **before** `seen_events` filtering (skips paired events only when all constituent hashes are seen, preserving 48h-boundary pairs).
   - **B1 Batching (`build_b1_batches`)**: `25,000–35,000` chars (`~14K–18K` tokens), split at session boundaries (long sessions split at turn boundaries with 2-turn read-only overlap, no duplicate assistant expansion).
   - Emits `USER:` + `DIFF:` / `USER_REVERT:` by default; attaches `ASST(last)` (skipping progress-only) within `±2` turns **only** on 4 signals (`user_correction_signals`, `assistant_echo_signals`, `user_revert`, `novel_diffs`), deduped by `turn_id`. On-demand lookup via `expand-turns`.
2. **Mid-Tier AI Reading**:
   - Reads `batch_*.txt` and emits structured JSON only: `batches_completed` (must include 0-candidate batches or `verify` blocks cursor advance), `op`, `canonical`, `wrong`, `tier_hint`, whitelisted `reason_codes`, `cited_event_ids`.
3. **Deterministic `verify` Hard Gate**:
   - **Verbatim grounding**: `add_term` canonical must appear verbatim in pure user text (blocks assistant spillover & hallucination).
   - **3-chain alias closure & counter-evidence**: `add_alias` must close: (a) `draft -> final` same-span replacement, (b) same/adjacent-turn user self-correction, or (c) user mishearing + `ASST(last)` echo.
   - **Anti-self-excitation**: `existing_alias_hits` are split from `novel_diffs` and rejected (`existing_alias_self_excitation`).
   - **Full-index revert scan**: `_scan_all_revert_refs` populates `revert_refs` and blocks reverted `(canonical, wrong)` pairs from `pending_proposal` and watchlist promotion.
   - **Write-side zero-warning & `suppress.txt` gate**: enforces `<= 48` term chars, `<= 5` aliases, `3..24`-char aliases (rejects `<= 2`-char short aliases, self-aliases, collisions), routes `suppress.txt` hits to `rejected_candidates`, routes single-day weak items to `watchlist`, and outputs 6-provider dual-mode (`general` + `agent+20dyn`) + Stage 2 projection diffs.

### 3.1 Dual-Source Deduplication & `user_revert` Counter-Evidence

- **Tier 1 (`agent + agent_session_id`, cross-host allowed, `[-2m, +30m]`)**:
  - `tier1_exact`: NFKC-lowercased whitespace/punct-stripped exact match (1:1 consumed).
  - `tier1_substring`: `norm_len >= 8` substring in unclaimed turn buffer (matched slice consumed).
  - `tier1_fuzzy_revert`: `norm_len >= 20`, unique `SequenceMatcher >= 0.90` -> diffs `final` vs `submitted_user`, extracts word diffs, `±2`-char homophone context, and `draft -> final -> submitted_user` chain -> `user_revert = true`.
- **Tier 2 (no session ID / legacy 12-field / `general`, same-host only, `[-2m, +10m]`, `norm_len >= 12`)**:
  - Merges only on unique exact/substring match (no date-only ambiguity).
  - Multi-candidate ties or non-exact timestamps with text hits set `uncertain_match = true`, masked in `_effective_vote_stats` against overlapping same-host same-day (`[-2m, +10m]` across UTC midnight) session turns to prevent double-counting.

## 4. `suppress.txt` & `hotwords-review.json` v1 Contract

### 4.1 `suppress.txt` Grammar & Dual-Track Gate (`hotwords.py:parse_suppress_text`)
- Case-insensitive, `#` comments, half/full-width commas, max `SUPPRESS_MAX_RULES = 2,000`:
  - `Term`: whole-term block (`add_term` + all `add_alias` for `Term`).
  - `Term <- wrong1, wrong2`: targeted alias block only.
- Intentional differences from `personal.txt`: no 5-alias cap, no 2-char warning, shared wrong-form allowed across terms; bare `!` skipped with warning (`\!` escapes literal `!`); **trailing empty `Foo <-`** skipped as invalid (never widens to whole-term `Foo`).
- **Dual gate**: product `hotwords check` prints `[SUPPRESS WARN]` and exits **`0`** (`personal.txt` wins); skill `validate_hotwords.py --suppress` and `review_cycle.py` fail-closed non-zero on `has_read_error`, line warnings, or conflicts.

### 4.2 `hotwords-review.json` v1 Schema & Governance (`review_state.py`)
- Pinned `schema_version: 1` (non-int/bool/unknown -> `ReviewStateSchemaError`, never overwritten).
- Schema keys:
  - `schema_version`, `updated_at`, optional `local_note`
  - `cursors`: `{ "<host>:<src>": "<UTC ISO>" }`; `seen_events`: `{ "YYYY-MM-DD": ["<12hex>"] }`
  - `term_first_known`: `{ "<term_lower>": "YYYY-MM-DD" }`
  - `watchlist`: `{ "{kind}:{12hex}": { kind, canonical, wrong, first_seen, last_seen, days, hosts, sources, reason_codes, evidence_refs, revert_refs, deferred_at, deferred_until } }`
  - `pending_proposal`: `{ proposal_id, created_at, updated_at, next_item_seq, window, items[] }` (item keys: `id`, `op`, `canonical`, `wrong`, `tier_hint`, `reason_codes`, `days`, `hosts`, `sources`, `evidence_refs`, `revert_refs`, `independent_events`, `first_proposed_at`).
- **Privacy line**:
  - Entries forbid `_FORBIDDEN_FREETEXT_KEYS` (`reason`, `reason_text`, `explanation`, `note`, `notes`, `local_note`, `snippet`, `excerpt`, `quote`, `raw_text`).
  - Only 9 `ALLOWED_REASON_CODES` (`draft_final_diff`, `user_correction`, `assistant_echo`, `user_revert`, `semantic_domain_term`, `multi_day`, `cross_host`, `budget_pressure_dormant`, `conflict_with_suppress`) + refs `<src>:<host>:<YYYY-MM-DD>:<8hex>` persist.
  - Root-only `local_note` (`<= 500` chars, non-null if present, redacted) updates only via `set-note --note-stdin`/`--clear` under `app_home_lock`; preserved by `apply`/`commit-dreaming`; never touched/printed by Dreaming.
- **Cursors & `seen_events`**:
  - UTC monotonic advance only for `status == "ok"` sources with all touched batches verified.
  - `seen_events` keeps `45d` / `20,000` cap, pruning `> 3d` first (overflow inside `3d` window raises `SeenEventsOverflowError`).
- **`watchlist` & promotion**:
  - Key `"{kind}:{sha1(json.dumps([kind, canonical.lower(), wrong.lower()]))[:12]}"`, union `days` (keep `12`), `60d` decay, `400` cap protecting active `defer` (`14d` cooldown + post-`deferred_at` new-day evidence via `can_repropose_deferred`).
  - `promote_eligible_watchlist_entries` promotes `term`/`alias` with empty `revert_refs` (`alias`: `>= 2` days or `user_correction`; `term`: `>= 2` days, `user_correction`, or `draft_final_diff`).
- **`pending_proposal` & 4-state adjudication**:
  - Multi-night Dreaming keeps `proposal_id` & monotonic `next_item_seq` (never reuses `pN`), reconciles live files, flags exclusive ops `conflict: true`, caps `40` items (overflow -> `watchlist`).
  - Decisions: `accept` (writes `personal.txt`, no conflicting pair); `reject` (`add_term`/`add_alias` -> `suppress.txt`, maintenance ops never block term); `defer` (`watchlist` + `14d` cooldown); `undecided` (stays pending).

## 5. Lock Ordering, Atomic Writes & Crash Recovery

- **Directory locks without polluting external git dotfiles** (`_os_compat.acquire_dir_lock`, global lock order `review_and_hotwords_lock`):
  - POSIX uses directory-fd `fcntl.flock(LOCK_EX)` (zero `.lock` files); Windows uses `.dir.lock` inside managed `app_home` and a managed runtime sidecar lock (`<runtime_dir>/locks/hotwords-<sha256[:16]>.lock`) for external directories so git dotfiles stay clean.
  1. `realpath(<app_home>)` (`app_home_lock`, protects `hotwords-review.json`).
  2. `realpath(hotwords/)` (`hotwords_edit_lock`, mutex with CLI `hotwords add/remove`; deduped by `(st_dev, st_ino)`).
- Compute/AI/UI runs unlocked; microsecond lock only in `commit-dreaming` / `apply` (`set-note` takes `app_home_lock` only) via `replace_hotwords_file_if_unchanged(..., already_locked=True)`.
- **Atomic writes & 3-file order (no WAL)**:
  - `atomic_write_review_state` (`2 MiB`) and hotwords edits (`_atomic_write_bytes_0600`) both use `_os_compat.atomic_write_private_bytes(..., mode=0o600)`: creates an exclusive `O_CREAT|O_EXCL|O_NOFOLLOW` temp file, tightens POSIX `0600` / Windows protected NTFS DACL **before** writing bytes, loops until all bytes are written, runs `fsync`, replaces atomically via `replace_file` (with Windows transient sharing retries), and `fsync`s the parent directory on POSIX.
  - `apply` writes strictly: **(1) `personal.txt` -> (2) `suppress.txt` -> (3) `hotwords-review.json`**.
- **Recovery & CAS idempotence**:
  - Half-write crash: `show-pending` read-only reconciles (`reconcile_proposal_item`); next `apply` (incl. empty `decisions: {}`) or `commit-dreaming` converges state.
  - Retrying `apply` with `--dry-run` `expected_*_sha256` + `target_*_sha256` accepts disk matching either `expected` or exact `target`; concurrent edits raise `HotwordsConcurrentEditError`.
  - Corrupt JSON fails closed until clean 30d cold rescan (`prepare --reset-corrupt` -> `verify` sets `reset_corrupt_cold_rescan = true`) permits `--reset-corrupt`.

## 6. Dormant-Term Governance & Three Guardrails

- **Trigger (`dormant_scan_recommended`)**: Stage 2 `>= 85%` items/chars, or new personal terms crowded out on `dashscope`/`doubao` (`general` or `agent+20dyn`).
- **`dormant-scan`**: deterministic `90d` verbatim scan (term or alias >= 1 hit -> active; dual-host `--days 90` needs dedicated `--days 90` remote bundle or hits `remote_window_too_short`).
- **Coverage guard (`coverage_insufficient`)**: missing `--expected-hosts`, short remote window, source error, or empty corpus -> `insufficient_coverage_hold`.
- **Three guardrails** (enforced in `dormant-scan` **and** `verify` for `budget_pressure_dormant`; never auto-remove `protected_*`, `confirm_only_*`, or `insufficient_coverage_hold`):
  1. **Age `< 60d`** (`term_first_known`, `--min-age-days >= 30`, or missing) -> `protected_new` (`verify` blocks `remove_term`/`reposition`).
  2. **Inline `# keep`** (case-insensitive) -> `protected_keep` (`verify` blocks `remove_term`/`reposition`).
  3. **`!` pinned & personal/life**: `!` -> `confirm_only_pinned` (`verify` blocks `remove_term`); life comment or 2–3 char CN surname (excluding tech suffixes `器/机/端/库/表/码`) -> `confirm_only_personal_life` (human only).

## 7. Voice-Managed Personal Hotwords (Multilingual AI-Native Inline Commands · `inline_hotwords.py`)

- **Goal & config**: Allows dictating explicit personal-dictionary commands in **any language** (e.g., `"add KestrelDB to hotwords"`, `"把 KestrelDB 加进热词库"`, `"帮我看下配置，顺便把 KestrelDB 加到热词"`, `"the last one wasn't X, it's Y — add it to hotwords"`) across both `agent` and `general` modes during Stage 2 text refinement without extra LLM calls, without hardcoded language regex pre-gates, and without prefix-cache busting. Controlled solely by `[hotwords] inline_commands = true` (default `true`; single-hop audio models remain untouched). Natural-expression boundary (verified under ROADMAP #15): pure dictionary commands update `personal.txt` without pasting; ordinary speech self-corrections, hotword/ASR discussions, and recipient-facing dictation-typo clarifications without explicit dictionary-update intent never trigger `<avi_hotword_ops>` and preserve full clarification text intact; mixed utterances combining normal prose or a recipient-facing typo clarification with an explicit dictionary clause stay `mixed`, preserving the full prose/clarification while stripping only the dictionary-update clause (no separate `general_history` copy or extra toggle).
- **Lightweight per-turn `<recent_dictation>` & in-memory `RecentUtteranceBuffer`**:
  - `VoiceInputDaemon._recent_utterances` holds a pure in-memory TTL-scoped ring buffer (never persisted, never logged; defaults `maxlen = 2`, `ttl_sec = 180.0`, `max_field_chars = 180`) keyed by `(mode, scope_key)` (`session:<key>` or `ws:<cwd>` in `agent` mode; foreground app + `hwnd` + `title` + receiver generation in `general` mode, disabled when both `hwnd` and `title` are empty, on `origin_drifted`, `inline_commands = false`, or `no_paste = true`; replaced/cleared on refiner receiver or OAuth account switch regardless of `general_history.enabled`).
  - Normal and mixed utterances record `(draft, final)` only after `_contains_secret` confirms zero secret hits, and in `general` mode **only on confirmed paste (`paste_out.pasted == True`)** (clipboard-only or failed deliveries never enter the buffer); pure commands never enter the buffer. Whenever an inline command actually mutates `personal.txt` (`apply_res.changed == True`), both `pure_command` and `mixed` paths immediately call `clear_scope(scope_key)` on the current scope bucket (in `mixed`, clearing stale entries *before* recording the new clean utterance) so stale misheard drafts cannot poison subsequent turns.
  - Fields exceeding `180` chars strip `<avi_hotword_ops>` protocol blocks first and then apply non-CJK Unicode word/connector-boundary-safe head-tail truncation (`_truncate_recent_field`, protecting `._+-` adjacent to non-CJK letters/digits so tokens like `GoLand`, `café`, `C++Builder`, or `My.NET` are never sliced to manufacture false grounding). When `final` differs from `draft` only by clear prose punctuation or CJK spacing (`_is_punct_equivalent`, preserving ASCII-flanked separators such as `3：30` or `A，B`), the redundant `final` line is omitted. All 11 reserved boundary opening/closing tags (`_neutralize_reserved_boundary_tags`, including `<asr_draft_to_clean>`, `<task_reminder>`, `<avi_hotword_ops>`, `<recent_dictation>`, `<personal_hotword_command_exception>`, etc.) are uniformly neutralized inside `<recent_dictation read_only="true">`. Both the model-visible block and `_is_text_grounded` consume the exact same truncated/deduplicated tuple; `AgyRefiner` drops `<recent_dictation>` first when approaching its `175 KB` limit and clears turn grounding in sync.
- **Strict single-trailing-sentinel protocol, anti-swallow fallback, grounding & protection**:
  - When `asr_draft` itself contains a literal `<avi_hotword_ops`, `strip_and_parse_inline_hotwords` refuses op authorization (`ops=()`) and preserves the dictated text intact (backfilling `asr_draft` if the model replaces the entire turn with a protocol block); otherwise it strips all `<avi_hotword_ops>` tags (preserving prose after self-closing or stray closing tags and non-protocol JSON lacking `"v"`, while any unclosed `<avi_hotword_ops>` sentinel clears `clean_body` so the caller directly backfills `asr_draft` instead of truncating trailing prose) and authorizes ops **only** for a single, closed `<avi_hotword_ops>{"v": 1, "ops": [...]}</avi_hotword_ops>` block at the very end of output (trailing whitespace only). Multiple blocks, unclosed/stray tags, non-trailing blocks, malformed JSON/schema, forged `</asr_draft_to_clean` boundaries in `asr_draft`, or batches where every op is rejected by validation/grounding/secret filters all return `kind="normal"` with `ops=()` so callers safely fall back to `asr_draft` instead of silently swallowing user speech; `kind="pure_command"` is classified **only** when `>= 1` valid op survives and no business body remains. Bare `{"v": ..., "ops": [...]}` JSON payloads containing a valid op name without `<avi_hotword_ops>` tags (when `asr_draft` contains no `"ops"`) are intercepted as protocol echo in `_run_refiner_retry_loop`, falling back to `asr_draft` and blocking stateful session commit.
  - Grounding & deliberate canonical-restoration rule: `add_term.term`, `add_alias.term`, and `set_case.term` intentionally allow model spelling restoration from speech/context (e.g., `PyZerokit`, `headless`), while `add_alias.alias`, `remove_term.term`, and **both** `term` and `alias` on `remove_alias` are strictly grounded against the current draft and the exact injected `<recent_dictation>` after stripping `<avi_hotword_ops>` tags using `NFC + .lower()` (aligned with `hotwords.py` entry identity: `Éclair` ↔ `éclair` grounds while `Maße` never grounds `Masse`) and Unicode non-CJK word/symbol boundaries (preserving CJK substring matching and high-confidence 2-char CJK aliases when explicitly cited; 2-char pure-ASCII `add_alias` targets such as `ai`/`go` are rejected online with `short_ascii_alias` to prevent `hotwords check` warnings while 2-char CJK aliases remain allowed). Secret detection (`_contains_secret`, including CJK-adjacent ASCII tokens) fails closed across the entire batch with a generic toast.
  - **`set_case` casing update & safe folding (`v: 1` compatible)**: `set_case` takes only `term` (no `alias`) and distinguishes explicit capitalization updates from conservative `add_term` (which always preserves existing `personal.txt` casing); `validate_hotword_term` rejects reserved `\!`-prefixed inputs so canonical terms round-trip identically across `personal.txt` and `suppress.txt`. In `_validate_and_fold_ops`, validated forward `remove_term(X) + add_term(x)` with `X.lower() == x.lower()`, no same-case overlap across the `remove_term` and `add_term` sets, and no rejected `add_term`/`set_case` for the same `term_low` folds safely into `set_case(x)` without deleting lines (recording whitelisted informational `folded_remove_add`, excluded from `INLINE_HW_REJECT` in `diagnose.py`), while any contradictory combination (same-case `remove_term + add_term`, reverse/interleaved `remove_term + add_term`, `remove_term + set_case`, or `remove_term` paired with a rejected `add_term`/`set_case` for the same `term_low`) rejects **all** ops for that `term_low` (including `add_alias`/`remove_alias`) as `conflict` while preserving valid ops for other independent terms; redundant `add_term` is dropped alongside `set_case`, repeated `set_case` keeps the last target, and `set_case` is never folded into `add_alias` and executes before `add_alias` for the same term. On execution: hitting an existing `personal.txt` term rewrites **all** matching valid physical lines in place via `hotwords_edit._replace_term_case_in_place` (preserving `!` pins, `# keep` and inline comments, raw `<-` alias formatting, and EOL on normal lines; unusual non-ASCII leading whitespace falls back to normalized `_rewrite_raw_line_with_entry` with post-rewrite identity re-verification, dropping non-ASCII indent and normalizing alias separators; exempt from `suppress.txt` and exact at-cap `2,000`-entry limit, while already over-cap files remain rejected at snapshot read; idempotent zero-write when bytes are unchanged; populates `updated_cases` with HUD `"done"` and `已改大小写：Old→new` toast); missing terms (builtin/dynamic-only or new) upsert at tier 2 top under full `add_term` guardrails (`suppress.txt` fail-closed, alias conflict, entry limit) and report under `added_terms`.
  - `apply_inline_hotword_ops` runs synchronously at ordered commit time (`seq_id`) under a single bounded-timeout `hotwords_edit_lock` (`INLINE_HOTWORDS_LOCK_TIMEOUT_SEC = 2.5s`; lock contention skips safely with a busy toast and log notice instead of blocking subsequent ordered commits) + CAS `replace_hotwords_file_if_unchanged` write to `personal.txt` (auto hot-reloaded on the next utterance via stat-validated cache). `selftest_wav` (including `deliver=True`) and `probe_route` always force preview-only `dry_run=True` and never mutate `personal.txt`.
  - Protection guardrails: `remove_term` refuses `!`-pinned entries and `# keep` entries (`protected` skip; `remove_alias` and `set_case` remain allowed while preserving `!` and `# keep` protection); `add_term`, `add_alias`, and missing-term `set_case` upserts read `hotwords/suppress.txt` under the same edit lock and refuse blocked terms/aliases (`suppressed` skip, fail-closed when `suppress.txt` is unreadable).
- **Commit-time delivery, toast & privacy boundaries**:
  - `pure_command` (valid ops `>= 1`, empty body): never pastes, never touches clipboard, never writes `general_history`, and on complete ASR (`asr_missed_chunks == 0`) never stashes to `failed/` (even on write error, protected skip, or idempotent no-op), clears the main `refining` HUD, and emits a Chinese result toast via `layer="toast", clear_main=False` (`once` CLI prints `[hotwords] ...` to `stderr`; `dry_run=True` previews without writing `personal.txt`). When `[archive]` is explicitly enabled (`save_transcripts` or `save_audio`) and all normal archive gates pass (`res.ok`, `res.asr is not None`, `asr_missed_chunks == 0`, non-`selftest_wav`/`probe_route`), `pure_command` (`delivery_status == "inline_command"`) archives under the exact same 16-field contract (`draft` = raw command dictation, `final` = `""`, zero context/hotwords/secrets).
  - `mixed`: strips the command tag/clause, pastes only `clean_body` (and records clean text to `general_history` if enabled), applies ops atomically when `asr_missed_chunks == 0`, clears stale `RecentUtteranceBuffer` entries in the same scope before recording the new clean utterance when `personal.txt` changed, and emits the toast (suppressed when delivery fails or partial-ASR warning owns the toast slot).
  - **Partial-ASR chunk-miss rule (`asr_missed_chunks > 0`)**: forbids `personal.txt` writes for **both** `pure_command` and `mixed`, retains `failed/` audio stashing and the `partial_asr` warning for retry, and for `pure_command` **still never pastes** raw spoken command text (`ok=False`, `skipped_reason="partial_asr"`, `delivery_status="undelivered_recoverable"` / `"undelivered_unrecoverable"`).
  - **Privacy red line**: `diag.jsonl`, `status`, `last_result`, and logs record only safe enums/counts (`inline_hotwords_kind`, `inline_hotwords_ops`, `inline_hotwords_changed`, optional bool `inline_hotwords_error`, and sparse whitelisted `inline_hotword_reasons` capped at 8 `^[a-z0-9_]{1,40}$` codes)—never hotword terms, aliases, raw speech, or toast copy.
