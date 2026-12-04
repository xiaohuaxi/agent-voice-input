[English](https://github.com/xiaohuaxi/agent-voice-input/blob/main/README.md) | **简体中文**

# agent-voice-input

[![PyPI version](https://img.shields.io/pypi/v/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![Python 3.10+](https://img.shields.io/pypi/pyversions/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/) [![CI](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml/badge.svg)](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml) [![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE)

**专为 Coding Agent 打造的会话感知语音输入——听得懂你的仓库、对话与远端 SSH。**  
轻量级本地后台服务（不是输入法），支持 **macOS**、**Windows（WSL 2 / WSL 3）** 与 **Ubuntu 桌面（GNOME & KDE Plasma）**。深度适配 **Codex**、**Antigravity (`agy`)** 与 **Claude Code** 的 CLI 及 **macOS 桌面端只读会话绑定**（Codex 桌面版、Antigravity 桌面版、Claude 桌面版 Code & Cowork；Windows 桌面版为 🧪），同时开箱覆盖桌面 IDE、零安装远端 SSH 与日常应用。

![agent-voice-input 口语精修前后对比](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/hero-zh.png)

- **听懂你的代码库与活跃对话（CLI + macOS 桌面端）**：自动注入 **Codex**、**Antigravity (`agy`)** 与 **Claude Code** 的实时会话历史与仓库上下文，同时覆盖 CLI 终端与 **macOS 桌面端只读会话绑定**（Codex 桌面版、Antigravity 桌面版、Claude 桌面版 Code & Cowork；Windows 桌面版为 🧪），配合新会话冷启动先验与零安装远端 SSH 感知，让文件名、函数名和工程意图准确落字。
- **复用 Codex / Antigravity 本机订阅，免额外精修 API 费**：第 2 阶段 AI 精修可直接复用本机已登录的 **Codex**（`auto` 自动优先）或 **Antigravity (`agy`)**（`refiner.provider = "agy"`）订阅，并内置 **50K 分块稳定前缀缓存**；也可只配 1 把 API Key（如 OpenRouter / OpenAI / DeepSeek / 百炼）同时覆盖语音识别与 AI 精修，配合本地静音裁剪，实际月成本极低。
- **口语碎碎念、中途改口直出清晰指令**：哪怕说话停顿、中途否定重说或中英混杂，也能直接整理成结构清晰的精修文本填回输入框，由你核对后再发送——**永不自动回车**。
- **边想边说，纯标准库 VAD 自动裁静音**：送去语音识别前，内置的纯标准库轻量能量级 VAD 会自动裁掉头尾空白并压缩中间长停顿（`audio.silence_trim = "balanced"`），让你口述中途可以安心停下来思考或查资料，同时降低识别延迟与计费时长（单次最长录音默认 10 分钟，可通过 `audio.max_duration_sec` 调长或设 `0` 不限）。
- **个人与项目热词库持续演进**：在 `personal.txt` 中固定项目专词与空耳/误听别名，还可让 Coding Agent 定期复盘历史记录，持续提炼并维护项目热词，让语音识别与 AI 精修越用越准。
- **零安装远端 SSH，零依赖、零遥测的本地服务**：始终在本地宿主机完成录音与 AI 精修，远端仅需 Python `>= 3.10` 即可穿透 SSH 与 `tmux` 拉取远端 Agent 会话上下文。基于 Python `>= 3.10` 标准库、宿主机 `ffmpeg` 与轻量原生桥接构建，无作者服务器、零遥测，自动落字且不丢原剪贴板内容。

---

## 为什么不止于内置语音，或免费语音输入法 + Agent Skill / Hook？

**各家自带语音**：**Claude Code**、**Codex** 与 **Antigravity** 如今都已内置语音听写或实时语音模式，能满足单工具内的基础口述。但在日常研发里仍有几道结构性门槛：内置听写大多只做逐字识别，难以结合当前仓库与会话上下文把中途改口、口语碎碎念整理成干净指令；各家快捷键、中文与中英混说效果及账号权限各自为政，缺少共享热词表；一旦切到多 Agent、WSL 或远端 SSH，本地麦克风与远端会话的隔离也常卡住流程。

**为什么不用系统/豆包等免费语音输入法 + Agent Skill / Hook 来精修？** 这是最高频的问题，落地时会撞上四道硬约束：

1. **当前 Agent Hook 不支持原地替换用户输入**：Codex、Antigravity 与 Claude Code 目前均不支持在提交 Hook 中原地改写用户消息。绕道 Skill 或 Hook 会在会话历史里留下杂乱的原始误听稿与额外工具调用/补充消息，还可能拖慢普通打字（如回复 `y` 或粘贴报错日志）。
2. **先核对再回车，绝不自动发送**：`agent-voice-input` 把精修文本填回输入框，**永不自动回车**——路径、命令、数字和删改操作都由你确认后再发；Skill / Hook 只能在回车提交之后才介入。
3. **语音识别阶段就需要热词与术语校准**：免费输入法在第一阶段声学识别时并不知道你的个人词表与当前仓库术语，文件名或代码符号一旦在识别阶段塌成错误同音词，事后纯靠文本很难还原；而且 Skill 只活在单一 Agent 里，无法覆盖 IDE、浏览器与远端 SSH 终端。
4. **实际开销极低**：第二阶段 AI 精修可直接复用本机已登录的 **Codex** 或 **Antigravity (`agy`)** 订阅（免额外精修 API 费），第一阶段语音识别经本地 VAD 裁掉静音后，通常只需极低开销。

`agent-voice-input` 站在操作系统输入层，用一套热键、同一份热词库与“本地录音精修 + 跨端上下文感知”打通全部 Agent、SSH 主机、IDE 与日常桌面应用。完整能力矩阵与深度对比见：[为什么需要 `agent-voice-input`？—— 立项初衷与生态对比](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.zh-CN.md)。

---

## 系统与桌面支持

| 系统平台 | 热键与反馈 | 投递与范围 |
| :--- | :--- | :--- |
| ✅ **macOS**<br>*（Apple Silicon / Intel）* | MacBook 默认**右 Command**（`RCommand`），台式 Mac 默认**右 Ctrl**（`RControl`）· Retina 胶囊 HUD | Ghostty 与 `tmux` 零剪贴板直投，其余窗口自动粘贴；支持 CLI Agent 与 **Claude / Antigravity / ChatGPT · Codex** 桌面端 |
| ✅ **Windows**<br>*（通过 WSL 2 / WSL 3）* | Windows 全局**右 Ctrl**（`RControl`）· 原生 HiDPI 胶囊 HUD | 在 WSL 内运行守护进程，即可在 **Windows Terminal 与任意 Windows GUI 应用**全局口述 *（原生 WASAPI 采集）* |
| 🧪 **Ubuntu 桌面**<br>*（22.04 / 24.04 / 26.04 LTS）* | **GNOME** 与 **KDE Plasma 5 / 6**（🧪）*（Wayland & X11）*：零 root 一键注册 **`F9`** / **`Shift+F9`**（`gsettings` / `kglobalaccel` D-Bus）+ **`🔴`** 桌面通知 | `tmux` **`Alt+V`** 在 Wayland 与 X11 下均享精准上下文与定向直投；X11 全局 `F9` 同窗自动粘贴并恢复剪贴板，Wayland 全局 `F9` 走 `wl-copy` |

> **平台边界说明**：**不支持 WSL 1 及不装 WSL 的纯原生 Windows**。**Ubuntu 桌面**（22.04 / 24.04 / 26.04 LTS，含 GNOME 与 KDE Plasma 5 / 6 一键 `hotkey setup`）已在虚拟机与无头 CI 全链路验证（🧪），待更多真实物理桌面实测后点亮 ✅。**macOS** 请务必在本机图形终端运行 `start` *（不可经 SSH 或 `launchd` 启动）*。

---

## 终端与客户端兼容

✅ 真机实测通过 · 🧪 CI 或代码已支持，待更多真机反馈

| 类别 | 终端、客户端与说明 |
| :--- | :--- |
| ✅ **CLI Agents** | **Claude Code**、**Codex CLI**、**Antigravity CLI (`agy`)** —— 实时会话与仓库上下文、新会话冷启动先验、远端 SSH 零安装感知 |
| ✅ **已验终端** | **macOS Ghostty**、**Windows Terminal (WSL 2/3)**、**本地与远端 `tmux`** —— 真机日常主力 *（macOS/Linux 下 Ghostty 与 `tmux` 支持零剪贴板直投）* |
| ✅ **macOS 桌面** | **Claude 桌面版** *（Code & Cowork）*、**Antigravity 桌面版**、**ChatGPT / Codex 桌面版** —— 只读本地会话绑定 *（Windows 桌面版为 🧪）* |
| 🧪 **macOS 终端** | Terminal.app、iTerm2、WezTerm、Kitty、Alacritty、Warp、Hyper、Rio、Tabby —— 内置识别适配（标签页 `tty` 定位与 iTerm2 零弹窗自动化） |
| 🧪 **Linux 终端** | GNOME Terminal、Ptyxis / Console、Konsole、Ghostty、Kitty、Alacritty、WezTerm、Foot、xterm —— Ubuntu 22.04 / 24.04（GNOME & KDE Plasma，Wayland / X11 / `tmux`）无头 CI 全链路验证 |
| 🧪 **Windows / SSH** | WezTerm、Alacritty、Ghostty、Tabby、Hyper、Rio、Warp、Mintty、PuTTY、KiTTY、MobaXterm、Xshell、WindTerm、SecureCRT、Termius、Electerm —— 内置粘贴路由与 SSH 识别 |
| 🧪 **桌面 IDE** | VS Code、Cursor、Windsurf、Zed、JetBrains、Xcode、Sublime Text —— 提取工作区 `git status` 与文件名 *（浏览器、IM、笔记等默认 `general` 模式开箱即用）* |

如果你在表内 🧪 终端或其他 Linux 发行版上实测可用，欢迎[提 Issue 或 PR](https://github.com/xiaohuaxi/agent-voice-input/issues) 告知，确认后我们会及时点亮 ✅。完整矩阵见[使用指南与兼容性矩阵](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md)。

---

## 支持的模型与服务

![agent-voice-input 上下文感知语音输入架构](https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/docs/assets/architecture-zh.png)

| 阶段 | 内置渠道、默认模型与凭据 |
| :--- | :--- |
| **语音识别 (ASR)**<br>*主流推荐* | **`dashscope`**（`qwen3-asr-flash`，150 热词，中文/中英混排首选 · [百炼控制台](https://bailian.console.aliyun.com/)）、**`openrouter`**（`microsoft/mai-transcribe-2`，约 `$0.10/小时` · [API Keys](https://openrouter.ai/keys)）、**`doubao`**（`bigmodel`）、**`openai`**（`gpt-transcribe`）、**`deepseek`**（`deepseek-asr`）—— *任意 1 把对应 API Key（`auto` 自动发现）* |
| **语音识别 (ASR)**<br>*单跳 / 更多* | **`gemini`**（`gemini-3.7-flash`，原生单跳；另支持百炼 `qwen3.8-omni-flash`、OpenAI `gpt-audio-1.5` / `gpt-audio-mini`）、**`groq`**（`whisper-large-v3-turbo` 🧪）、**`siliconflow`**（`FunAudioLLM/SenseVoiceSmall` 🧪）、**`openai-compatible`**（`gpt-4o-mini-transcribe` + `base_url` 🧪）—— *对应 API Key（本机回环免 Key）* |
| **AI 精修 (Refiner)**<br>*本机订阅* | **`codex`**（`gpt-6-luna` —— `auto` 下自动优先复用）· **`agy`**（`gemini-4-hydrogen` —— 显式设 `refiner.provider = "agy"` 开启）—— *复用本机 CLI 订阅登录态，免额外精修 API 费* |
| **AI 精修 (Refiner)**<br>*API 渠道* | **`openrouter`**（`google/gemini-3.8-flash`）、**`openai`**（`gpt-6-luna`）、**`gemini`**（`gemini-3.7-flash`）、**`deepseek`**（`deepseek-flash`）、**`dashscope`**（`qwen3.8-flash`）、**`volcengine`**（`doubao-seed-2-0-mini-260428`）、**`groq`**（`llama-3.3-70b-versatile` 🧪）、**`siliconflow`**（`Qwen/Qwen2.5-7B-Instruct` 🧪）、**`openai-compatible`**（🧪）或 **`off`** —— *对应 API Key（`openrouter` / `openai` / `deepseek` / `dashscope` 可一把 Key 跑通两阶段）* |

- **两阶段（默认）vs 单跳（Single-hop）**：默认采用**两阶段**（一阶段专用语音识别 + 二阶段上下文 AI 精修），也支持**单跳**（单个多模态模型一步从音频加上下文直出精修文本）。单跳目前仅少数多模态模型支持（`gemini-3.7-flash`、百炼 `qwen3.8-omni-flash`、OpenAI `gpt-audio-1.5` / `gpt-audio-mini`），无法混搭专用语音识别与本机订阅或保留一阶段初稿回退，且部分渠道在 `< 50K` 无缓存时重复调用成本偏高，日常中文/技术长口述仍**推荐两阶段**。
- **复用本机订阅免额外精修 API 费**：二阶段 AI 精修在 `auto` 下会自动优先复用本机已登录的 **`codex`** 订阅（默认 `gpt-6-luna`）；**`agy`** 需手动显式开启（`refiner.provider = "agy"`，因工具不主动探测本机是否登录或订阅 AGY），默认使用轻量快速的 **`gemini-4-hydrogen`** 模型。
- 完整 13 渠道对照表、`auto` 选路规则与配置配方见[模型选型与渠道指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.zh-CN.md)。

---

## 快速上手

### 方式 A：发给 Coding Agent 一句话装好配好（推荐）

把下面这段话直接发给 **Claude Code**、**Codex**、**Antigravity (`agy`)** 或 **Cursor**：

```text
请阅读并按这份指南帮我在这台电脑上安装配置 agent-voice-input
（缺 uv 或 ffmpeg 时一并检查指引），配好后带我完成第一次口述测试：
https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md
```

### 方式 B：手动安装

**1. 一键安装** *（经 `uv` 自动隔离安装并处理 Python `>= 3.10` 与 PEP 668；不跑 `sudo`，不改 shell 配置）*：

```bash
(tmp=$(mktemp) && trap 'rm -f "$tmp"' EXIT && \
  curl -fsSL https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.sh \
  -o "$tmp" && sh "$tmp")
```

本机已有 `uv` 可直接运行 `uv tool install --python '>=3.10' agent-voice-input`。缺少 `ffmpeg` 等宿主机工具时，安装脚本会自动检测并打印一行安装命令。

<details>
<summary>宿主机依赖命令与源码克隆零依赖直跑</summary>

- **macOS**：`brew install ffmpeg` 与 `xcode-select --install`
- **Windows（WSL 2 / WSL 3）**：`sudo apt update && sudo apt install -y ffmpeg`
- **Ubuntu（Wayland）**：`sudo apt install -y ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin`
- **Ubuntu（X11）**：`sudo apt install -y ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin`
- **克隆仓库零依赖直跑** *（本机已有 Python `>= 3.10`）*：

```bash
git clone https://github.com/xiaohuaxi/agent-voice-input.git && mkdir -p ~/.local/bin
ln -s "$PWD/agent-voice-input/bin/agent-voice-input" ~/.local/bin/agent-voice-input
```

</details>

<details>
<summary>国内网络安装排错（下载 <code>uv</code> 或 PyPI / Python 较慢时）</summary>

`install.sh` 与 `uv` 默认直连官方源，不会擅自切换第三方镜像。如遇下载超时，可按需二选一：

- **走本机 HTTP 代理**（先导出再执行安装）：

```bash
export HTTPS_PROXY="http://127.0.0.1:<port>"
```

- **或显式指定 `uv` 镜像环境变量**（分别控制 PyPI 索引与独立 Python 下载）：

```bash
UV_DEFAULT_INDEX="https://<your-pypi-mirror>/simple" \
UV_PYTHON_INSTALL_MIRROR="https://<your-python-mirror>" \
uv tool install --upgrade --python '>=3.10' agent-voice-input
```

</details>

**2. 3 步开说** *（编辑 `.env` 时务必去掉行首 `#` 注释符）*：

```bash
# 1) 初始化 ~/.agent-voice-input/（config.toml、.env 与热词表 hotwords/personal.txt）
agent-voice-input init

# 2) 在 ~/.agent-voice-input/.env 取消注释并填入任意 1 把 ASR API Key
#    国内首选：DASHSCOPE_API_KEY（百炼）或 DEEPSEEK_API_KEY
#    海外首选：OPENROUTER_API_KEY、OPENAI_API_KEY 或 GEMINI_API_KEY

# 3) 连通性自检并启动守护进程（macOS / WSL 首次启动会自动编译原生桥接）
agent-voice-input doctor --ping && agent-voice-input start
```

- **macOS**：务必在**本机图形终端**（如 Ghostty、`Terminal.app`）运行 `start`（切勿经 SSH 或 `launchd`），并按提示授予麦克风（及按需的自动化/辅助功能）权限。短按热键 `<= 0.5s` 开/停，长按 `0.8s` 取消。
- **Windows（WSL 2 / WSL 3）**：在本地 WSL 终端标签页运行 `start`，即可在 Windows 全局按**右 Ctrl** 短按开/停、长按 `0.8s` 取消。
- **Ubuntu（GNOME / KDE Plasma）**：运行 `agent-voice-input hotkey setup`（或在 `init` 引导中确认）一键注册 `F9` / `Shift+F9` 与可选 `tmux` `Alt+V`，并在**本机图形桌面终端**运行 `start` / `restart`。

---

## 隐私与安全

- **无作者服务器、零遥测**：语音与上下文仅从本机直连你显式配置的模型渠道，无任何作者中转服务（Apache-2.0 开源）。
- **默认不落盘音频与原文**：运行状态、日志与 `diag.jsonl` 均做凭据脱敏，绝不写口述原文、上下文或热词；仅失败或取消在途任务时以 `0600` 暂存 `failed/`（24h 内最多 10 条）供 `retry`。可选 `[archive]`（`save_transcripts` / `save_audio`，供 Agent 复盘热词使用）默认关闭、`0700`/`0600` 权限且受 `.gitignore` 拦截。
- **最小权限读取**：仅读前台窗口元数据、CLI Agent 明文日志及只读 AGY/Codex/Claude 本地会话索引，绝不读 VS Code/Cursor `state.vscdb` 或浏览器/聊天 DOM；SSH 仅查白名单主机且零远端密钥。

---

## 常用命令

```bash
agent-voice-input init [--asr P] [--refiner P] [--hotkey K]  # 初始化配置目录与热词表
agent-voice-input hotkey setup|status|remove                 # 管理 Linux 桌面系统快捷键
agent-voice-input start | restart | stop                     # 启停或重启后台守护进程
agent-voice-input status [--history N] [--json]              # 查看状态、管线与热词摘要
agent-voice-input doctor [--ping [--no-infer]] [--remote] [--json]  # 检查音频、桥接、凭据与探活
agent-voice-input diagnose [--last N] [--json]               # 延迟 p50、缓存命中与脱敏日志
agent-voice-input retry --list                               # 暂存录音 (retry 1 --dry-run)
agent-voice-input hotwords list|check|add|remove|path        # 管理 personal.txt 热词与别名
agent-voice-input once --duration 4 --dry-run                # 单次录音测试（不粘贴上屏）
agent-voice-input integrate [--status] [--dry-run] [--json]  # 按需配置多窗口 CLI 钩子
agent-voice-input key-test                                   # 测试按键扫描码与修饰键捕获
```

- **个人热词与 AI 复盘**：编辑 `~/.agent-voice-input/hotwords/personal.txt`（或运行 `agent-voice-input hotwords add 词条 --pin --alias ...`）即可即时热加载；定期让 Agent 自动复盘详见[AI 驱动热词增量复盘指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/hotwords-ai-driven-review.md)。
- **升级与卸载**：升级执行 `uv tool upgrade agent-voice-input && agent-voice-input restart`。卸载程序 *（默认保留配置与热词）* 执行 `agent-voice-input stop && uv tool uninstall agent-voice-input` *（可选先跑 `integrate --uninstall`）*；如需彻底清理 `~/.agent-voice-input/`、`~/.cache/agent-voice-input/`、`~/Library/Caches/agent-voice-input/` 与 `%LOCALAPPDATA%\agent-voice-input\cache`，见[使用指南卸载清单](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md#随终端自启升级卸载与文件位置)。

<details>
<summary>可选：随终端自动启动脚本（<code>~/.zshrc</code> 或 <code>~/.bashrc</code>）</summary>

请先手动跑通 `doctor --ping && start`（macOS 切勿使用 `launchd`）。仅在独立主终端自启，自动跳过 SSH、`$TMUX` 与 IDE 内置终端：

```bash
if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && \
   [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
  case "${TERM_PROGRAM:-}" in
    vscode|cursor|Cursor|windsurf|Windsurf) ;;
    zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;;
    *) command -v agent-voice-input >/dev/null 2>&1 && \
         (agent-voice-input start >/dev/null 2>&1 &) ;;
  esac
fi
```

</details>

---

## 文档导航与许可

- **使用指南**：[为什么需要它（生态对比）](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/why-agent-voice-input.zh-CN.md) · [AI Agent 安装契约（英文）](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md) · [模型选型与渠道指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.zh-CN.md) · [使用指南、兼容性矩阵与 FAQ](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md) · [多窗口钩子](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.zh-CN.md) · [SSH 远端接入](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.zh-CN.md#5-ssh-远端-linux-主机零安装直连--可选单文件标题钩子)
- **架构专题**：[会话路由与防串台](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/context-routing.md) · [精修上下文与前缀缓存](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/refiner-context-and-caching.md) · [AI 驱动热词复盘](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/hotwords-ai-driven-review.md)
- **模板与脚本**：[`config.example.toml`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.toml) · [`config.example.env`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.env) · [`install.sh`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/install.sh)
- **安全策略**：[SECURITY.md](https://github.com/xiaohuaxi/agent-voice-input/blob/main/SECURITY.md) · **开源许可**：[Apache-2.0](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE) · **离线单测**：`PYTHONPATH=src python3 -m unittest discover -s tests -v`
- **致谢**：早期探索受 [`Einstellung/voice-asr`](https://github.com/Einstellung/voice-asr) 启发（`Qwen3-ASR` 技术术语上下文、静音门控与响度归一化思路）。
