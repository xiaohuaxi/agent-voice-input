[English](https://github.com/xiaohuaxi/agent-voice-input/blob/main/README.md) | **简体中文**

# agent-voice-input

[![PyPI version](https://img.shields.io/pypi/v/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/)
[![Python 3.10+](https://img.shields.io/pypi/pyversions/agent-voice-input.svg)](https://pypi.org/project/agent-voice-input/)
[![CI](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml/badge.svg)](https://github.com/xiaohuaxi/agent-voice-input/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE)

**专为 Coding Agent 打造的会话感知语音输入——听得懂你的仓库、对话与远端 SSH。**  
轻量级本地后台服务（不取代你原有的输入法），覆盖 **macOS**、**Windows（WSL 2 / WSL 3）** 与 **Ubuntu 桌面端**，深度适配 **Claude Code**、**Codex** 与 **Antigravity (`agy`)**，同时开箱支持桌面 IDE 与日常应用。

```text
🎙️ 你对着终端随口说：
   “呃帮我查一下 session router 点派里面 retry timeout 的默认值，
    从五秒改成十秒——呃不对算了改成十五秒，跑一下单测别接管道 head”

❌ 普通语音听写：
   呃帮我查一下 session router 点派里面 retry timeout 的默认值，从5秒改成10秒，呃不对算了改成15秒，跑一下单测别接管道head

✅ agent-voice-input（结合当前仓库与活跃会话精修）：
   帮我查一下 session_router.py 里面 retry_timeout_sec 的默认值，改成 15 秒，跑一下单测，别接管道 head。
```

- **不是输入法，而是轻量本地后台服务**：与你原有的输入法和平共处，纯本地运行、**无后端服务器、零遥测**、**零依赖**（仅需 Python `>= 3.10` 标准库，配合宿主机 `ffmpeg` 与轻量原生桥接，无 Electron）；自动落字且不弄丢原剪贴板内容。
- **结合 Coding Agent 真实上下文精修**：自动读取当前 **Claude Code**、**Codex CLI**、**AGY CLI**（及 macOS 桌面端）的会话历史与项目文件（支持新会话冷启动先验与 50K 分块前缀缓存），把口语废话、中途改口和中英混杂标识符直接整理成精准可发送的提示词。
- **让 Agent 帮你整理热词**：内置个人词库与误听别名纠偏（`personal.txt`），更支持直接让 Coding Agent 自动复盘你的历史转录、提炼并持续维护专有热词与易错词，越用越懂你的项目术语。
- **远端 SSH 会话感知**：在 macOS 或 Windows 终端里 SSH 连到远端 Linux 开发机干活时，只需在本地加一行主机白名单，远端**零安装**（仅需 Python `>= 3.10`）即可自动拉取远端主机上的 Agent 会话上下文参与精修。
- **两阶段 vs 单跳与本机订阅直连**：默认采用**两阶段**（专业 ASR + 上下文 LLM 精修），也支持**单跳（Single-hop）**（单个多模态模型一步从音频加上下文直出精修结果）；单跳目前仅少数多模态模型支持，无法混搭专用 ASR 与本机订阅或保留一阶段原稿回退，且在部分渠道 `< 50K` 无显式缓存时重复调用成本偏高，日常中文/技术长口述仍推荐两阶段。二阶段精修可免额外 API 费复用本机订阅：**Codex** 登录在 `auto` 下自动生效，而 **`agy`** 需手动显式开启（`refiner.provider = "agy"`，因工具不主动探测你是否登录或订阅了 AGY），默认使用轻量快速的 **`gemini-4-hydrogen`** 模型。

---

## 系统与桌面支持

| 平台 | 支持状态 | 触发热键与反馈 | 投递方式与范围 |
| :--- | :---: | :--- | :--- |
| **macOS** *（Apple Silicon / Intel）* | `✅` 完整支持 | MacBook 默认**右 `Command`（`RCommand`）**，台式 Mac 默认**右 `Ctrl`（`RControl`）** · 底部 Retina 悬浮胶囊 HUD | Ghostty 与 `tmux` 零剪贴板直投，其余窗口自动粘贴；支持 CLI Agent 与 macOS **Claude / Antigravity / ChatGPT·Codex 桌面端** |
| **Windows（通过 WSL 2 / WSL 3）** | `✅` 完整支持 | Windows 全局**右 `Ctrl`（`RControl`）** · 原生 HiDPI 悬浮胶囊 HUD | 在 WSL 2 / WSL 3 内启动守护进程即可在**整个 Windows 桌面与终端**全局口述 *（原生 WASAPI 采集麦克风）* |
| **原生 Ubuntu 桌面** *（22.04 / 24.04 LTS 已验证，26.04 LTS 前向兼容）* | GNOME *（Wayland & X11）* | **`F9`** / **`Shift+F9`** 零权限系统快捷键（`gsettings`）+ 系统通知卡片 | `tmux` 内 **`Alt+V`** 在 Wayland 与 X11 下均享精准仓库上下文与定向直投；X11 全局 `F9` 自动粘贴；Wayland 全局 `F9` 走 `wl-copy` 复制 · **KDE Plasma** 推进中 |

> **不支持 / 推进中**：**不支持 WSL 1，也不支持不装 WSL 的纯原生 Windows**。**KDE Plasma** 原生快捷键自动化正在推进中 *（当前可按 `hotkey setup` 输出的系统设置指引 + `tmux` `Alt+V` 使用）*。

---

## 终端与 Agent 客户端验证状态

`✅` 真机实测通过 · `🧪` CI 无头测试或代码已支持，待更多真机反馈

| 类别 | 终端与客户端 | 状态 | 说明 |
| :--- | :--- | :---: | :--- |
| **CLI Coding Agent** | **Claude Code**、**Codex CLI**、**Antigravity CLI (`agy`)** | `✅` | 实时会话与仓库上下文、新会话冷启动先验及远端 SSH 零安装感知 |
| **已实测终端** | **macOS Ghostty**、**Windows Terminal (WSL 2/3)**、**本地 & 远端 `tmux`** | `✅` | 真机主力日常使用 *（macOS/Linux 下 Ghostty 与 `tmux` 支持零剪贴板直投）* |
| **macOS 桌面端** | **Claude 桌面版** *（Code & Cowork）*、**Antigravity 桌面版**、**ChatGPT / Codex 桌面版** | `✅` | macOS 真机实测通过，支持只读本地会话绑定 *（Windows 桌面版为 `🧪`）* |
| **其他 macOS 终端** | `Terminal.app`、`iTerm2`、`WezTerm`、`Kitty`、`Alacritty`、`Warp`、`Hyper`、`Rio`、`Tabby` | `🧪` | 已内置识别与适配（`Terminal.app` 标签 `tty`、`iTerm2` 零弹窗自动化与 PTY 回退） |
| **Linux 桌面终端** | `GNOME Terminal`、`Ptyxis` / `Console`、`Konsole`、`Ghostty`、`Kitty`、`Alacritty`、`WezTerm`、`Foot`、`xterm` | `🧪` | Ubuntu 22.04 / 24.04 无头 CI 全链路验证（`Xvfb` + `openbox` + `xterm`、Weston Wayland、GNOME `gsettings`、`tmux`） |
| **其他 Windows 终端与 SSH 客户端** | `WezTerm`、`Alacritty`、`Ghostty`、`Tabby`、`Hyper`、`Rio`、`Warp`、`Mintty`、`PuTTY`、`KiTTY`、`MobaXterm`、`Xshell`、`WindTerm`、`SecureCRT`、`Termius`、`Electerm` | `🧪` | 已内置粘贴快捷键路由（`Ctrl+Shift+V` / `Shift+Insert`）与远端 SSH 识别 |
| **桌面 IDE** | `VS Code`、`Cursor`、`Windsurf`、`Zed`、`JetBrains`、`Xcode`、`Sublime Text` | `🧪` | 通过标题 / `AXDocument` 获取工作区 `git status` 与文件名 *（浏览器、IM、笔记等日常应用默认 `general` 模式开箱可用）* |

如果你在表内 `🧪` 终端或其他 Linux 发行版上实测可用，欢迎[提 Issue 或 PR](https://github.com/xiaohuaxi/agent-voice-input/issues) 告知，我们确认后会及时打上 `✅`。完整兼容细节见[使用指南与兼容性矩阵](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md)。

---

## 支持的模型与服务

| 阶段 | 分组 | 内置渠道与默认模型 | 凭据 / 登录态 |
| :--- | :--- | :--- | :--- |
| **一阶段：ASR** *（语音识别）* | 主流推荐 | **`dashscope`**（`qwen3-asr-flash`，中文/中英混排首选，150 热词 · [百炼控制台](https://bailian.console.aliyun.com/)）、**`openrouter`**（`microsoft/mai-transcribe-2`，约 `$0.10/小时` · [API Keys](https://openrouter.ai/keys)）、**`doubao`**（`bigmodel`）、**`openai`**（`gpt-transcribe`）、**`deepseek`**（`deepseek-asr`） | 任意 1 把对应厂商 API Key *（`provider = "auto"` 自动发现）* |
| **一阶段：ASR** | 单跳与更多 | **`gemini`**（`gemini-3.7-flash`，原生单跳；另支持百炼 `qwen3.8-omni-flash`、OpenAI `gpt-audio-1.5` / `gpt-audio-mini`）、**`groq`**（`whisper-large-v3-turbo` `🧪`）、**`siliconflow`**（`FunAudioLLM/SenseVoiceSmall` `🧪`）、**`openai-compatible`**（`gpt-4o-mini-transcribe` + `base_url` `🧪`） | 对应 API Key *（本机回环 `openai-compatible` 无需 Key）* |
| **二阶段：Refiner** *（上下文精修）* | 免额外 API 费 *（本机订阅直连）* | **`codex`**（`gpt-6-luna`——本机已有 ChatGPT 订阅登录时 `auto` 自动最先复用）· **`agy`**（`gemini-4-hydrogen`——显式设 `refiner.provider = "agy"` 手动开启） | 复用本机已登录的 `codex` / `agy` CLI |
| **二阶段：Refiner** | API 模型 | **`openrouter`**（`google/gemini-3.8-flash`）、**`openai`**（`gpt-6-luna`）、**`gemini`**（`gemini-3.7-flash`）、**`deepseek`**（`deepseek-flash`）、**`dashscope`**（`qwen3.8-flash`）、**`volcengine`**（`doubao-seed-2-0-mini-260428`）、**`groq`**（`llama-3.3-70b-versatile` `🧪`）、**`siliconflow`**（`Qwen/Qwen2.5-7B-Instruct` `🧪`）、**`openai-compatible`**（`🧪`）或 **`off`** | 对应 API Key *（`openrouter` / `openai` / `deepseek` / `dashscope` 均可一把 Key 跑通两阶段）* |

完整 13 渠道对照表、`auto` 选路优先级与 `config.toml` 配方见[模型选型与渠道指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.zh-CN.md)。

---

## 快速上手

### 方式 A：交给你的 Coding Agent 一键装好配好（推荐）

把下面这一句话直接发给 **Claude Code**、**Codex**、**Antigravity (`agy`)** 或 **Cursor**：

```text
请按 https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md 帮我在这台电脑上安装并配置 agent-voice-input（缺 uv 或 ffmpeg 时一并检查指引），配好后带我完成第一次口述测试。
```

### 方式 B：手动安装

**1. 一行安装** *（经 `uv` 自动隔离安装并处理 Python `>= 3.10` 与 PEP 668；不自动跑 `sudo`，不改 shell 配置）*：

```bash
(tmp=$(mktemp) && trap 'rm -f "$tmp"' EXIT && curl -fsSL https://raw.githubusercontent.com/xiaohuaxi/agent-voice-input/main/install.sh -o "$tmp" && sh "$tmp")
```

*（本机已有 `uv` 可直接运行 `uv tool install --python '>=3.10' agent-voice-input`。宿主机工具：macOS 执行 `brew install ffmpeg` + `xcode-select --install`；Ubuntu Wayland 执行 `sudo apt install -y ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin`，X11 执行 `sudo apt install -y ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin`——`install.sh` 会自动检测缺项并打印一行命令；WSL 2 / WSL 3 执行 `sudo apt update && sudo apt install -y ffmpeg`。）*

<details>
<summary>国内网络安装排错（下载 <code>uv</code> 或 PyPI / Python 较慢时）</summary>

`install.sh` 与 `uv` 默认直连官方源，**不会擅自切换第三方镜像**。如终端下载卡顿或超时，可按需二选一后重试：

- **走本机 HTTP 代理**（先导出再执行安装脚本）：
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

<details>
<summary>克隆仓库零依赖直跑（本机已有 Python &gt;= 3.10）</summary>

```bash
git clone https://github.com/xiaohuaxi/agent-voice-input.git && mkdir -p ~/.local/bin
ln -s "$PWD/agent-voice-input/bin/agent-voice-input" ~/.local/bin/agent-voice-input
```

</details>

**2. 3 步开说** *（编辑 `.env` 时务必去掉行首 `#` 注释符）*：

```bash
# 1) 初始化 ~/.agent-voice-input/（config.toml、.env 与初始热词 hotwords/personal.txt）
agent-voice-input init

# 2) 在 ~/.agent-voice-input/.env 取消注释并填入任意 1 把 ASR API Key
#    国内首选：DASHSCOPE_API_KEY（百炼）或 DEEPSEEK_API_KEY
#    海外首选：OPENROUTER_API_KEY、OPENAI_API_KEY 或 GEMINI_API_KEY
#    （本机已有 Codex ChatGPT 订阅登录时 `auto` 会自动优先复用；
#     若要复用本机 `agy`（默认 `gemini-4-hydrogen`），请在 config.toml 显式设置 `refiner.provider = "agy"`。）

# 3) 连通性体检并启动后台服务（macOS / WSL 首次启动需编译原生桥接）
agent-voice-input doctor --ping && agent-voice-input start
```

- **macOS**：务必在**本机图形终端**（如 Ghostty、`Terminal.app`）里运行 `agent-voice-input start`，切勿经 SSH 或 `launchd` 启动，并按提示为该终端授予麦克风（及按需的自动化/辅助功能）权限。短按 `<= 0.5s` 开/停录音，长按 `0.8s` 取消。
- **Windows（WSL 2 / WSL 3）**：在本地 WSL 终端标签页中运行 `agent-voice-input start`，即可在 Windows 全局按**右 `Ctrl`** 短按开/停、长按 `0.8s` 取消。
- **Ubuntu / GNOME**：运行 `agent-voice-input hotkey setup`（或在 `init` 引导中确认）即可注册 `F9` / `Shift+F9` 与可选 `tmux` `Alt+V`；请在本机图形桌面终端运行 `start` / `restart`（SSH/无头会话会前置拦截且不会误杀在线守护进程）。

---

## 隐私与安全

- **无作者服务器、零遥测**：全部语音与上下文只从本机直连你显式配置的模型渠道，无任何作者中转服务（Apache-2.0 开源）。
- **默认不落盘音频与原文**：运行状态、日志与 `diag.jsonl` 均做凭据脱敏且绝不写口述原文、上下文或热词；仅处理失败或取消在途任务时以 `0600` 暂存 `failed/`（24h 内最多 10 条）供 `retry`。可选 `[archive]`（`save_transcripts` / `save_audio`，供 Agent 复盘热词使用）默认关闭、`0700`/`0600` 权限且受 `.gitignore` 拦截。
- **最小权限读取与范围隔离**：仅读前台窗口元数据、CLI Agent 明文日志及只读 AGY/Codex/Claude 本地会话索引，绝不碰 VS Code/Cursor `state.vscdb` 或聊天/浏览器 DOM。编码模式仅发近期活跃对话与 `git status`/浅层文件名；SSH 仅查白名单主机且零远端密钥。

---

## 常用命令

```bash
agent-voice-input init [--asr P] [--refiner P] [--hotkey K]   # 初始化 ~/.agent-voice-input/（GNOME 支持 --setup-hotkey）
agent-voice-input hotkey setup|status|remove                  # 管理原生 Linux GNOME 快捷键（KDE 输出配置指引）
agent-voice-input start | restart | stop                      # 启停或重启后台守护进程
agent-voice-input status [--history N] [--json]               # 运行状态、生效管线、归档与热词摘要
agent-voice-input doctor [--ping] [--remote] [--json]         # 音频、原生桥接、凭据、钩子与端点探活
agent-voice-input diagnose [--last N] [--json]                # 延迟 p50、缓存命中率与脱敏日志尾部
agent-voice-input retry --list                                # 查看暂存录音（无粘贴安全重跑：retry 1 --dry-run）
agent-voice-input hotwords list|check|add|remove|path         # 管理个人热词 personal.txt（! 置顶与 <- 空耳）
agent-voice-input once --duration 4 --dry-run                 # 单次录音验证全管线（不上屏粘贴）
agent-voice-input integrate [--status] [--dry-run] [--json]   # 按需安全接入多窗口 CLI 钩子
agent-voice-input key-test                                    # 测试按键扫描码与修饰键捕获
```

- **个人热词与 AI 复盘**：编辑 `~/.agent-voice-input/hotwords/personal.txt`（或运行 `agent-voice-input hotwords add 词条 --pin --alias ...`）置顶专名并修正空耳，下一次口述即刻热加载；定期让 Agent 复盘历史转录详见[AI 驱动热词增量复盘指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/hotwords-ai-driven-review.md)。
- **升级 / 卸载**：升级执行 `uv tool upgrade agent-voice-input && agent-voice-input restart`。卸载程序 *（默认保留配置与热词）* 执行 `agent-voice-input stop && uv tool uninstall agent-voice-input` *（可选先跑 `integrate --uninstall`）*；如需彻底清理 `~/.agent-voice-input/`、`~/.cache/agent-voice-input/`、`~/Library/Caches/agent-voice-input/` 与 `%LOCALAPPDATA%\agent-voice-input\cache`，见[使用指南卸载清单](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md#随终端自启升级卸载与文件位置)。
- **随终端自启** *（请先手动跑通 `doctor --ping && start`；macOS 切勿用 `launchd`）*：加入 `~/.zshrc` 或 `~/.bashrc`（仅限独立主终端，排除 SSH、`$TMUX` 与 IDE 内置终端）：
  ```bash
  if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
    case "${TERM_PROGRAM:-}" in vscode|cursor|Cursor|windsurf|Windsurf|zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;; *) command -v agent-voice-input >/dev/null 2>&1 && (agent-voice-input start >/dev/null 2>&1 &) ;; esac
  fi
  ```

---

## 文档导航与许可

- [AI Agent 一站式安装契约（英文）](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/agent-setup.md) · [模型选型与渠道指南](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/providers.zh-CN.md) · [使用指南、兼容性矩阵与 FAQ](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/guide.zh-CN.md) · [可选多窗口钩子](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.zh-CN.md) · [SSH 远端接入](https://github.com/xiaohuaxi/agent-voice-input/blob/main/integrations/README.zh-CN.md#5-ssh-远端-linux-主机零安装直连--可选单文件标题钩子)
- 架构专题：[会话路由与防串台](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/context-routing.md) · [精修上下文与前缀缓存](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/refiner-context-and-caching.md) · [AI 驱动热词复盘](https://github.com/xiaohuaxi/agent-voice-input/blob/main/docs/hotwords-ai-driven-review.md)
- 配置模板与脚本：[`config.example.toml`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.toml) · [`config.example.env`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/config.example.env) · [`install.sh`](https://github.com/xiaohuaxi/agent-voice-input/blob/main/install.sh)
- **安全策略**：[SECURITY.md](https://github.com/xiaohuaxi/agent-voice-input/blob/main/SECURITY.md) · **开源许可**：[Apache-2.0](https://github.com/xiaohuaxi/agent-voice-input/blob/main/LICENSE) · **离线单测**：`PYTHONPATH=src python3 -m unittest discover -s tests -v`
- **致谢**：早期探索受 [`Einstellung/voice-asr`](https://github.com/Einstellung/voice-asr) 启发（`Qwen3-ASR` 结合技术术语上下文、静音门控与响度归一化思路）。
