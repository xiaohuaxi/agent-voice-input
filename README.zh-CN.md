[English](https://github.com/xiaohuaxi/agent-voice-input/blob/main/README.md) | **简体中文**

# agent-voice-input

[![PyPI version](https://img.shields.io/pypi/v/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![Python 3.10+](https://img.shields.io/pypi/pyversions/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![CI](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml/badge.svg)](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml) [![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE)

**专为 Coding Agent 打造的会话感知语音输入——听得懂你的仓库、对话与远端 SSH。**  
轻量级本地后台服务（不是输入法），支持 **macOS**、**Windows（原生 🧪 与 WSL 2）** 与 **Ubuntu 桌面（GNOME & KDE Plasma）**。深度适配 **Codex**、**Antigravity (`agy`)** 与 **Claude Code**（CLI 终端 + macOS / 原生 Windows 🧪 桌面端），同时开箱覆盖桌面 IDE、远端 SSH 与日常应用。

![agent-voice-input 口语精修示例：结合活跃仓库上下文将“把那个奥斯点派里的登录超时……不对，是 refresh token 的过期时间改成七天，顺便补个单测”整理成准确指向 auth.py 与 refresh_token 的书面指令；二阶段精修可复用 ChatGPT（官方 OpenAI OAuth / codex-cli）或 Antigravity (agy) 订阅免额外精修 API 费](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/hero-zh.png)

- **活会话、仓库与零安装 SSH 上下文**：自动注入 **Codex**、**Antigravity (`agy`)**、**Claude Code**、IDE 及远端 SSH（仅需 Python `>= 3.10`）的活跃对话、`git status` 与工作区文件名，代码符号准确落字。
- **识别与精修分离，复用 ChatGPT / AGY 订阅**：一阶段仅需低成本 ASR Key（OpenRouter、百炼、DeepSeek），二阶段复用 **ChatGPT**（官方 OAuth）或 **Antigravity (`agy`)** 订阅免额外精修 API 费，也可单 Key 通跑两阶段。
- **口误改口直出清晰指令，永不自动回车**：支持停顿、中途改口与中英混排，精修后填回输入框由你人工核对再发送。
- **边想边说，内置 VAD 裁静音**：纯标准库 VAD 预裁空白与长停顿，默认最长 10 分钟不断流（可调或不限），兼降延迟与计费时长。
- **项目与个人热词库（支持多语言语音管理与 Agent 维护）**：在 `personal.txt` 中维护专词与误听别名贯通两阶段，或直接通过任意语言语音显式增删词条、误听别名与原位改大小写（`set_case`）——支持纯指令、正文中顺带夹杂指令以及跨轮指代纠错（如“把 KestrelDB 加进热词库”“把词库里的 FooBar 改成全小写”“顺便把卡夫卡识别成 Kafka 记进词库”“刚才那个听错了，不是 X，是 Y，加进词库”，或英文 *“add KestrelDB to hotwords”*）。默认开启（`[hotwords] inline_commands = true`），有效纯指令零误贴并弹双语 Toast 提示（仅二阶段文本 AI 精修生效，默认单跳多模态［非 `codex-cli` 渠道显式设 `refiner.force_on_single_hop = true` 除外］或 `refiner.provider = "off"` 不触发，详见[语音维护词库指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md#语音维护词库内联语音指令)），也可由 Coding Agent 定期复盘迭代。
- **纯本地、无后台上报、零三方依赖**：录音、裁静音与上下文路由均在本机直连自选模型提供商，无作者服务器、免 SSH 麦克风转发，纯 Python 标准库运行。

## 演示

在 **Antigravity (`agy`)** 中的真实终端录屏（23 秒，建议开启声音）：自然口播并中途改口，结合当前会话上下文自动精修为包含 `audio_proc.py`、`keep_before_samples`、`min_pause_samples` 等准确代码标识符的指令。

https://github.com/user-attachments/assets/418410b4-9dca-494e-af5a-5e695e78fe42

## 快速上手

> **同时开着 Claude Desktop `Quick Write`？** Quick Write 默认快捷键为 macOS **右 Command** / Windows **右 Ctrl**，与本工具 MacBook（`RCommand`）及原生 Windows / WSL 2（`RControl`）默认键一致。改掉任意一方快捷键，或在 `~/.agent-voice-input/config.toml`（原生 Windows 配置根目录为 `%LOCALAPPDATA%\agent-voice-input\`）的 `[hotkey]` 下设置 `scope = "coding"`（仅在终端和代码编辑器 / IDE 生效），即可并行分工、零冲突。

### 方式 A：让 Coding Agent 帮你装好配好（推荐）

把下面这段话直接发给 **Antigravity (`agy`)**、**Codex**、**Claude Code** 或 **Cursor**：

```text
请阅读并按 https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md 帮我在这台电脑上安装配置 agent-voice-input（缺 uv 或 ffmpeg 时一并检查指引）。
请分别确认我的一阶段 ASR 渠道与二阶段精修额度来源——主动询问我是否已有 ChatGPT 订阅（`agent-voice-input auth login`）或 Antigravity (agy) 订阅（`--refiner agy`）可复用——配好后带我完成第一次试说，并汇报实际使用的精修渠道以及是否回退到了识别初稿。
```

### 方式 B：手动上手

**1. 一键安装** *（经 `uv` 自动隔离安装，兼容 PEP 668；不跑 `sudo` / 不触发 UAC，不改 shell 配置或系统 PATH）*：

```bash
# macOS / Linux / WSL 2
(tmp=$(mktemp) && trap 'rm -f "$tmp"' EXIT && curl -fsSL https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.sh -o "$tmp" && sh "$tmp")
```

```powershell
# 原生 Windows（PowerShell 5.1+，零 UAC；支持 -Json / -NoService / -SourceDir / -Version）
& { $ErrorActionPreference='Stop'; $f=Join-Path ([IO.Path]::GetTempPath()) ("avi-install-"+[Guid]::NewGuid().ToString("N")+".ps1"); try { irm https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.ps1 -OutFile $f; powershell -NoProfile -ExecutionPolicy Bypass -File $f } finally { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue } }
```

已有 `uv` 可直接运行 `uv tool install --python '>=3.10' agent-voice-input`。缺少 `ffmpeg` 等宿主机工具时会自动检测并打印安装命令。

<details>
<summary>宿主机依赖命令与源码直跑（无第三方 Python 运行时依赖）</summary>

- **macOS**：`brew install ffmpeg` 与 `xcode-select --install`
- **原生 Windows（无需 WSL 2 🧪）**：内置 Windows PowerShell 5.1 + 原生 WASAPI 采集（`ffmpeg` 仅用于可选 MP3 预压缩与归档；零 UAC 开机自启可运行 `agent-voice-input install-service`）
- **Windows（WSL 2）**：`sudo apt update && sudo apt install -y ffmpeg`
- **Ubuntu（Wayland）**：`sudo apt install -y ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin`
- **Ubuntu（X11）**：`sudo apt install -y ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin`
- **源码直跑** *（Python `>= 3.10`）*：`git clone https://github.com/xiaohuaxi/agent-voice-input.git && mkdir -p ~/.local/bin && ln -s "$PWD/agent-voice-input/bin/agent-voice-input" ~/.local/bin/agent-voice-input`

</details>

<details>
<summary>国内网络安装排错（下载 <code>uv</code> 或 PyPI / Python 较慢时）</summary>

`install.sh` 与 `uv` 默认直连官方源，不擅自切镜像。如遇超时可二选一：① 走本机代理 `export HTTPS_PROXY="http://127.0.0.1:<port>"`；② 指定镜像环境变量 `UV_DEFAULT_INDEX="https://<pypi-mirror>/simple" UV_PYTHON_INSTALL_MIRROR="https://<python-mirror>" uv tool install --upgrade --python '>=3.10' agent-voice-input`。

</details>

**2. 初始化、填 1 把 ASR Key 并启动** *（编辑 `.env` 时务必去掉行首 `#`）*：

```bash
# macOS / Linux / WSL 2
# 1) 初始化配置（AGY 订阅用户传 `--refiner agy`）
agent-voice-input init                   # AGY 订阅用户用：agent-voice-input init --refiner agy
# 2) 在 ~/.agent-voice-input/.env 取消注释并填 1 把一阶段 ASR Key
#    国内：DASHSCOPE_API_KEY（百炼）或 DEEPSEEK_API_KEY | 海外：OPENROUTER_API_KEY、OPENAI_API_KEY、GEMINI_API_KEY
# 3) 可选：ChatGPT 订阅用户经官方 OpenAI OAuth 登录（登录后自动优先选用，热生效免重启）
agent-voice-input auth login
# 4) 连通性自检并启动守护进程（macOS / WSL 2 首次启动自动编译原生桥接）
agent-voice-input doctor --ping && agent-voice-input start
```

```powershell
# 原生 Windows（PowerShell 5.1+ 请分行执行并校验 $LASTEXITCODE，勿用无校验的 `;` 或 `&&`）
agent-voice-input init                   # AGY 订阅用户用：agent-voice-input init --refiner agy
# 在 %LOCALAPPDATA%\agent-voice-input\.env 取消注释并填 1 把一阶段 ASR Key
# 可选（ChatGPT 订阅用户）：通过本机浏览器回环回调完成官方 OAuth 登录
agent-voice-input auth login
agent-voice-input doctor --ping
if ($LASTEXITCODE -eq 0) { agent-voice-input start }
```

> 已有 **ChatGPT** 或 **Antigravity (`agy`)** 订阅？macOS / Linux / WSL 2 与原生 Windows 均支持：运行 `agent-voice-input auth login` 经官方 OpenAI OAuth 授权登录（推荐：直连 `https://api.openai.com/v1/responses` 更快更干净，独立存于私有目录 `~/.agent-voice-input/auth/chatgpt.json` 或原生 Windows 下的 `%LOCALAPPDATA%\agent-voice-input\auth\chatgpt.json`，绝不读取 `~/.codex/auth.json`，默认 `auto` 首位优先）。若本机 **Codex CLI** 已用 ChatGPT 订阅登录，默认 `auto` 也会免额外登录自动启用 `codex-cli`（经官方 `codex app-server`，原生 Windows 含原生 `.exe`、npm `cmd-shim` 安全解包，以及 `PATH` 未安装独立 `codex` CLI 时自动回退发现 Microsoft Store 官方 ChatGPT 桌面端 `OpenAI.Codex_2p2nqsd0c76g0` 内置 `codex.exe`，随时运行 `auth login` 即可热切至官方直连）；**Antigravity (`agy`)** 订阅可运行 `init --refiner agy`（或设 `[refiner] provider = "agy"` / 让你的 Coding Agent 帮你切过去），只需负担一阶段 ASR 费用。

- **macOS**：务必在**本机图形终端**（如 Ghostty、`Terminal.app`，切勿经 SSH 或 `launchd`）运行 `start` 并授予麦克风（及按需自动化/辅助功能）权限。短按 `<= 0.5s` 开/停，长按 `0.8s` 取消。
- **Windows（原生 🧪 / WSL 2）**：原生 Windows 直接运行 `start`（或经 `install-service` 注册零 UAC 开机自启）；WSL 2 在本地 WSL 2 终端运行 `start`。均支持 Windows 全局短按**右 Ctrl** 开/停、长按 `0.8s` 取消。
- **Ubuntu（GNOME / KDE Plasma）**：运行 `agent-voice-input hotkey setup`（或 `init --setup-hotkey`）注册 `F9` / `Shift+F9` 与可选 `tmux` `Alt+V`，并在**本机图形桌面终端**运行 `start`。

## 精修成本与支持的模型

**两阶段（默认）vs 单跳**：两阶段用低成本一阶段语音识别搭配二阶段上下文 AI 精修（推荐日常中文与技术口述：可混搭专用 ASR 与 ChatGPT / AGY 订阅、保留一阶段初稿回退，并在长会话中复用稳定上下文）；单跳由单个多模态模型一步从音频加上下文直出精修文本。

![agent-voice-input 架构图：本机完成录音、VAD 裁静音与会话/仓库/SSH 上下文路由，支持两阶段（专用 ASR + ChatGPT/AGY 订阅或 API 精修）与单跳多模态模式](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/architecture-zh.png)

| 阶段 | 内置渠道、默认模型与计费 / 凭据 |
| :--- | :--- |
| **一阶段 · 语音识别**<br>*主流推荐* | **`openrouter`**（`microsoft/mai-transcribe-2.5`，支持 1,000 条 `keyterms`、32 kbps MP3 预压缩与 300s 切分，送识别音频约 `$0.10/小时` · [Keys](https://openrouter.ai/keys)）、**`dashscope`**（`qwen3-asr-flash`，150 热词，国内低延迟中文/中英混排备选 · [百炼控制台](https://bailian.console.aliyun.com/)）、**`doubao`**（`bigmodel`）、**`openai`**（`gpt-transcribe`）、**`deepseek`**（`deepseek-asr`）—— *任意 1 把 ASR Key（`auto` 自动发现）* |
| **一阶段 · 语音识别**<br>*单跳 / 更多* | **`codex-cli`**（`gpt-6.3-astra`，免 API Key 单跳，经本机官方 `codex app-server` 复用 ChatGPT 订阅；仅在未配任何 ASR Key / OAuth / 其他精修渠道时由 `auto` 保守启用——复用缓存估算日均 1 小时约占 ProLite 周额 ~13% / Plus ~60%+，Plus 或重度口述建议改配 OpenRouter `microsoft/mai-transcribe-2.5` 等独立低价 ASR）、**`agy`**（`gemini-helium` 🧪，**显式启用** `init --asr agy` 或 `[asr] provider = "agy"`，需 `agy >= 1.6.7`，零 API Key 极速开箱/保底单跳——长音频单块数秒完成，但长段精度落后两段式且纯静音可能出现幻觉，重度长段口述主力仍推荐两段式）、**`gemini`**（`gemini-3.7-flash`，原生单跳；另支持百炼 `qwen3.8-omni-flash`、OpenAI `gpt-audio-1.5` / `gpt-audio-mini`）、**`groq`**（`whisper-large-v3-turbo` 🧪）、**`siliconflow`**（`FunAudioLLM/SenseVoiceSmall` 🧪）、**`openai-compatible`**（`gpt-4o-mini-transcribe` + `base_url` 🧪）—— *对应 Key（`codex-cli`、`agy` 与本机回环免 Key）* |
| **二阶段 · AI 精修**<br>*ChatGPT 订阅* | **`chatgpt`** *（别名 `codex`）*（`gpt-6.1-terra`，默认 `effort = "low"`）—— *推荐：官方 Sign in with ChatGPT OAuth（`agent-voice-input auth login`）直连 `https://api.openai.com/v1/responses`，`auto` **首位优先***；或 **`codex-cli`**（`gpt-6.1-terra`，默认 `effort = "low"`）—— *免额外登录，经本机官方 `codex app-server` 复用 ChatGPT 订阅，`auto` 次位自动识别；均免额外精修 API 费；可选在 `[refiner]` 手动开启单轮 `fast = true`（默认关闭，绝不改 `~/.codex/config.toml`）* |
| **二阶段 · AI 精修**<br>*AGY 订阅* | **`agy`**（`gemini-4-hydrogen`，亦可选 `gemini-helium`）—— ***需显式启用**（`init --refiner agy` 或 `[refiner] provider = "agy"`，需 `agy >= 1.6.7`，每实例独立隔离存储）；复用本机 Antigravity 订阅，免额外精修 API 费* |
| **二阶段 · AI 精修**<br>*API 渠道* | **`openrouter`**（`google/gemini-3.8-flash`）、**`openai`**（`gpt-6.1-terra`）、**`gemini`**（`gemini-3.7-flash`）、**`deepseek`**（`deepseek-flash`）、**`dashscope`**（`qwen3.8-flash`）、**`volcengine`**（`doubao-seed-2-0-mini-260428`）、**`groq`**（`llama-3.3-70b-versatile` 🧪）、**`siliconflow`**（`Qwen/Qwen2.5-7B-Instruct` 🧪）、**`openai-compatible`**（🧪）或 **`off`** —— *`openrouter` / `openai` / `deepseek` / `dashscope` 一把 Key 通跑两阶段* |

完整 **13 个内置渠道**（另支持 `off`）、`auto` 选路规则、前缀缓存与配置配方见[模型选型与渠道指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.zh-CN.md)。

## 为什么不止于内置语音，或免费输入法 + Agent Hook？

常见编码语音方案的边界对照 *（核验于 2026-12）*：

| 维度 | Claude Quick Write | Claude Code `/voice` | `agent-voice-input` |
| :--- | :--- | :--- | :--- |
| **终端与远端 SSH** | 禁用所有终端；代码编辑器多行文本退化为复制按钮（[Claude Help](https://support.claude.com/en/articles/18981055-use-quick-write-in-claude-desktop)） | 支持本地 Claude Code CLI，不支持 SSH，不覆盖其他终端或 Agent | 覆盖 Ghostty、`tmux`、iTerm2、WSL 2、远端 SSH 与多款 Coding Agent |
| **单次听写时长** | 单次满 2 分钟自动停止 | 单轮口述 | 内置 VAD 静音裁剪，默认最长 10 分钟（可配置或不限） |
| **编码上下文** | 仅应用类型及可选当前窗口 / 选中文本 | 偏直译转写 | 注入活跃会话对话、`git status` 与工作区文件名，自动重写中途改口 |
| **自定义词库** | 手动静态词表，单次请求最多发 30 词 | 无跨工具共享词库 | 动态项目与个人热词表（本地上限 2,000 条；OpenRouter `MAI-Transcribe-2.5` 单次最高 1,000 `keyterms`，百炼 150 词），支持 Agent 协助持续维护 |
| **发送前核对** | 粘贴回输入框等待人工确认 | 填入本地 CLI 输入框待确认 | 跨终端、IDE 与 SSH 统一粘贴回输入框待人工确认，绝不自动按回车 |

**各家内置语音（截至 2026 年底）**：**Codex**、**Antigravity** 与 **Claude Code** 都内置了单工具语音，但听写偏重逐字转写或词级提示，较少结合活跃会话与仓库上下文把中途改口重写成结构化指令；快捷键、中文能力与账号限制各自割裂，且在远端 SSH 或 WSL 2 下仍面临麦克风隔离。

**免费语音输入法 + Agent Skill / Hook** 会遇到三道结构限制：
- **提交前原地改好再审阅，且跨应用统一**：`agent-voice-input` 把精修文本填回输入框、**永不自动回车**，统一覆盖终端、IDE、浏览器与 SSH。提交 Hook 只能在各自 Agent *回车之后*介入（Antigravity 无 `UserPromptSubmit` Hook，Codex 与 Claude Code 也不能原地替换已提交消息）。
- **仓库术语贯通两阶段**：通用输入法不读取活跃仓库符号，也无法跨 Agent 共用误听别名。支持热词的 ASR 在一阶段直接注入项目词（如当前默认 OpenRouter `MAI-Transcribe-2.5` 支持高达 1,000 条 `keyterms`，百炼支持 150 词），DeepSeek 等纯音频 ASR 则在二阶段利用词表与别名纠偏。
- **边际成本极低**：二阶段复用 ChatGPT（官方 OpenAI OAuth）或 Antigravity (`agy`) 订阅，一阶段经本地 VAD 裁掉长停顿后再计费（如 OpenRouter `mai-transcribe-2.5` 送识别音频约 `$0.10/小时`）。

完整对比（含 Whisper / Qwen3-ASR 等本地开源 ASR 与 Typeless / Wispr Flow / Superwhisper 等商业听写软件）：[为什么需要 `agent-voice-input`？](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.zh-CN.md)。

## 平台与终端兼容

✅ 真机实测通过 · 🧪 CI 或代码已支持，待更多真机反馈

| 系统平台 | 热键与反馈 | 已验投递与能力范围 |
| :--- | :--- | :--- |
| ✅ **macOS**<br>*（Apple Silicon / Intel）* | **右 Command**（`RCommand`，MacBook）/ **右 Ctrl**（`RControl`，台式机）· Retina 胶囊 HUD | **Ghostty** 与 **`tmux`** 零剪贴板直投（支持可选 `[delivery].deferred_paste_timeout_sec` 切回自动续贴，同步覆盖单实例且已绑定会话的 **Grok Bot** 的 2.5s 受护剪贴板续贴，不做易漂移的 Electron AX 输入框强校验），其余窗口自动粘贴并尽力恢复原剪贴板；支持 CLI Agent（**Codex CLI**、**`agy`**、**Claude Code**）与 **macOS 桌面端只读本地会话绑定**（**Antigravity 桌面版**、**ChatGPT / Codex 桌面版**、**Claude 桌面版** Code & Cowork、**Grok Bot**） |
| ✅ **Windows**<br>*（WSL 2）* | Windows 全局**右 Ctrl**（`RControl`）· 原生 HiDPI 胶囊 HUD | 在 WSL 2 运行守护进程即可在 **Windows Terminal 与任意 Windows GUI 应用**全局口述 *（原生 WASAPI 采集）*；Windows 桌面版 **Codex / Claude** 提供精修落字与锁窗防串台 *（不支持本地会话绑定；WSL 2 下 Antigravity 仅扫 WSL 目录，🧪）* |
| 🧪 **Windows**<br>*（原生）* | Windows 全局**右 Ctrl**（`RControl`）· 原生 HiDPI 胶囊 HUD · 零 UAC `HKCU\...\Run` 自启 | 无需 WSL 2 直接运行于 Windows 10/11 *（原生 WASAPI 采集、回环反向 TCP 桥接、`%LOCALAPPDATA%\agent-voice-input`）*，支持 Windows Terminal / PowerShell / 桌面 IDE 与 Agent 只读会话路由（终端推荐运行 `agent-voice-input integrate`），并完整支持 API Key、官方 ChatGPT OAuth 及本地 **`codex-cli`** / **`agy`** 订阅精修 *（含原生 `.exe`、npm `cmd-shim` 安全解包、Microsoft Store 官方 ChatGPT 桌面端内置 `codex.exe` 回退发现、防 BatBadBut 注入、Win32 Job Object 进程树清理与内置工具 fail-closed 拦截）* |
| 🧪 **Ubuntu 桌面**<br>*（22.04 / 24.04 CI 验证；26.04 前向兼容）* | **GNOME** & **KDE Plasma 5 / 6** *（Wayland & X11）*：零 root **`F9`** / **`Shift+F9`** + **`🔴`** 桌面通知 | 已绑定 **`tmux`** 窗格（`Alt+V`）在 Wayland 与 X11 下享准确上下文与零剪贴板直投；X11 全局 `F9` 同窗自动粘贴并恢复剪贴板；Wayland 全局 `F9` 走 `wl-copy` 复制待贴 |

> **平台边界**：不支持 **WSL 1**。原生 Windows（完整 M0–M3 能力：全局口述、桌面与终端会话路由，以及 API / 官方 ChatGPT OAuth / 本地 `codex-cli` 与 `agy` 订阅精修）已纳入 `windows-latest` CI 验证，待更多真机反馈。Ubuntu `22.04 / 24.04 LTS` 经无头 CI 全链路验证，`26.04 LTS` 前向兼容（Plasma 6 已做离线单测覆盖）。

<details>
<summary>更多已适配终端、SSH 客户端与桌面 IDE 清单（🧪）</summary>

- **macOS 终端**：`Terminal.app` 与 `iTerm2`（标签页 `tty` 定位与 iTerm2 零弹窗自动化），以及 `WezTerm`、`Kitty`、`Alacritty`、`Warp`、`Hyper`、`Rio`、`Tabby`（进程树/标题路由）
- **Linux 终端**：`GNOME Terminal`、`Ptyxis / Console`、`Konsole`、`Ghostty`、`Kitty`、`Alacritty`、`WezTerm`、`Foot`、`xterm` —— Ubuntu 22.04 / 24.04（GNOME & KDE Plasma）无头 CI 验证 *（零剪贴板直投仅限已绑定 `tmux` pane）*
- **Windows 终端与 SSH 客户端**：`WezTerm`、`Alacritty`、`Ghostty`、`Tabby`、`Hyper`、`Rio`、`Warp`、`Mintty`、`PuTTY`、`KiTTY`、`MobaXterm`、`Xshell`、`WindTerm`、`SecureCRT`、`Termius`、`Electerm`
- **桌面 IDE 与日常应用**：`VS Code`、`Cursor`、`Windsurf`、`Zed`、`JetBrains`、`Xcode`、`Sublime Text` *（提取工作区 `git status` 与文件名；浏览器、IM、笔记默认 `general` 模式开箱即用，默认开启 `[refiner.general_history]` 保留最近 4 万字滚动口述上下文，按 `global` 或 `app` 作用域送往二阶段精修以及 `codex-cli` / `agy` 原生音频单跳的冷启动首轮——Gemini 等其余单跳渠道仍不接收个人历史——默认以 `persist = "always"` 持久化到 `0600` 且受 `.gitignore` 拦截的 `~/.agent-voice-input/general/history.json`，可一行设为 `enabled = false` 关闭或 `persist = "off"` 改为纯内存）*

在真实设备跑通表内 🧪 终端或 Linux 桌面？欢迎[提 Issue 或 PR](https://github.com/xiaohuaxi/agent-voice-input/issues) 点亮 ✅。完整矩阵见[使用指南与兼容性矩阵](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md)。

</details>

## 隐私与安全

- **无作者服务器、无后台上报**：在本机完成录音、静音裁剪与上下文选取，再直连你配置的模型或订阅提供商（Apache-2.0 开源）。
- **默认关闭录音与全量转录归档；通用模式最近 4 万字口述历史默认开启**：日志、`status` 与 `diag.jsonl` 均做凭据脱敏，绝不写口述原文、上下文或热词。`[archive]`（`save_transcripts` / `save_audio` 录音与全量转录归档）仍**默认关闭**；仅进入处理管线后失败或管线内取消的有效录音会以 `0600` 暂存 `failed/`（24h 恢复期内最多 10 条）供 `retry`（录音期间主动取消直接丢弃）；运行中的守护进程另外仅在内存中保留最近 5 条已完成交付的 `copy-last` 环形缓冲（单条上限 `256 KiB`、含密整条拦截、进程退出即清、绝不落盘），用于找回模拟快捷键漏贴或贴出旧剪贴板的文本。在日常非编码应用（`general` 模式）下，`[refiner.general_history]`（最近 4 万字滚动口述历史）**默认开启**且默认持久化（`persist = "always"`），仅存于本机 `0700`/`0600` 的 `~/.agent-voice-input/general/history.json`、受 `.gitignore` 拦截、按接收方指纹隔离，写入前经 `redact_secrets` 整条拦截含密条目，绝不上传至任何作者服务器（仅在 `general` 模式送往你配置的二阶段精修渠道，或在 `codex-cli` / `agy` 原生音频单跳冷启首轮注入、续轮复用线程缓存、含密输出立即弃置并关闭/退订 `:audio` 线程；Gemini 等其余单跳渠道仍完全不接收个人历史）；可随时在配置中一行设为 `enabled = false` 彻底关闭，或设 `persist = "off"` 改为纯内存模式。
- **最小权限上下文读取**：在受支持的编码窗口读取前台窗口元数据、相关对话片段、只读 `git status` 与工作区文件名，绝不读 VS Code/Cursor `state.vscdb` 或浏览器/聊天正文 DOM（Claude 桌面版仅读顶层路由 URL 与窗口标题）。远端 SSH 上下文**仅对白名单主机启用**，复用本机既有 SSH 认证且不存远端凭据。
- **`agy` 每实例独立临时存储**：显式启用 `[refiner] provider = "agy"` 或 `[asr] provider = "agy"`（需 `agy >= 1.6.7`）时，每个实例在受同级 `<id>.lock` 实例锁保护的私有临时 `<id>` 目录（`0700` / 受保护 Windows NTFS DACL）中隔离运行（不继承全局 `~/.gemini/config/{settings,hooks,mcp_config}.json`）。运行期对淘汰会话做热清理；音频单跳每轮结束后会立即无跟随删除 `agy` 暂存于 `brain/<sid>/.user_uploaded/` 的临时音频文件（与 `[archive]` 归档完全独立；任一清理异常或遇软链即刻退役 worker 并触发冷清理）。worker 退出时冷清理清空 `<iso_app>` 内的会话与缓存并保留目录供后续复用；仅在实例关闭且确认 worker 退出后才整目录移除 `<id>` 及同级 `<id>.lock`（若未能确认退出，则解绑锁并保留目录待后续孤儿回收）。绝不自动删改原 `~/.gemini/antigravity-cli/` 历史数据（从旧版升级如需清理历史 `avi-refiner` 会话，可先运行 `agy conversations clean --agent avi-refiner --dry-run` 预览，确认后再去掉 `--dry-run` 手动清理）。

## 常用命令与文档索引

> **没贴上，或贴出了旧剪贴板内容？** 立即运行 `agent-voice-input copy-last` 把刚完成的口述重新写入剪贴板（运行 `copy-last --list` 查看内存里最近 5 条元数据，用 `copy-last 2` 取回前一条，或用 `copy-last --print` 输出到终端；守护进程重启即清，如需永久留档请在 `config.toml` 开启 `[archive]`）。若是识别/投递失败或管线内取消，请运行 `agent-voice-input retry --list`。

```bash
agent-voice-input init [--asr P] [--refiner P] [--hotkey K]          # 初始化配置目录与热词表
agent-voice-input auth login|status|logout [--profile P]             # 官方 Sign in with ChatGPT 登录
agent-voice-input hotkey setup|status|remove                         # 管理 Linux GNOME/KDE 快捷键
agent-voice-input start | restart [--force] | stop                   # 启停或重启后台守护进程
agent-voice-input status [--history N] [--json]                      # 查看状态、管线与热词摘要
agent-voice-input doctor [--ping [--no-infer]] [--remote] [--json]   # 检查音频、桥接、凭据与探活
agent-voice-input diagnose [--last N] [--hours H] [--json]           # 延迟 p50、缓存命中与脱敏日志
agent-voice-input copy-last [N] [--list | --print]                   # 从守护进程内存找回最近 5 条已交付文本（不落盘）
agent-voice-input retry --list                                       # 暂存录音（默认写剪贴板；--paste / retry 1 --dry-run）
agent-voice-input hotwords list|check|add|remove|path                # 管理 personal.txt 热词与别名
agent-voice-input once --duration 4 --dry-run                        # 单次录音测试（不粘贴上屏）
agent-voice-input transcribe --json                                  # 无桌面状态的程序化 stdin JSON 语音转写
agent-voice-input integrate [--status] [--dry-run] [--json]          # 按需配置多窗口 CLI 钩子
agent-voice-input install-service|uninstall-service|service-status   # 原生 Windows 零 UAC 开机自启
agent-voice-input key-test                                           # 测试按键扫描码与修饰键捕获
```

<details>
<summary>程序化语音转写接口说明（<code>transcribe --json</code> 与 Python API）</summary>

- **CLI 参数边界**：仅接受 `--config` 与 `--json`，显式拒绝其余顶层覆盖参数（如 `--asr`、`--refiner`、`--hotkey` 等）；冲突时在读取 stdin、解码或发起任何网络调用前直接返回 `error_code="invalid_request"` 与退出码 `2`。
- **最小 stdin 请求与 stdout 单行 JSON 响应**：
  ```json
  {"schema_version":1,"request_id":"req-1","audio_format":"webm_opus","audio_base64":"<raw-base64>","refine":false,"hotwords":["Kubernetes"],"context":"可选二阶段场景参考","timeout_ms":15000}
  ```
  ```json
  {"schema_version":1,"request_id":"req-1","ok":true,"text":"...","raw_text":"...","refined":false,"provider":"dashscope","model":"qwen3-asr-flash","refiner_provider":"","refiner_model":"","refine_fallback":false,"refine_error":null,"skipped_reason":null,"audio_duration_ms":1200,"latency_ms":420,"timings_ms":{"decode":8,"gate":2,"asr":410,"refine":0},"error_code":null,"error_message":""}
  ```
- **可选 `asr` 覆盖、格式与上限**：可选 `"asr":{"provider":"<渠道>","model":"<模型>"}`（两字段均须为非空字符串；不支持单跳多模态 ASR，返回 `unsupported_asr_mode`）。支持 `wav`、`webm_opus`、`mp4_aac`、`ogg_opus`、`mp3` 5 种格式（`mp4_aac` 在管道解码失败或返回空 PCM 时回退至私有可寻址临时文件重解码）；上限 `6 MiB` stdin JSON、`4 MiB` 解码前音频、`60 s` 音频时长、`500` 字 `context`、`1000` 条 `hotwords`、`64` 字 `request_id`、`1000..60000 ms` `timeout_ms`。
- **Python API**：
  ```python
  from agent_voice_input.transcribe import transcribe_audio
  res = transcribe_audio(audio_bytes, "webm_opus", refine=False, hotwords=["Kubernetes"])
  ```
- **4 档退出码**：`0`（`ok=true` 成功）、`1`（运行期错误、超时或取消）、`2`（请求非法 / 格式不支持 / 解码失败 / 超时长）、`3`（静音/过短/稳态噪声门控跳过，`skipped_reason` 非空）。
- **精修降级与 `context` 作用域**：`refine=true` 时二阶段失败或超时会返回 `ok=true`、`refine_fallback=true` 与 `refine_error` 并保留一阶段 `raw_text`（外部取消始终优先，返回 `ok=false`、`error_code="cancelled"` 与退出码 `1`）；`context` 仅作为只读拼写参考送往二阶段精修，绝不进入一阶段 ASR（`refine=false` 时直接丢弃）。

</details>

- **热词与升级/卸载**：编辑 `~/.agent-voice-input/hotwords/personal.txt`（原生 Windows 位于 `%LOCALAPPDATA%\agent-voice-input\hotwords\personal.txt`，或运行 `hotwords add 词条 --pin --alias ...`，也可在开启 `[hotwords] inline_commands = true` 时直接语音增删词条、误听别名或原位改大小写——仅二阶段文本 AI 精修生效，默认单跳多模态（非 `codex-cli` 渠道显式设 `refiner.force_on_single_hop = true` 除外）或 `refiner.provider = "off"` 不触发，详见[语音维护词库](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md#语音维护词库内联语音指令)；置顶 `!` 与 `# keep` 词条受保护防整词误删（仍可单删误听别名与改大小写）、`suppress.txt` 拦截已拒收词条）即时热加载。升级：`uv tool upgrade agent-voice-input && agent-voice-input restart`（PowerShell 5.1 请先运行 `uv tool upgrade agent-voice-input`，再执行 `if ($LASTEXITCODE -eq 0) { agent-voice-input restart }`）。卸载 *（保留配置与热词）*：macOS/Linux/WSL 2 运行 `agent-voice-input stop && uv tool uninstall agent-voice-input`；原生 Windows 运行 `uninstall.ps1`（依次停服、清理 `HKCU\...\Run` 自启项并卸载包；传 `-Purge` 仅清理默认 AVI 数据目录，自定义 `AGENT_VOICE_INPUT_HOME` 路径需手工删除）—— 彻底清理清单见[使用指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md#随终端自启升级卸载与文件位置)。

<details>
<summary>可选：随终端自动启动脚本（<code>~/.zshrc</code> 或 <code>~/.bashrc</code>）</summary>

请先手动跑通 `doctor --ping && start`（macOS 切勿使用 `launchd`）；自动跳过 SSH、`$TMUX` 与 IDE 内置终端：

```bash
if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
  case "${TERM_PROGRAM:-}" in vscode|cursor|Cursor|windsurf|Windsurf|zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;; *) command -v agent-voice-input >/dev/null 2>&1 && (agent-voice-input start >/dev/null 2>&1 &) ;; esac
fi
```

</details>

- **使用指南**：[为什么需要它](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.zh-CN.md) · [AI Agent 安装契约（英文）](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md) · [模型选型与渠道指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.zh-CN.md) · [使用指南与 FAQ](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md) · [多窗口钩子](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.zh-CN.md) · [SSH 远端接入](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.zh-CN.md#6-ssh-远端-linux-主机零安装直连--可选单文件标题钩子)
- **架构文档**：[架构总览](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture.md) · [守护进程与管线](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/daemon-and-pipeline.md) · [平台桥接](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/platform-bridges.md) · [会话路由与防串台](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/context-routing.md) · [精修上下文与前缀缓存](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/refiner-and-caching.md) · [热词与 AI 复盘](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/architecture/hotwords.md)
- **模板与信息**：[`config.example.toml`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.toml) · [`config.example.env`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.env) · [`install.sh`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/install.sh) · [`install.ps1`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/install.ps1) · [`uninstall.ps1`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/uninstall.ps1) · [SECURITY.md](https://github.com/xiaohuaxi/agent-voice-input/blob/main/SECURITY.md) · [Apache-2.0](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE) · 离线单测：`PYTHONPATH=src python3 -m unittest discover -s tests -v`
- **致谢**：早期探索受 [`Einstellung/voice-asr`](https://github.com/Einstellung/voice-asr) 启发（`Qwen3-ASR` 技术术语上下文、静音门控与响度归一化思路）。
