[English](why-agent-voice-input.md) | **简体中文** · [← 返回首页 README](../README.zh-CN.md)

# 为什么需要 `agent-voice-input`？—— 立项初衷与生态对比

> **能力快照**：截至 2026 年 12 月 —— 依据公开官方文档、公开更新说明与实际 CLI / 桌面客户端使用体验整理。

**Codex**、**Google Antigravity** 与 **Claude Code** 如今都已陆续内置流式语音听写或双向实时语音对话，而 `agent-voice-input` 站在更底层的**操作系统输入层**——专注于结合真实代码库与活跃会话上下文，把夹杂停顿、中英混说与中途改口的日常口语整理成可直接发送的书面工程指令，并用一套热键打通所有 Agent、远端 SSH 开发机与桌面应用。

---

## 三大生态与本项目横向对比（截至 2026 年 12 月）

三大生态各自的内置语音在单工具基础场景下已有明确价值——尤其是 **Antigravity**，目前已同时覆盖 CLI 与桌面端听写、Gemini Live 实时语音、近期对话识别辅助以及官方 SSH 麦克风转发。即便如此，各家内置语音与操作系统级的上下文语音精修管线解决的仍是不同层级的问题：

| 对比维度 | [Codex](https://developers.openai.com/codex)<br>*（CLI & 桌面端）* | [Antigravity](https://antigravity.google/docs)<br>*（CLI & 桌面端）* | [Claude Code](https://code.claude.com/docs/en/voice-dictation)<br>*（CLI & 桌面端）* | `agent-voice-input` |
| :--- | :--- | :--- | :--- | :--- |
| **内置文本听写（可编辑落框）** | 桌面端输入框麦克风；**CLI 无文本听写** *（早期实验功能已移除）* | CLI `F5` / `/voice dictate`；桌面端 `Ctrl+M` *（含行内批注）* | CLI `/voice` *（长按/点按）*；桌面端仅 macOS 14+ 提供 Quick Entry *（Windows 无）* | 全局热键录音 → 上下文精修 → 自动粘贴或留存剪贴板 *（永不自动回车）* |
| **双向实时语音通话** | CLI `/voice` 与桌面端实时语音 | CLI `F6` / `/voice live` 与桌面端 Voice mode *（Gemini Live）* | 仅桌面端 Voice Mode *（CLI 无）* | 刻意不做 *（专注安静、可复核的精确书面指令输入）* |
| **结合会话上下文做 LLM 改口重写与精修** | **CLI 无**；桌面端公开定位为语音转可编辑文字 *（后端细节未公开）* | **无** *（桌面端将近期对话与光标附近文本用于提升词准，非口语重写）* | **无** *（仅将项目名与分支名作为 ASR 识别提示）* | **核心能力** —— 读取活跃对话片段、`git status` 与工作区文件名，去口癖、合并中途改口、校准标识符 |
| **中文及中英混说** | 桌面端听写与实时语音支持；CLI 无文本听写 | CLI 与桌面端均支持 *（已专项优化中日文草稿空格）* | **CLI `/voice` 不支持中文** *（官方 20 语种不含 `zh`，会回退英语）*；桌面端非英语实时语音标 Beta | **原生主力场景** —— 可搭配擅长中英混说的专用 ASR（如 `qwen3-asr-flash`）与精修模型 |
| **自定义与可演进热词表** | 无 | 无 | 无 | **核心能力** —— `personal.txt` 个人/项目热词、误听别名与 Agent 自动复盘沉淀 |
| **SSH 远端开发机支持** | **不支持** *（依赖运行端本机音频环境）* | **需手动搭桥** *（两端装 `agy` + 本地 `mic-serve` + `ssh -R` 传约 32 kB/s 原始音频）* | **不支持** *（官方文档明确不支持 SSH、Dev Containers 与 Codespaces）* | **远端零安装透明感知** —— 本机采集与选取上下文，对白名单主机只读探查会话 *（远端仅需 Python `>= 3.10`）* |
| **平台与 WSL 2 / Linux 兼容** | 桌面端仅 macOS / Windows；CLI 依赖本地音频栈 *（WSL 依赖 WSLg）* | CLI 与桌面端均覆盖 macOS / Windows / Linux / WSL | 支持 macOS / Win / Linux *（优先原生采集，不可用时回退 `arecord`/`rec`；WSL 需 WSLg）* | 原生支持 **macOS**、**Windows（原生 🧪 与 WSL 2 宿主 WASAPI 直采）** 与 **Ubuntu 桌面（GNOME & KDE Plasma，Wayland & X11）** |
| **账号与 API Key 自由度** | 绑定受支持的 ChatGPT / OpenAI 账号与渠道策略 | 仅限个人 Google 账号；**不支持 Business / Enterprise 账号与 API Key** | 强绑定 `claude.ai` 登录；**不支持 API Key、Bedrock、Vertex 与 Foundry** | **BYOK + 订阅解耦复用** —— 13 个内置渠道（另支持 `off`）自由组合，亦可零额外精修 API 费复用 `chatgpt`（官方 OpenAI OAuth）/ `codex-cli` / `agy` 订阅 |
| **跨工具全桌面通用性** | 仅限 Codex / ChatGPT 界面内 | 仅限 Antigravity 生态内 | 仅限 Claude 界面内 | **全桌面通用** —— 一套热键与热词通吃全部 CLI/桌面 Agent、IDE、浏览器与日常应用 |

*关于闭源桌面客户端的说明：对于公开文档未披露的内部实现细节——例如 Claude Desktop 的 Code 标签页是否复用与 CLI 完全相同的流式听写后端、ChatGPT / Codex 桌面端听写是否在后端做隐式轻度标点处理——上表仅陈述官方公开说明的产品行为，不作臆测。*

---

## 日常研发工作流中的 4 个结构性痛点

### 1. 逐字转写 / 语音通话 vs. 上下文驱动的指令精修与改口重写

各家自带语音主要走两条路线：**流式语音听写**（Dictation）负责“说什么转什么”，**双向实时语音通话**（Voice Mode / Live）负责口头来回对话。但在下达真实研发指令时，人对着麦克风思考天然会停顿、带口头禅、中英夹杂，甚至说到一半推翻重来（例如“把超时从五秒改成十秒——呃不对，改成十五秒”）。

即便部分客户端会把附近文本提供给识别器来提高术语拼写准确率，逐字转写依然会把所有犹豫和作废的前半句原样塞进输入框，留给你二次手动删改；而双向实时语音在安静的办公区，或需要提前核对精确路径与多条约束条件时又往往不够趁手。`agent-voice-input` 通过“一阶段专用 ASR + 二阶段结合**活跃对话片段、只读 `git status` 与工作区文件名**的 LLM 精修”（含仓库冷启动与长会话稳定上下文复用），直接把松散的口语思考重写为逻辑清晰、便于核对后回车的书面指令。

### 2. 多 Agent 与全桌面体验割裂

不少开发者会在同一台电脑上交替使用 **Codex**、**Antigravity (`agy`)** 与 **Claude Code**，同时高频切到 IDE、浏览器 PR 评审、文档和即时通讯软件。如果只靠各家内置语音，就不得不面对完全割裂的交互与能力边界：快捷键各不相同（按住 `Space`、`F5`/`F6` 或 macOS 专属 `Caps Lock`）、语言支持参差不齐（如 Claude Code CLI 尚不支持中文普通话）、有的只有桌面端听写没有 CLI 听写；一旦焦点切到浏览器或聊天窗口，熟悉的语音输入体验便立刻中断。

`agent-voice-input` 工作在操作系统输入层，让你在整台机器上只用记**一套快捷键、维护同一份热词表、保持同一种精修风格**。焦点在受支持的 CLI 或 macOS 桌面 Coding Agent 时自动挂载对应会话上下文；切到任何普通桌面应用时则无缝退回通用安全精修。

### 3. SSH / WSL 2 / 无头环境的音频隔离瓶颈

只要麦克风采集耦合在远端或子系统内的 CLI 进程里，一旦算力离开本地图形桌面就会撞上音频隔离墙：
- **远端 SSH 与容器开发**：Claude Code 官方明确不支持 SSH、Dev Containers 与 Codespaces 下的语音听写；Codex CLI 同样缺少远端音频转发。Antigravity 提供了 `agy mic-serve`，但仍需本地与远端同时安装 `agy`、本地常驻音频服务、为每台机器维护 `ssh -R` 反向隧道，并跨网实时传输约 32 kB/s 的未压缩原始音频。
- **Windows WSL 2**：在 WSL 内直接跑 Linux CLI 录音通常依赖 WSLg 音频路由并手动补装音频库，且无法反过来在原生 Windows GUI 窗口里全局口述。

`agent-voice-input` 从架构上绕开了音频跨网与跨子系统转发：**在真正接有麦克风的本机完成录音、VAD 静音裁剪与上下文选取**（macOS 原生桥接、WSL 2 调用 Windows 原生 WASAPI 桥接、Ubuntu GNOME & KDE Plasma 原生音频管线），再直连你自选的模型或订阅提供商——无作者服务器、无后台上报。面对白名单内的远端 SSH 开发机，它只通过 SSH 做极轻量的只读会话上下文拉取（远端零安装，仅需 Python `>= 3.10`），最后把整理好的纯文本直接投递到当前终端或 `tmux` 窗格，无需转发麦克风或搭建音频隧道。

### 4. 可演进的个人/项目热词体系与账号/渠道自由

项目内部代号、模块缩写、专有名词以及固定模式的同音误听，一直是通用语音识别的顽疾；但目前三家内置语音均未开放用户可编辑的项目热词表或空耳别名纠偏机制。与此同时，各家内置语音大多与特定消费端登录态绑定——使用直连 API Key、云厂商企业端点（Bedrock、Vertex、Foundry）或 Google Workspace Business/Enterprise 账号时往往直接受限。

`agent-voice-input` 把个人与项目词库沉淀为独立可控的本地资产（`~/.agent-voice-input/hotwords/personal.txt`），支持置顶核心术语、配置误听别名映射，并可交由 Coding Agent 定期复盘历史转录自动提炼新热词。同时，一阶段 ASR 与二阶段精修在 **13 个内置渠道**（另支持 `off`）间完全解耦：一阶段只需配置低成本 ASR Key，二阶段既可自由搭配主流 API Key，也可通过官方 OpenAI OAuth（`agent-voice-input auth login`，登录后 `auto` 首位优先）复用 `chatgpt` 订阅、免额外登录自动复用本地 `codex-cli`（`codex app-server`），或显式复用 `agy`（`--refiner agy`）订阅零额外精修 API 费完成精修。

---

## 与本地开源 ASR、商业听写软件的定位差异

- **本地开源 ASR（`whisper.cpp`、Faster-Whisper、Qwen3-ASR、SenseVoice）**：如果你把 100% 纯离线处理放在首位，本地部署开源 ASR 是最直接的方案。但在实际研发口述里，轻量端侧模型面对中英代码混说、长停顿改口重写与长会话上下文时表现往往偏弱，而大模型本地常驻又会占用可观的内存/显存与续航；`agent-voice-input` 优先聚焦“云端高精 ASR + 上下文 LLM 精修”，同时也提供实验性的 `openai-compatible` 本机回环接口（`🧪`）兼容自托管端点。
- **商业 AI 听写软件（Typeless、Wispr Flow、Superwhisper）**：如果你希望买一款开箱即用的商业订阅工具来做全桌面听写、个人词典和通用顺句，这类产品体验成熟。与按月收费（通常 $8–$15+/月）、闭源托管在厂商服务端且多限于 macOS/Windows 的商业工具不同，`agent-voice-input` 采用 Apache-2.0 开源、无后台上报且无作者服务器（直连自选模型提供商），支持 BYOK 或复用已有 ChatGPT/AGY 订阅、原生覆盖 Ubuntu 桌面与 WSL 2，并深度绑定活跃 CLI/桌面 Coding Agent 会话、仓库 `git status`/文件名及零安装远端 SSH 目标。

---

## 什么时候直接用自带语音就够了？

如果你日常只固定使用单一生态客户端、偏爱免提的双向实时语音交谈，或者只是在本机窗口里口述简短直白的英文句子，Codex、Antigravity 或 Claude 的内置语音往往已经开箱够用，无需额外安装工具。而当你希望**在安静环境下把中英混杂、中途改口的长段口语直接变成干净准确的书面提示词，或是需要跨多个 Agent 与日常应用统一快捷键、持续沉淀项目专属热词、自由搭配 API 与订阅渠道，以及无痛打通 WSL 2、Ubuntu 桌面与远端 SSH 开发机**时，`agent-voice-input` 才能真正替你省下每天反复修字与折腾环境的时间。
