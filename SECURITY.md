# Security Policy

## Supported Versions

Security fixes are provided for the latest release on the `main` branch.

| Version | Supported |
| --- | --- |
| Latest released version | Yes |
| Older releases | No — please upgrade to the latest release |

## Privacy & Security Architecture

`agent-voice-input` is designed as a local-first desktop voice input tool with a minimal attack surface:

- **No telemetry or analytics reporting:** The project has no author-hosted backend or relay server and never phones home. Audio and session context are sent directly and only to the Stage 1 ASR and Stage 2 Refiner providers you explicitly configure, or that default `auto` mode selects from credentials already present on your machine (or an explicit Sign in with ChatGPT OAuth session created via `agent-voice-input auth login`).
- **Zero third-party Python runtime dependencies:** Core Python code runs strictly on the Python 3.10+ standard library alongside host OS tools (`ffmpeg`, macOS `swiftc`/`osascript`, Windows `powershell.exe`), minimizing third-party supply-chain risk.
- **Official ChatGPT OAuth (`chatgpt`) & Local Codex CLI (`codex-cli`) dual-channel boundaries:**
  - *Direct OAuth (`provider = "chatgpt"`, alias `codex`, recommended)*: Uses standard OAuth 2.0 Authorization Code + PKCE + OIDC against `https://auth.openai.com` and stores tokens locally in `<app_home>/auth/chatgpt.json` (`0700` directory, `0600` file, `O_NOFOLLOW`, atomic write, single-file symlinks rejected; completely isolated from `~/.codex/auth.json`, which is never read or symlinked). OIDC `id_token` signatures are verified locally via pure-stdlib RS256 against OpenAI's cached JWKS (`https://auth.openai.com/.well-known/jwks.json`, `0600` `jwks_cache.json`). `agent-voice-input auth logout` always clears local tokens atomically first before issuing a best-effort remote revocation request. Refinement is locked strictly to official `https://api.openai.com/v1/responses` (disallowing custom `base_url`, `api_key_env`, and `chat-completions`), and all config, refiner, and transport layers unconditionally reject any `chatgpt.com/backend-api/*` URL.
  - *Local Codex CLI (`provider = "codex-cli"`)*: Provides zero-extra-login Stage 2 refinement via the local official `codex app-server --listen stdio://` subprocess (upstream currently marks `app-server` `[experimental]`; requires `codex >= 0.177.3`), without ever reading or touching `~/.codex/auth.json`. The subprocess runs in an isolated empty `0700` directory with an allowlisted environment (stripping `OPENAI_API_KEY`, `CODEX_API_KEY`, `OPENAI_BASE_URL`, and shell hooks), disables built-in CLI tools/features via `-c features.<name>=false`, dynamically disables all user-configured MCP servers read from `config/read`, enforces `account.type == "chatgpt"` and empty `openai_base_url` before any inference (preventing silent paid API billing or third-party gateway redirection; note that if you have purchased optional extra ChatGPT usage credits on your subscription account, Codex CLI's own subscription billing applies), uses memory-only `ephemeral = true` threads (zero `~/.codex/sessions` writes), and enforces fail-closed event-stream tool sentinels + reverse-request rejection. Like `agy`, external offline `codex login` account switches cannot be detected at daemon startup without launching the CLI subprocess (runtime worker restarts flush the internal thread pool on account hash change). Neither path ever enables Fast mode (`codex-cli` never passes `service_tier`/`serviceTier`/`serviceTierForTurn`).
- **Strict local file permissions:** The application home (`~/.agent-voice-input/`), OAuth directory (`auth/`), hotwords directory (`hotwords/`), general dictation history directory (`general/`), opt-in archive directories (`audio/` and `transcripts/`), runtime directory, and cache directories are created with `0700` permissions (same-UID directory symlinks are allowed for the app home and `hotwords/` without mutating target permissions, while single-file symlinks on `auth/chatgpt.json`, `hotwords/personal.txt`, `general/history.json`, and archive target files are rejected). Credential files (`.env`) and configuration (`config.toml`) are created exclusively with `0600` permissions (`O_CREAT | O_EXCL | O_NOFOLLOW`) on initial `init` (`init --force` atomically replaces only `config.toml` via a same-directory temporary file and preserves any existing `.env`); `init` also creates a default-ignore `.gitignore` (tracking only `hotwords/`) so `.env`, `auth/`, `config.toml`, `general/`, `audio/`, and `transcripts/` are excluded from git by default. Runtime state snapshots, `auth/chatgpt.json`, `hotwords/personal.txt`, `general/history.json`, and staged failed recordings are atomically written with `0600` permissions, while `daemon.log` and opt-in `transcripts/YYYY-MM.jsonl` are appended with `0600` permissions.
- **Bounded local persistence:**
  - *Audio & full transcript archives (`[archive]`, off by default)*: Normal successful dictations never persist audio or full archive transcripts unless explicitly enabled. Audio is written (`0600`) only when (1) a post-recording pipeline failure/cancellation is queued for `retry` in `<runtime_dir>/failed/` (capped at the 10 most recent WAV files within 24 hours; recording-time cancellations drop immediately), or (2) you explicitly enable `archive.save_audio = true` (stored as `0600` MP3 under `~/.agent-voice-input/audio/<id>.mp3`, rolling cap `archive.audio_max_count = 1000`, `0` = unlimited). Monthly full transcripts are written (`0600`) only when you explicitly enable `archive.save_transcripts = true` (16-field JSONL under `~/.agent-voice-input/transcripts/YYYY-MM.jsonl`, recording only ASR draft/final text and flat metadata—including backward-compatible `agent` / `agent_session_id` and `version` / `build_id`, compatible with legacy 12/14-field records—never session context, hotword lists, or credentials).
  - *General-mode rolling dictation history (`[refiner.general_history]`, enabled by default)*: Enabled by default (`enabled = true`, `persist = "always"`) to preserve personal context across non-coding (`general`) apps for Stage 2 refinement only (strictly isolated from `agent` coding sessions and Stage 1 / single-hop ASR). Confirmed pasted `general`-mode outputs are stored locally in `~/.agent-voice-input/general/history.json` (`0700` dir / `0600` file, gitignored, atomic write, 40K-char default rolling cap, `8 MiB` hard file cap, keyed by redacted SHA-256 `receiver_fingerprint` and `scope`), with `redact_secrets` blocking any secret-bearing entry in full across all modes before entering memory or disk. One-line opt-outs: set `enabled = false` to disable completely (and clean any residual snapshot on next daemon start), `persist = "off"` for pure in-memory history cleared on restart, or `persist = "on_exit"` for zero disk footprint while running.
- **Secret redaction & remote allowlisting:** Logs, `doctor`, `diagnose`, `status`, and the local diagnostic log (`diag.jsonl`) redact configured secrets and omit spoken voice transcripts, session context, and hotword lists. Optional SSH remote context probing strictly requires explicit `[remote] hosts` allowlist entries and validates untrusted terminal OSC 2 titles before executing any remote probe.

### Trust Model

`agent-voice-input` targets a single-user desktop environment. Security boundaries focus on untrusted cross-boundary inputs (such as terminal OSC 2 window titles controlled by remote output, HTTP/API responses, and SSH remote probe output) and local multi-user file isolation (`0700`/`0600`). Adversarial attacks from processes already running under the same OS user UID are outside the threat model.

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

Instead, please report them privately using [GitHub Security Advisories](https://github.com/xiaohuaxi/agent-voice-input/security/advisories/new).

When reporting, please include:
- Affected `agent-voice-input` version and platform (macOS or Windows + WSL2)
- A clear description of the vulnerability and potential impact
- Minimal reproduction steps or proof of concept (without real API keys or private audio)

We aim to acknowledge new reports within 3 business days and coordinate a fix and disclosure timeline with you once confirmed.
