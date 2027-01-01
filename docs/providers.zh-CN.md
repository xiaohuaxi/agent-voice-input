[English](providers.md) | **简体中文**

# 模型选型、渠道矩阵与配置配方

> **状态图例**：`✅` 真机端到端实测通过 · `🧪` 已适配并覆盖单测/CI，待真机反馈。

## 主流一阶段语音识别（ASR）渠道对比

| 渠道 | 默认模型 | 热词 / 上下文能力 | 核心特点与适用场景 |
| :--- | :--- | :--- | :--- |
| **阿里百炼 (`dashscope`)** `✅` | `qwen3-asr-flash` | **150 词 / 1,800 字**热词 + 近期对话 | 中文与中英混排主力；`>= 3s` 启用 32 kbps MP3 预压缩（无 `ffmpeg` 自动回退 WAV），热词容量宽裕、延迟稳（[取 Key 控制台](https://bailian.console.aliyun.com/)） |
| **OpenRouter (`openrouter`)** `✅` | `microsoft/mai-transcribe-2.5` | 原生 `keyterms`（`mai-transcribe-2.5` **1,000 词**；其余已验证模型 50 词） | 约 **`$0.10/小时`**；32 kbps MP3 预压缩（无 `ffmpeg` 自动回退 WAV），综合准确率高且原生吃全量热词，`auto` 首位优先（[取 Key 控制台](https://openrouter.ai/keys)） |
| **豆包语音 (`doubao`)** `✅` | `bigmodel` | **50 词 / 1,000 字**热词 + 对话 | 国内低延迟替代；单头 `DOUBAO_SPEECH_API_KEY` 免填 `APP_ID` |
| **OpenAI (`openai`)** `✅` | `gpt-transcribe` *（亦支持 `gpt-4o-transcribe`）* | 原生 `keywords[]`（`gpt-transcribe` 支持 **50 词**） | 纯英文与多语种主力；官方端点 `>= 15s` 启用 32 kbps MP3 预压缩（无 `ffmpeg` 自动回退 WAV），可同源搭配 `gpt-6.1-terra` 精修 |
| **DeepSeek (`deepseek`)** `✅` | `deepseek-asr` | 不支持热词 *（依赖二阶段精修）* | 官方 `/v1/tools/asr`，21 语言自动识别；极低成本单 Key 两段式 |
| **Google Gemini (`gemini`)** `✅` | `gemini-3.7-flash` | 二阶段同级 **350 条 / 3,000 字** + 50K 上下文 | 原生**单跳**多模态音频 + 上下文精修直出（自动跳过二阶段） |

## 主流二阶段精修（Refiner）模型梯队

- **第一梯队（推荐 · 精修质量首选）**：**`chatgpt`** *（兼容别名 `codex`；经官方 Sign in with ChatGPT OAuth `agent-voice-input auth login` 授权，默认 `gpt-6.1-terra`、`effort = "low"`，默认不发 Fast，仅用户手动配置 `[refiner] fast = true` 时按单轮透传）*、**`codex-cli`** *（默认 `gpt-6.1-terra`、`effort = "low"`；本机官方 Codex CLI 已登录 ChatGPT 订阅时免额外登录开箱即用）*、**`agy`**（显式配置复用本机 AGY CLI `>= 1.6.7`，每实例独立隔离存储，默认 `gemini-4-hydrogen`，亦可选 `gemini-helium`）、**`openrouter`**（默认 `google/gemini-3.8-flash`，默认 `effort = "low"`）、**`openai`**（默认 `gpt-6.1-terra`，默认 `effort = "low"`）与 **`gemini`**（默认 `gemini-3.7-flash`）。这一梯队在口语中途改口消解、中英技术术语还原与长上下文理解上明显强于轻量国产精修模型，追求落字质量时优先选用。
- **第二梯队（经济 / 单 Key 省心备选）**：**`deepseek`**（`deepseek-flash`）、**`dashscope`**（`qwen3.8-flash`）与 **`volcengine`**（`doubao-seed-2-0-mini-260428`）。延迟低、单价极省、国内一把 Key 开箱即用，在复杂口语纠偏与上下文推理上略逊于第一梯队。

## 场景化推荐组合

| 使用场景 | 推荐一阶段（语音识别） | 推荐二阶段（语境精修） | 所需凭据 / 配置 |
| :--- | :--- | :--- | :--- |
| **复用 ChatGPT / AGY 订阅** *（高质量首选）* | `dashscope` `✅`、`openrouter` `✅`、`doubao` `✅`、`openai` `✅` 或 `deepseek` `✅` | `chatgpt` `✅` *（推荐；`auth login` 后 `auto` 首位优先）*、`codex-cli` `✅` *（免额外登录经本机 `codex app-server`；`auto` 次位识别）* 或 `agy` `✅` *（显式配置启用）* | 1 把语音识别 Key + `agent-voice-input auth login`（或本机 ChatGPT 订阅版 `codex` / `agy` 登录态） |
| **国内主力（中文 / 中英混排）** | `dashscope`（阿里百炼 `qwen3-asr-flash` `✅`，150 词 / 1,800 字）或 `doubao`（豆包 `bigmodel` `✅`，50 词 / 1,000 字） | 第一梯队：`chatgpt` `✅` / `agy` `✅` / `openrouter` `✅` *（或第二梯队省心：`deepseek` `✅` / `dashscope` `✅`）* | `DASHSCOPE_API_KEY` 或 `DOUBAO_SPEECH_API_KEY` + ChatGPT OAuth 或所选精修 Key |
| **海外 / 聚合一把 Key（高质量两段式）** | `openrouter`（`microsoft/mai-transcribe-2.5` `✅`，约 `$0.10/小时`）或 `openai`（`gpt-transcribe` `✅`） | `openrouter`（`google/gemini-3.8-flash` `✅`）或 `openai`（`gpt-6.1-terra` `✅`） | 仅需 1 把 Key：`OPENROUTER_API_KEY` 或 `OPENAI_API_KEY` |
| **极简一把 Key（经济两段式 / 原生单跳）** | `deepseek` `✅`（低价两段式）、`dashscope` `✅`（两段式或 `qwen3.8-omni-flash` 单跳）或 `gemini` `✅`（海外原生单跳） | 两段式用同渠道内置默认，或单跳跳过二阶段 | 仅需 1 把 Key：`DEEPSEEK_API_KEY`、`DASHSCOPE_API_KEY` 或 `GEMINI_API_KEY` |

> **OpenRouter 选型**：建议在 OpenRouter 使用**两段式**（`microsoft/mai-transcribe-2.5` + `google/gemini-3.8-flash`）；推荐配方刻意不列 OpenRouter 单跳，以避免 `< 50K` 会话不写显式缓存时单跳音频重复计费偏贵。
>
> **两段式 vs 单跳多模态**：**两段式**组合最灵活（含仅一把 `OPENROUTER_API_KEY` 或 `DEEPSEEK_API_KEY` 的完整两段式）、可复用 ChatGPT（官方 OpenAI OAuth）或 AGY 订阅获取第一梯队精修质量，长句与复杂术语纠偏最稳；**单跳多模态**（原生 `gemini`、百炼 `qwen3.8-omni-flash`、官方 OpenAI `gpt-audio-1.5` / `gpt-audio-mini`，或零 API Key 本机 CLI 单跳 `codex-cli` / 显式启用的 `agy`）只需一次请求并把音频与会话上下文一并直发该多模态渠道。其中显式 `[asr] provider = "agy"`（`🧪`）适合作为零 API Key 极速开箱或保底方案（长音频单块数秒完成、免配外部 ASR Key），但长段精度落后于两段式 ASR+精修且纯静音可能出现幻觉，重度长段口述主力仍推荐两段式。
>
> **本地 / 私有部署模型**：底层已提供通用的 `openai-compatible` 自定义 `base_url` 接口（`🧪`）；经过完整实测的本地/企业私有部署（自部署小型 ASR + 精修）一等公民支持规划在 **`v1.1+`**。

---

## 完整内置渠道矩阵

配置覆盖优先级：`CLI 参数 > ~/.agent-voice-input/config.toml > 内置默认值`（根目录可通过 `AGENT_VOICE_INPUT_HOME` 覆盖）。凭据存放于 `~/.agent-voice-input/.env`（见 [`config.example.env`](../config.example.env)）。

| `provider` | 可用阶段 | 状态 | 内置默认 `asr.model` | 内置默认 `refiner.model` | 凭据来源 / 环境变量 |
| :--- | :--- | :---: | :--- | :--- | :--- |
| **`chatgpt`** *（别名 `codex`）* | `refiner` | `✅` | — | `gpt-6.1-terra` *（默认 `effort = "low"`；锁定官方 `https://api.openai.com/v1/responses`，禁配 `base_url`、`api_key_env` 与 `chat-completions`）* | 官方 Sign in with ChatGPT OAuth（`agent-voice-input auth login`，`0600` 存于 `<app_home>/auth/chatgpt.json`；绝不读取 `~/.codex/auth.json`；默认不发 Fast，仅用户手动配置 `[refiner] fast = true` 时按单轮透传） |
| **`codex-cli`** | `asr`, `refiner` | `✅` | `gpt-6.3-astra` *（经本机 `codex app-server` 原生音频单跳；有 `ffmpeg` 时 `32 kbps` MP3 单片上限 `610s`，无 `ffmpeg` 或 MP3 编码失败回退 WAV 时强制 `180s` 串行切分、全程单路串行、默认 `effort = "low"`；仅在零 ASR Key/OAuth/其他精修渠道时由 `auto` 保守启用；复用缓存估算日均 1 小时约占 ProLite 周额 ~13% / Plus ~60%+）* | `gpt-6.1-terra` *（目录缺失时仅默认回退 `gpt-6-luna`；默认 `effort = "low"`；禁配 `base_url`、`api_key_env` 与非 `"auto"` `api`）* | 本机官方 `codex` CLI（`>= 0.177.3`，经 `codex app-server`，仅限 ChatGPT 订阅；绝不读取 `~/.codex/auth.json`；动态屏蔽 MCP 与工具；默认不发 Fast，仅用户手动配置 `[refiner] fast = true` 时按单轮透传且绝不修改 `~/.codex/config.toml`） |
| **`agy`** | `asr`, `refiner` | `✅`（`refiner`）<br>`🧪`（`asr`） | `gemini-helium` `🧪` *（显式启用的本机 `agy acp >= 1.6.7` 原生音频单跳，不参与 `auto`；默认 `effort = "low"`；有 `ffmpeg` 时 `32 kbps` MP3 上限 `610s`，否则 `180s` 串行 WAV 回退；隐式回退仅限 `gemini-4-hydrogen`，硬拒 Claude/Orchestrator；零 API Key 极速开箱/保底方案，但长段精度落后两段式且纯静音可能出现幻觉）* | `gemini-4-hydrogen` *（亦可选 `gemini-helium`；默认 `effort = "low"`；需显式启用，不参与 `auto`）* | 复用本机已登录的 `agy` CLI（`>= 1.6.7`，每实例独立隔离存储零工具 `agy acp` stdio JSON-RPC，不继承全局 `~/.gemini/config/{settings,hooks,mcp_config}.json`；音频单跳每轮结束后立即无跟随删除隔离目录 `brain/<sid>/.user_uploaded/` 内的临时音频文件；历史残留可手动执行 `agy conversations clean --agent avi-refiner --dry-run` 预览后按需清理） |
| **`deepseek`** | `asr`, `refiner` | `✅` | `deepseek-asr` *（官方 `POST /v1/tools/asr`；仅支持 `asr.api = "auto"`；21 语种自动识别，无热词/语言参数）* | `deepseek-flash` | `DEEPSEEK_API_KEY` *（兼容 `API_KEY_DEEPSEEK`；一把 Key 零配置跑通两段式）* |
| **`dashscope`** | `asr`, `refiner` | `✅` | `qwen3-asr-flash` *（或单跳 `qwen3.8-omni-flash`）* | `qwen3.8-flash` | `DASHSCOPE_API_KEY` *（兼容 `ALI_API_KEY`）* |
| **`doubao`** | `asr` | `✅` | `bigmodel` | — | `DOUBAO_SPEECH_API_KEY` *（单头 `X-Api-Key` 免 `APP_ID`；兼容旧 `DOUBAO_ASR_API_KEY` 或双头 `DOUBAO_ASR_APP_ID` + `DOUBAO_ASR_API_KEY`；`asr.doubao_resource_id = "auto"` 优先同步 `volc.bigasr.auc_turbo`，未开通时自动回退并缓存 `volc.seedasr.auc` / `volc.bigasr.auc`）* |
| **`volcengine`** | `refiner` | `✅` | — | `doubao-seed-2-0-mini-260428` | `ARK_API_KEY` *（兼容 `VOLCENGINE_API_KEY`, `HUOSHAN_API_KEY`）* |
| **`openrouter`** | `asr`, `refiner` | `✅` | `microsoft/mai-transcribe-2.5` *（约 `$0.10/小时`，32 kbps MP3 预压缩，原生 `keyterms` 最高 1,000 词）* | `google/gemini-3.8-flash` *（默认 `effort = "low"`）* | `OPENROUTER_API_KEY` |
| **`gemini`** | `asr`, `refiner` | `✅` | `gemini-3.7-flash` *（单跳）* | `gemini-3.7-flash` | `GEMINI_API_KEY` |
| **`openai`** | `asr`, `refiner` | `✅` | `gpt-transcribe` *（或单跳 `gpt-audio-1.5` / `gpt-audio-mini`）* | `gpt-6.1-terra` *（默认 `effort = "low"`）* | `OPENAI_API_KEY` |
| **`groq`** | `asr`, `refiner` | `🧪` | `whisper-large-v3-turbo` | `llama-3.3-70b-versatile` | `GROQ_API_KEY` |
| **`siliconflow`** | `asr`, `refiner` | `🧪` | `FunAudioLLM/SenseVoiceSmall` | `Qwen/Qwen2.5-7B-Instruct` | `SILICONFLOW_API_KEY` |
| **`openai-compatible`** | `asr`, `refiner` | `🧪` | `gpt-4o-mini-transcribe` *（需配 `base_url`）* | *（需显式配 `base_url` + `model`）* | `api_key_env` 或 `OPENAI_API_KEY` *（本机回环地址免 Key）* |
| **`off`** | `refiner` | `✅` | — | *（关闭二阶段，直出一阶段原文）* | 无需凭据 |

### 内置 `auto` 自动选路顺序

- **`asr.provider = "auto"`**（默认）：当显式 `asr.model` 明确归属某个已配置凭据的渠道（且未显式设置 `base_url` / `api_key_env`）时优先选该渠道，否则按 `openrouter -> dashscope -> doubao -> deepseek -> openai -> gemini -> groq -> siliconflow` 顺序选用首个已配置凭据的渠道；若未配置任何 ASR API Key（且 `asr.api = "auto"`、无显式 ASR 端点/模型、`force_on_single_hop = false`、未被官方 ChatGPT OAuth 锁死或显式指定其他精修渠道，且本机 `codex login status` 确认为 ChatGPT 订阅登录），则保守回落到 `codex-cli` 原生音频单跳。
- **`refiner.provider = "auto"`**（默认，账单安全选路）：
  1. **显式配置优先**：若用户显式设置了 `refiner.base_url` 或 `refiner.api_key_env`，仍遵循既有“显式配置优先”规则推断并选用对应端点/密钥渠道。
  2. 未显式配置 `base_url` / `api_key_env` 时，纯离线检查本机官方 ChatGPT OAuth 状态（`<app_home>/auth/chatgpt.json`，**绝不**读取 `~/.codex/auth.json`）。若处于已登录态（`connected`），零子进程首位优先选用 `chatgpt`（默认不发 Fast，仅用户手动开启 `[refiner] fast = true` 时按单轮透传）。
  3. 当官方 ChatGPT OAuth 未配置或已干净登出（`logged_out`）且 `refiner.api == "auto"` 时，轻量探测一次 `codex login status`：若确认为 ChatGPT 订阅登录，则自动选用 `codex-cli`（经本机官方 `codex app-server`）；若未安装、明确未登录或以 API Key 登录，则顺延下一步。
  4. 顺延选用已配置的付费 API Key 渠道（`openrouter -> deepseek -> dashscope -> gemini -> volcengine -> openai -> groq -> siliconflow`），均无可用凭据时干净降级为 `"off"`。
  5. **fail-closed 账单保护**：未显式配置 `base_url` / `api_key_env` 时，ChatGPT OAuth 任何已登录、待重登（`reauth_required`）、缺少 scope、权限异常或文件损坏态均锁死 `chatgpt`，绝不静默切换去扣付费 API Key。同样地，`codex login status` 轻量探测超时或返回异常输出时也会 fail-closed 锁定 `codex-cli`（绝不回落付费 API）；真实口述时仍会通过独立的 `codex app-server` 握手（`account/read` / `config/read`，同样拒绝 API Key 与自定义 `openai_base_url`）尝试自动恢复并刷新运行态为就绪，仅在独立握手仍失败时才回退粘贴识别原稿。
  - **为什么 `agy` 不参与 `auto`**：`agy` 默认将凭据保存在操作系统原生密钥环（macOS Keychain / Linux Secret Service / Windows Credential Manager），且同时支持订阅、GCP 按量付费、`useG1Credits` 与 `GEMINI_API_KEY`；在不拉起本地常驻 `agy acp` 子进程的前提下无法离线准确确认其是否已登录且不触发额外计费，因此仅通过 `refiner.provider = "agy"` 或 `asr.provider = "agy"` 显式启用。

---

## 官方 Sign in with ChatGPT（OpenAI OAuth）登录与管理

ChatGPT 订阅用户可通过官方 OpenAI OAuth 授权复用订阅额度，直连公开官方端点 `https://api.openai.com/v1/responses` 完成二阶段精修（规范渠道名 `chatgpt`，兼容别名 `codex`；默认 `gpt-6.1-terra`、`effort = "low"`，默认不发 Fast，仅用户手动配置 `[refiner] fast = true` 时按单轮透传）：

```bash
agent-voice-input auth login [chatgpt|codex] [--profile NAME] [--new-account] [--no-browser] [--port PORT] [--timeout SEC]
agent-voice-input auth status [chatgpt|codex] [--profile NAME] [--json]
agent-voice-input auth logout [chatgpt|codex] [--profile NAME] [--forget-client] [--json]
```

- **显式独立授权（不读 Codex CLI 凭据）**：`agent-voice-input` **不会**自动读取 `~/.codex/auth.json`。首次使用运行 `agent-voice-input auth login` 完成标准 OAuth 2.0 + PKCE + OIDC 授权即可；在 SSH 或无桌面环境（`--no-browser`，SSH 会话下自动开启）会打印授权链接并支持直接粘贴回调 URL 完成登录。
- **本机 `0600` 存储与热生效免重启**：凭据独立保存于 `<app_home>/auth/chatgpt.json`（目录 `0700`、文件 `0600`，默认 `.gitignore` 已忽略）。正在运行中的守护进程会在下一次口述或 `status` 检查时轻量热生效登录、登出或 profile 切换，**无需重启守护进程**。
- **30 天滚动刷新与 14 天后台保活**：refresh token 按 30 天活跃窗口滚动续期；常驻守护进程会在空闲时每 6 小时检查一次并自动触发 14 天后台保活刷新，避免低频使用掉登录。
- **独立配额查看与解绑**：订阅共享精修使用独立额度，可在 [chatgpt.com/settings/usage](https://chatgpt.com/settings/usage) 查看配额或随时撤销授权应用。执行 `agent-voice-input auth logout` 会先原子清空本地令牌再尽力调用远端吊销接口（加 `--forget-client` 可一并移除本地动态客户端注册记录）。
- **`chatgpt`（官方 OAuth 直连，推荐）vs `codex-cli`（本机 Codex CLI 免额外登录）**：若本机已安装并以 ChatGPT 订阅登录 `codex` CLI（`>= 0.177.3`），默认 `refiner.provider = "auto"` 会免额外登录自动启用 `codex-cli`（经官方 `codex app-server`，上游当前标注 `[experimental]`，纯内存 `ephemeral` 线程零 `~/.codex/sessions` 污染、动态屏蔽 MCP 并对工具调用实施事件流 fail-closed 拦截；注：若你的订阅账号开启了额外自购 credits，遵循 Codex CLI 自身订阅计费规则）。随时运行 `agent-voice-input auth login` 即可在运行期无缝热切至更轻更快的官方直连 `chatgpt`（零本地子进程）；若后续执行 `auth logout`，在 Codex CLI 仍登录 ChatGPT 订阅时会自动热切回 `codex-cli`。

---

## 常见 `config.toml` 配方

完整配置模板：[`config.example.toml`](../config.example.toml)

```toml
# 配方 1：高速一阶段转写 + 官方 ChatGPT OAuth 或 AGY 订阅精修
[asr]
provider = "dashscope"           # 亦可改为 "openrouter" / "doubao" / "deepseek" / "openai"

[refiner]
provider = "chatgpt"             # 先执行一次 `agent-voice-input auth login`（兼容别名 "codex"）；或显式设为 "agy" 复用 Antigravity CLI
```

```toml
# 配方 2：一把 Key 两段式（OpenRouter 或 DeepSeek，直接使用内置默认模型）
[asr]
provider = "openrouter"          # 默认 microsoft/mai-transcribe-2.5；亦可改为 "deepseek"（deepseek-asr）

[refiner]
provider = "openrouter"          # 默认 google/gemini-3.8-flash；亦可改为 "deepseek"（deepseek-flash）
```

```toml
# 配方 3：多模态单跳音频 + 50K 缓存上下文直出（自动跳过二阶段）
[asr]
provider = "dashscope"           # 亦可设为 "gemini"（免填 model），或 "openai" + model = "gpt-audio-1.5" / "gpt-audio-mini"
model = "qwen3.8-omni-flash"
```

```toml
# 配方 4：零 API Key 极速开箱/保底单跳（显式启用本机 Antigravity CLI，需 agy >= 1.6.7）
# 适合免外部 ASR Key 快速试跑或保底；长段精度落后两段式且纯静音可能出现幻觉，
# 重度长段口述主力仍建议配 1 把专用一阶段 ASR Key（配方 1）搭配 `[refiner] provider = "agy"`。
[asr]
provider = "agy"                 # 内置默认 "gemini-helium"（effort = "low"），自动跳过二阶段
```
