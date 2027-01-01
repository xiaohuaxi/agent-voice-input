**English** | [简体中文](providers.zh-CN.md)

# Providers, Models & Configuration Recipes

> **Status Legend**: `✅` Hardware-verified on real devices · `🧪` Implemented & covered by offline tests/CI, seeking field reports.

## Mainstream Stage 1 (ASR) Providers

| Provider | Default Model | Hotwords / Context | Highlights & Best Fit |
| :--- | :--- | :--- | :--- |
| **Alibaba Bailian (`dashscope`)** `✅` | `qwen3-asr-flash` | **150 terms / 1,800 chars** + recent dialogue | Top choice for Chinese & mixed CN/EN dictation; 32 kbps MP3 pre-compression (`>= 3s`, WAV fallback); wide hotword capacity and low latency ([API Key Console](https://bailian.console.aliyun.com/)) |
| **OpenRouter (`openrouter`)** `✅` | `microsoft/mai-transcribe-2.5` | Native `keyterms` (**1,000 terms** on `mai-transcribe-2.5`; 50 on other verified models) | ~`$0.10/hr` base rate; 32 kbps MP3 pre-compression (WAV fallback); top accuracy + native keyterms; preferred `auto` default ([API Keys](https://openrouter.ai/keys)) |
| **Doubao (`doubao`)** `✅` | `bigmodel` | **50 terms / 1,000 chars** + dialogue | Fast Mainland China alternative; single-header `DOUBAO_SPEECH_API_KEY` (no `APP_ID` required) |
| **OpenAI (`openai`)** `✅` | `gpt-transcribe` *(also `gpt-4o-transcribe`)* | Native `keywords[]` (**50 terms** on `gpt-transcribe`) | Strong English & multilingual STT; 32 kbps MP3 pre-compression on official endpoints (`>= 15s`, WAV fallback); pairs natively with `gpt-6.1-terra` refinement |
| **DeepSeek (`deepseek`)** `✅` | `deepseek-asr` | None *(rely on Stage 2 refiner)* | Official `/v1/tools/asr` with 21-language auto-detect; ultra-low cost single-key two-stage |
| **Google Gemini (`gemini`)** `✅` | `gemini-3.7-flash` | Stage 2-grade **350 items / 3,000 chars** + 50K context | Native **single-hop** multimodal audio + context refinement (skips Stage 2) |

## Stage 2 (Refiner) Quality Tiers

- **Tier 1 — Recommended (Best Refinement Quality)**: **`chatgpt`** *(alias `codex`; official Sign in with ChatGPT OAuth via `agent-voice-input auth login`, `gpt-6.1-terra` with default `effort = "low"`, Fast mode off by default—opt-in per turn via `[refiner] fast = true`)*, **`codex-cli`** *(`gpt-6.1-terra`, default `effort = "low"`, zero-extra-login via local official `codex app-server` when signed into Codex CLI with a ChatGPT subscription)*, **`agy`** (`gemini-4-hydrogen` default / optional `gemini-helium`, explicit opt-in via local AGY CLI `>= 1.6.7` in isolated per-instance storage), **`openrouter`** (`google/gemini-3.8-flash`, default `effort = "low"`), **`openai`** (`gpt-6.1-terra`, default `effort = "low"`), and **`gemini`** (`gemini-3.7-flash`). These models handle mid-sentence self-corrections, mixed CN/EN technical terminology, and long-session grounding noticeably better than lightweight domestic models—prefer them whenever refinement quality matters most.
- **Tier 2 — Budget / Single-Key Convenience**: **`deepseek`** (`deepseek-flash`), **`dashscope`** (`qwen3.8-flash`), and **`volcengine`** (`doubao-seed-2-0-mini-260428`). Fast and inexpensive for 1-key Mainland China setups, with slightly weaker complex edit accuracy than Tier 1.

## Recommended Combinations by Scenario

| Scenario | Stage 1 (ASR) | Stage 2 (Refiner) | Keys / Setup Needed |
| :--- | :--- | :--- | :--- |
| **Best Quality with ChatGPT / AGY Subscription** | `dashscope` `✅`, `openrouter` `✅`, `doubao` `✅`, `openai` `✅`, or `deepseek` `✅` | `chatgpt` `✅` *(recommended; auto-selected first after `auth login`)*, `codex-cli` `✅` *(zero-extra-login via local `codex app-server`; auto-detected second)*, or `agy` `✅` *(explicit opt-in)* | 1 Stage 1 speech key + `agent-voice-input auth login` (or existing ChatGPT `codex` / `agy` CLI login) |
| **Mainland China Daily Driver (CN / Mixed CN–EN)** | `dashscope` (`qwen3-asr-flash` `✅`, 150 terms / 1,800 chars) or `doubao` (`bigmodel` `✅`, 50 / 1,000) | Tier 1: `chatgpt` `✅` / `agy` `✅` / `openrouter` `✅` *(or Tier 2 budget: `deepseek` `✅` / `dashscope` `✅`)* | `DASHSCOPE_API_KEY` or `DOUBAO_SPEECH_API_KEY` + ChatGPT OAuth / preferred Stage 2 key |
| **Global / Aggregator Single-Key (High Quality)** | `openrouter` (`microsoft/mai-transcribe-2.5` `✅`, ~$0.10/hr, two-stage) or `openai` (`gpt-transcribe` `✅`) | `openrouter` (`google/gemini-3.8-flash` `✅`) or `openai` (`gpt-6.1-terra` `✅`) | Just 1 key: `OPENROUTER_API_KEY` or `OPENAI_API_KEY` |
| **Minimal 1-Key Budget or Single-Hop** | `deepseek` `✅` *(budget two-stage)*, `dashscope` `✅` *(two-stage or `qwen3.8-omni-flash` single-hop)*, or `gemini` `✅` *(native single-hop)* | Built-in default for two-stage, or skipped in single-hop | Just 1 key: `DEEPSEEK_API_KEY`, `DASHSCOPE_API_KEY`, or `GEMINI_API_KEY` |

> **OpenRouter**: Use OpenRouter in **two-stage** mode (`microsoft/mai-transcribe-2.5` + `google/gemini-3.8-flash`). Single-hop multimodal chat-audio on OpenRouter is intentionally omitted from recommended recipes because skipping explicit cache writes on `< 50K` sessions makes repeated single-hop audio calls pricier than two-stage.
>
> **Two-stage vs. Single-hop**: **Two-stage** gives the widest provider choice (including 1-key `openrouter` and `deepseek`), lets you reuse ChatGPT (official OpenAI OAuth) or AGY subscriptions for top-tier refinement, and handles long technical dictation most reliably. **Single-hop** (`gemini`, DashScope `qwen3.8-omni-flash`, OpenAI `gpt-audio-1.5` / `gpt-audio-mini`, or zero-API-key local CLI single-hop via `codex-cli` / explicit opt-in `agy`) is simpler with one request and sends audio plus session context directly to that single multimodal provider. In particular, explicit `[asr] provider = "agy"` (`🧪`) is a fast zero-API-key out-of-the-box / fallback option (completing even long clips in a few seconds with no external ASR key), but its long-form dictation accuracy trails two-stage ASR + refiner and pure silence can occasionally hallucinate—stick to two-stage for heavy long-form dictation.
>
> **Local / self-hosted models**: A generic `openai-compatible` custom `base_url` hook exists (`🧪`); first-class verified support for compact local ASR + refiner setups is planned for **`v1.1+`**.

---

## Complete Built-in Provider Matrix

Configuration priority: `CLI flags > ~/.agent-voice-input/config.toml > built-in defaults` (root overridable via `AGENT_VOICE_INPUT_HOME`). Credentials live in `~/.agent-voice-input/.env` (see [`config.example.env`](../config.example.env)).

| `provider` | Stages | Status | Built-in Default `asr.model` | Built-in Default `refiner.model` | Credential Source / Env |
| :--- | :--- | :---: | :--- | :--- | :--- |
| **`chatgpt`** *(alias `codex`)* | `refiner` | `✅` | — | `gpt-6.1-terra` *(default `effort = "low"`; official `https://api.openai.com/v1/responses`; `base_url`, `api_key_env`, and `chat-completions` disallowed)* | Official Sign in with ChatGPT OAuth (`agent-voice-input auth login`, stored in `0600` `<app_home>/auth/chatgpt.json`; never reads `~/.codex/auth.json`; Fast mode off by default, opt-in per turn via `[refiner] fast = true`) |
| **`codex-cli`** | `asr`, `refiner` | `✅` | `gpt-6.3-astra` *(native audio single-hop via local `codex app-server`; 32 kbps MP3 up to 610s when `ffmpeg` is available, 180s serial WAV fallback if `ffmpeg` is absent or MP3 encoding fails, always serial, default `effort = "low"`; conservatively auto-selected only with zero ASR keys/OAuth/other refiner; reused-cache estimate ~13% ProLite / ~60%+ Plus weekly at 1h/day)* | `gpt-6.1-terra` *(falls back to `gpt-6-luna` when unlisted unless explicit; default `effort = "low"`; `base_url`, `api_key_env`, and non-`"auto"` `api` disallowed)* | Local official `codex` CLI (`>= 0.177.3`, `codex app-server`, ChatGPT subscription only; never reads `~/.codex/auth.json`; dynamically disables MCP servers & tools; Fast mode off by default, opt-in per turn via `[refiner] fast = true` without editing `~/.codex/config.toml`) |
| **`agy`** | `asr`, `refiner` | `✅` (`refiner`)<br>`🧪` (`asr`) | `gemini-helium` `🧪` *(explicit opt-in native audio single-hop via local `agy acp >= 1.6.7`, never chosen by `auto`; default `effort = "low"`; 32 kbps MP3 up to 610s with `ffmpeg`, 180s serial WAV fallback; implicit fallback limited to `gemini-4-hydrogen`, Claude/Orchestrator rejected; fast zero-API-key fallback, though long-dictation accuracy trails two-stage and pure silence may hallucinate)* | `gemini-4-hydrogen` *(optional `gemini-helium`; default `effort = "low"`; explicit opt-in only, never chosen by `auto`)* | Local `agy` CLI (`>= 1.6.7`, isolated per-instance zero-tool `agy acp` stdio JSON-RPC; does not inherit global `~/.gemini/config/{settings,hooks,mcp_config}.json`; per-turn isolated audio uploads under `brain/<sid>/.user_uploaded/` are deleted immediately after each audio turn without following symlinks; one-time legacy cleanup: preview with `agy conversations clean --agent avi-refiner --dry-run`) |
| **`deepseek`** | `asr`, `refiner` | `✅` | `deepseek-asr` *(official `POST /v1/tools/asr`; `asr.api = "auto"` only; 21-language auto-detect, no hotwords/language params)* | `deepseek-flash` | `DEEPSEEK_API_KEY` *(compat: `API_KEY_DEEPSEEK`; 1 key runs full two-stage)* |
| **`dashscope`** | `asr`, `refiner` | `✅` | `qwen3-asr-flash` *(or single-hop `qwen3.8-omni-flash`)* | `qwen3.8-flash` | `DASHSCOPE_API_KEY` *(compat: `ALI_API_KEY`)* |
| **`doubao`** | `asr` | `✅` | `bigmodel` | — | `DOUBAO_SPEECH_API_KEY` *(single-header `X-Api-Key`, no `APP_ID` needed; compat: `DOUBAO_ASR_API_KEY` or legacy `DOUBAO_ASR_APP_ID` + `DOUBAO_ASR_API_KEY`; `asr.doubao_resource_id = "auto"` prefers sync `volc.bigasr.auc_turbo` with cached fallback to `volc.seedasr.auc` / `volc.bigasr.auc`)* |
| **`volcengine`** | `refiner` | `✅` | — | `doubao-seed-2-0-mini-260428` | `ARK_API_KEY` *(compat: `VOLCENGINE_API_KEY`, `HUOSHAN_API_KEY`)* |
| **`openrouter`** | `asr`, `refiner` | `✅` | `microsoft/mai-transcribe-2.5` *(~$0.10/hr, 32 kbps MP3 upload, native `keyterms` up to 1,000 terms)* | `google/gemini-3.8-flash` *(default `effort = "low"`)* | `OPENROUTER_API_KEY` |
| **`gemini`** | `asr`, `refiner` | `✅` | `gemini-3.7-flash` *(single-hop)* | `gemini-3.7-flash` | `GEMINI_API_KEY` |
| **`openai`** | `asr`, `refiner` | `✅` | `gpt-transcribe` *(or single-hop `gpt-audio-1.5` / `gpt-audio-mini`)* | `gpt-6.1-terra` *(default `effort = "low"`)* | `OPENAI_API_KEY` |
| **`groq`** | `asr`, `refiner` | `🧪` | `whisper-large-v3-turbo` | `llama-3.3-70b-versatile` | `GROQ_API_KEY` |
| **`siliconflow`** | `asr`, `refiner` | `🧪` | `FunAudioLLM/SenseVoiceSmall` | `Qwen/Qwen2.5-7B-Instruct` | `SILICONFLOW_API_KEY` |
| **`openai-compatible`** | `asr`, `refiner` | `🧪` | `gpt-4o-mini-transcribe` *(needs `base_url`)* | *(needs explicit `base_url` + `model`)* | `api_key_env` or `OPENAI_API_KEY` *(loopback URLs need no key)* |
| **`off`** | `refiner` | `✅` | — | *(Stage 2 disabled; raw Stage 1 output)* | None |

### Built-in `auto` Resolution Order

- **`asr.provider = "auto"`** (default): when an explicit `asr.model` unambiguously belongs to a provider with configured credentials (and `base_url` / `api_key_env` are unset), prefers that provider; otherwise picks the first configured credential in order `openrouter -> dashscope -> doubao -> deepseek -> openai -> gemini -> groq -> siliconflow`; if no ASR API keys are configured (with `asr.api = "auto"`, no explicit ASR hints/model, `force_on_single_hop = false`, no ChatGPT OAuth lock or other explicit Refiner, and local `codex login status` confirmed as a ChatGPT subscription), conservatively falls back to `codex-cli` native audio single-hop.
- **`refiner.provider = "auto"`** (default, billing-safe):
  1. **Explicit config first**: If `refiner.base_url` or `refiner.api_key_env` is explicitly set, explicit configuration still takes precedence over ChatGPT subscription auto-routing.
  2. Otherwise (when `base_url` and `api_key_env` are unset), checks local official ChatGPT OAuth state (`<app_home>/auth/chatgpt.json`, pure offline read; **never** reads `~/.codex/auth.json`). When signed in (`connected`), selects `chatgpt` first (zero subprocesses; Fast mode off by default unless manually enabled via `[refiner] fast = true`).
  3. When ChatGPT OAuth is not set or cleanly logged out (`logged_out`) and `refiner.api == "auto"`, probes local `codex login status` once: if confirmed as a ChatGPT subscription, selects `codex-cli` (`codex app-server`); if `codex` is missing, not logged in, or logged in via an API key, falls through cleanly.
  4. Falls through to configured paid API keys (`openrouter -> deepseek -> dashscope -> gemini -> volcengine -> openai -> groq -> siliconflow`) or cleanly to `"off"`.
  5. **Fail-closed billing protection**: When `base_url` and `api_key_env` are unset, any signed-in, `reauth_required`, missing-scope, bad-permission, or corrupted ChatGPT OAuth state (as well as runtime quota limits) stays locked on `chatgpt` instead of silently switching to a paid API key. Similarly, an unexpected `codex login status` lightweight probe error or timeout stays fail-closed locked on `codex-cli` (never falling back to paid API keys); during actual dictation, `codex-cli` still attempts an independent `codex app-server` handshake (`account/read` / `config/read`, rejecting API-key logins and custom `openai_base_url`) to recover automatically and mark the active pipeline ready, degrading to pasting the raw ASR draft only if that handshake also fails.
  - **Why `agy` is excluded from `auto`**: `agy` stores credentials in the OS native keyring (macOS Keychain / Linux Secret Service / Windows Credential Manager) and also supports pay-as-you-go modes (GCP pay-as-you-go, `useG1Credits`, or `GEMINI_API_KEY`); its login and billing state cannot be reliably verified offline without spawning a resident `agy acp` subprocess, so it is explicit opt-in only via `refiner.provider = "agy"` or `asr.provider = "agy"`.

---

## Sign in with ChatGPT (Official OpenAI OAuth)

ChatGPT subscribers can reuse their ChatGPT subscription quota for Stage 2 text refinement over OpenAI's official public `https://api.openai.com/v1/responses` endpoint (`provider = "chatgpt"`, compatibility alias `codex`; Fast mode off by default, opt-in per turn via `[refiner] fast = true`):

```bash
agent-voice-input auth login [chatgpt|codex] [--profile NAME] [--new-account] [--no-browser] [--port PORT] [--timeout SEC]
agent-voice-input auth status [chatgpt|codex] [--profile NAME] [--json]
agent-voice-input auth logout [chatgpt|codex] [--profile NAME] [--forget-client] [--json]
```

- **Explicit sign-in (isolated from Codex CLI)**: `agent-voice-input` does **not** automatically read `~/.codex/auth.json`. Run `agent-voice-input auth login` once to authorize via standard OAuth 2.0 + PKCE + OIDC. On SSH or headless terminals (`--no-browser`, auto-enabled over SSH), it prints the sign-in URL and accepts a pasted callback URL.
- **Local storage & hot-reload**: Credentials are stored locally with `0600` permissions under `<app_home>/auth/chatgpt.json` (`0700` `<app_home>/auth/`, excluded by default `.gitignore`). A running daemon automatically detects login, logout, and profile switches on its next request or status check—**no restart required**.
- **Rolling refresh & 14-day idle keepalive**: Refresh tokens roll on use (30-day inactivity window); the running daemon also performs an automatic idle keepalive refresh every 14 days (checked every 6 hours while idle) so occasional users stay signed in.
- **Quota & disconnecting**: Subscription sharing usage has an independent quota tracked at [chatgpt.com/settings/usage](https://chatgpt.com/settings/usage), where you can also disconnect authorized apps at any time. Running `agent-voice-input auth logout` clears local tokens immediately before best-effort remote revocation (pass `--forget-client` to also remove the saved dynamic OAuth client registration).
- **`chatgpt` (direct OAuth, recommended) vs. `codex-cli` (zero-extra-login local Codex CLI)**: If you already signed into local `codex` CLI (`>= 0.177.3`) with a ChatGPT subscription, `refiner.provider = "auto"` automatically uses `codex-cli` (`codex app-server`, upstream `[experimental]`, memory-only `ephemeral` threads with zero `~/.codex/sessions` writes, dynamic MCP disabling, and fail-closed tool sentinels; note that optional extra ChatGPT credits on your subscription follow Codex CLI's own billing). Running `agent-voice-input auth login` upgrades seamlessly at runtime to faster, lighter direct official OAuth (`chatgpt`) with no local subprocess—and `auth logout` smoothly falls back to `codex-cli` if Codex CLI is still signed in with ChatGPT.

---

## Common `config.toml` Recipes

Full template: [`config.example.toml`](../config.example.toml)

```toml
# Recipe 1: Fast Stage 1 STT + ChatGPT (Official OpenAI OAuth) or AGY subscription for Stage 2
[asr]
provider = "dashscope"           # Or "openrouter" / "doubao" / "openai" / "deepseek"

[refiner]
provider = "chatgpt"             # Run `agent-voice-input auth login` once (alias: "codex"); or "agy" for Antigravity CLI
```

```toml
# Recipe 2: Single-key two-stage via OpenRouter or DeepSeek (uses built-in defaults)
[asr]
provider = "openrouter"          # microsoft/mai-transcribe-2.5; or "deepseek" (deepseek-asr)

[refiner]
provider = "openrouter"          # google/gemini-3.8-flash; or "deepseek" (deepseek-flash)
```

```toml
# Recipe 3: Single-hop multimodal audio + 50K cached session context (skips Stage 2)
[asr]
provider = "gemini"              # Or "dashscope" + model = "qwen3.8-omni-flash", or "openai" + model = "gpt-audio-1.5" / "gpt-audio-mini"
```

```toml
# Recipe 4: Zero-API-key fast native audio single-hop via local Antigravity CLI (explicit opt-in; agy >= 1.6.7)
# Fast out-of-the-box / fallback setup, but long-form accuracy lags two-stage and pure silence may hallucinate;
# for heavy long-form dictation, pair a dedicated Stage 1 ASR key (Recipe 1) with `[refiner] provider = "agy"`.
[asr]
provider = "agy"                 # Built-in default: "gemini-helium" (effort = "low"); skips Stage 2 automatically
```
