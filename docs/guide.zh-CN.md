[English](guide.md) | **简体中文**

# 使用指南、兼容性矩阵、热词管理与常见问题

## 支持与验证状态矩阵

**状态图例**：
- `✅` **真机实测**：作者在真实设备上日常使用或端到端实测通过。
- `🧪` **代码与 CI 验证，待真机反馈**：已针对该环境或渠道做专属适配并通过离线单测或 CI 实机自检（真实 `tmux`、真实 `sshd`、`mac_shim`/`win_shim` 自检），欢迎提 Issue 反馈点亮 `✅`。
- `⚪` **通用兜底**：默认 `hotkey.scope = "all"` 下可直接语音精修落字并带窗口级防串台，无专属上下文适配。

| 类别 | 对象 | 状态 | 能力范围、投递方式与已知边界 |
| :--- | :--- | :---: | :--- |
| **宿主机** | **macOS** *（Apple Silicon / Intel）* | `✅` | 日常主力；原生 `mac_shim` 胶囊 + 系统麦克风 |
| **宿主机** | **Windows + WSL2** | `✅` | 日常主力；`win_shim` 原生 WASAPI 采集 + Per-Monitor V2 高分屏胶囊 |
| **宿主机** | **原生 Windows** *（Windows 10/11，无需 WSL 2）* | `🧪` | 完整 M0–M3 能力：本机全局右 Ctrl 守护进程、原生 WASAPI 采集与 Per-Monitor V2 高分屏胶囊、零 UAC `install-service` 开机自启、Windows Terminal / PowerShell / 桌面 IDE 与 Agent 只读会话路由（`integrate`），以及 API Key、官方 ChatGPT OAuth 与本地 `codex-cli` / `agy` 订阅精修（已纳入 `windows-latest` CI 验证，待更多真机反馈） |
| **宿主机** | **SSH 远端 Linux 主机** | `✅` | 零远端安装探针（仅需 Python `>= 3.10`）+ 本地防串台；Ubuntu CI 真实 `sshd` E2E 验证 |
| **宿主机** | **Ubuntu 桌面** *（GNOME & KDE Plasma 5/6）* | `🧪` | Ubuntu 22.04 / 24.04 LTS 无头 CI 全链路验证，前向兼容 26.04 LTS（Wayland & X11）；PulseAudio/PipeWire 采集、`hotkey setup`（`F9` / `Shift+F9`）与 `🔴` 桌面通知；已绑定 `tmux` pane（`Alt+V`）享准确上下文与零剪贴板直投；X11 `F9` 自动粘贴并恢复剪贴板；Wayland `F9` 走 `wl-copy` |
| **宿主机** | **无头 Linux** | `—` | 无本机热键守护进程；支持单次文件转写（`once --file <wav> --dry-run`，仍调用已配置的云端 ASR/精修渠道，`--dry-run` 仅跳过粘贴）及作为零安装 SSH 远端目标主机 |
| **终端** | **macOS Ghostty** | `✅` | JXA（`stdin`）零剪贴板直投 + 同分屏切 `tmux` pane 防串台 + 零钩子完整上下文 *（Codex / Claude Code / AGY CLI 真机实测）* |
| **终端** | **Windows Terminal (WSL2)** | `✅` | `win_shim` 瞬态剪贴板 + 快捷键粘贴（不污染原剪贴板）+ 同窗切 Tab 防串台 + 钩子/`tmux` 准确上下文 *（Codex / Claude Code / AGY CLI 真机实测）* |
| **终端** | **本地 & 远端 `tmux`** | `✅` | **macOS** 与 **Linux 已绑定 `tmux` pane** 零剪贴板直投 / **WSL2** 走 `win_shim` 瞬态剪贴板粘贴；进程树按焦点窗格隔离；Linux & macOS CI 真实 `tmux` E2E 验证 |
| **终端** | **其他内置终端与专用 SSH 客户端** | `🧪` | 已内置粘贴键位路由、防串台与识别规则（名单见下方折叠区）；其他 CLI Agent（OpenCode、Aider 等）走工作区 `git`/文件名兜底 |
| **桌面 App** | **Antigravity / AGY 桌面版** | `✅` *(macOS)* / `🧪` *(Windows)* | **Antigravity 2.0 独立桌面版** macOS 真机实测通过（只读 `conversation_summaries.db` + 标题匹配、工作区 `git`/文件名与 `brain/` 增量缓存及切会话防串台），兼容老版 VS Code Fork *（WSL2 仅扫 WSL 目录）* |
| **桌面 App** | **ChatGPT / Codex 统一桌面端** | `✅` *(macOS)* / `🧪` *(Windows)* | macOS 真机实测通过（`com.openai.codex`）：只读 `~/.codex/sqlite/codex.db` + `~/.codex/sessions/*.jsonl`，本地仓库任务自动升格 `agent` 模式，普通云端 ChatGPT 保持 `general` 模式，投递前复核同窗切会话；Windows 提供精修落字与锁窗防串台 |
| **桌面 App** | **Claude 桌面版** | `✅` *(macOS)* / `🧪` *(Windows)* | macOS 真机实测通过（`com.anthropic.claudefordesktop`）：**Code & Cowork** 本地会话绑定（有界只读 `AXWebArea` 探测、`Claude`/`Claude-3p` 扫描、`50K` 缓存与投递前复核），云端 Chat 保持 `general` 模式；Windows 提供精修落字与锁窗防串台 |
| **桌面 App** | **Grok Bot** | `✅` *(macOS)* | macOS 真机实测通过（`com.anysphere.sand`）：原生只读会话绑定，活跃对话自动升格 `agent` 模式并挂载 `50K` 增量 replica 缓存与投递前 Bot/账号切换复核，空对话安全降级为 `general` 模式 |
| **桌面 App** | **其他桌面 IDE** | `🧪` | IDE（**VS Code**、**Cursor**、**Windsurf**、**JetBrains**、**Zed** 等）走 `coding_gui` 挂载工作区 `git`/文件名；在 IDE 内置终端运行 CLI Agent 同样按 `coding_gui` 处理（跳过 CLI `sync_session` 与内置终端分屏区分） |
| **桌面 App** | **其他任意桌面 App** *（浏览器、IM、笔记、邮件等）* | `⚪` | 默认 `hotkey.scope = "all"` 走 `general` 通用润色模式（仅挂个人热词，精修落字 + 锁窗防串台） |

<details>
<summary><b>其他内置终端与专用 SSH 客户端完整清单（<code>🧪</code>）</b></summary>

- **macOS 终端**：`Terminal.app` 与 `iTerm2`（标签页 `tty` 定位与 iTerm2 零弹窗自动化），以及 `WezTerm`、`Kitty`、`Alacritty`、`Warp`、`Hyper`、`Rio`、`Tabby`（进程树/标题路由）
- **Linux 终端**：`GNOME Terminal`、`Ptyxis / Console`、`Konsole`、`Ghostty`、`Kitty`、`Alacritty`、`WezTerm`、`Foot`、`xterm` *（Ubuntu 22.04 / 24.04 GNOME & KDE Plasma 无头 CI 验证；零剪贴板直投仅限已绑定 `tmux` pane）*
- **Windows 终端**：`WezTerm`、`Alacritty`、`Ghostty`、`Tabby`、`Hyper`、`Rio`、`Warp`、`Mintty`、`PuTTY`、`KiTTY`
- **专用 SSH 客户端**：`MobaXterm`、`Xshell`、`WindTerm`、`SecureCRT`、`Termius`、`Electerm`、`FinalShell`、`RoyalTS`

</details>

---

## 平台机制细节（macOS、原生 Windows / WSL 2 与 Ubuntu 桌面）

### macOS（`Ghostty`、`tmux` 与其他终端）

- **原生 Retina 胶囊与投递**：首次启动经 `/usr/bin/swiftc` 编译缓存原生 `mac_shim`（约 5–15 秒），支持 `RCommand` / `RControl` / `ROption` / `Fn` 短按或 `ptt` 按住说话、远程桌面自动让行（`Windows App`、`屏幕共享`、Parsec、VMware/Parallels）并渲染 Retina 胶囊。**macOS Ghostty 与 `tmux`** 内直投不碰剪贴板；其他窗口锁定起点窗口 ID 后走原生 `CGEvent` `Cmd+V` 并带剪贴板快照还原。
- **零钩子分屏与 `tmux` 绑定**：读取 Ghostty 分屏 `tty`/`cwd`、`Terminal.app`（`🧪`）当前标签页 `tty`、`iTerm2`（`🧪`，零弹窗自动化预检并支持 PTY 回退）或终端子进程 PTY 树（含 `tmux` 焦点窗格）绑定 `codex`/`claude`/`agy` 会话；默认使用系统麦克风（`[audio] macos_device = "default"`）。
- **轻量 TCC 权限**：所有权限均归属于**执行 `agent-voice-input start` 的图形终端**（换终端重启需为新终端重新授权）。
  - **麦克风**（必选，供 `ffmpeg`）。
  - **自动化（Automation → Ghostty / Terminal / iTerm2）**（按所用终端授予一次，用于读取精确 `tty`）。
  - **辅助功能（Accessibility）**（向桌面 GUI 应用及非 `tmux` 下的非 Ghostty 终端发送 `Cmd+V`，以及第三方终端/桌面端读取窗口标题与会话绑定时必需；仅在 Ghostty 或 `tmux` 内直投时无需）。
  - **输入监控（Input Monitoring）**：默认修饰键热键（`RControl` / `RCommand` / `ROption` / `Fn`）**不需要**。

### Windows（原生与 WSL 2，含远程桌面与 `tmux`）

- **原生 Windows（无需 WSL 2，`🧪`）**：直接运行于 Windows 10/11（`%LOCALAPPDATA%\agent-voice-input`、回环反向 TCP `win_shim` 桥接、零 UAC `install-service` 开机自启），支持 Windows Terminal / PowerShell / 桌面 IDE 与 Agent 只读会话路由（`agent-voice-input integrate`），并完整支持 API Key、官方 ChatGPT OAuth 及本地 `codex-cli` / `agy` 订阅精修（原生 `.exe`/`.com` 与安全解包 npm `cmd-shim`、防 BatBadBut 注入与 Win32 Job Object 进程树回收）。
- **全局作用域、远程桌面让行与高分屏胶囊**：默认单击右 Ctrl（`RControl`）在终端、IDE 与桌面应用中开/停录音（`hotkey.scope = "all"`，可选 `"coding"` / `"terminals"`；组合键如 `RControl+C` 原样放行），显示 Per-Monitor V2 高分屏胶囊。聚焦远程桌面/虚拟机客户端（`mstsc`、`vmconnect`、Parsec、RustDesk 等）时静默让行热键（`yield_remote_desktop = true`；默认放行裸 `msrdc` 保护 Win11 WSLg，非 WSLg 的 AVD/Windows 365 用户可加 `ignore_apps = ["msrdc"]`）。WSL2 下即便在 `tmux` 内也走 `win_shim` 瞬态剪贴板快照 + 按进程路由快捷键（`Ctrl+V`、`Ctrl+Shift+V` 或 `Shift+Insert`）且不污染原剪贴板。
- **原生 WASAPI 采集**：常驻 `win_shim` 调用 Windows WASAPI 16 kHz 采集，避开 WSLg `RDPSource` 休眠零包死锁；起止提示音默认关闭以免触发 RDP 音频唤醒延迟。首次 C# 编译 + Defender 扫描约需 15–60 秒+。
- **零配置 `tmux` 与终端钩子**：WSL 2 下无需改 `~/.tmux.conf` 即追踪焦点 `tmux` 窗格，仅在不用 `tmux` 且**同一目录多开独立窗口**时才需按需执行 `agent-voice-input integrate`；**原生 Windows** 建议执行 `agent-voice-input integrate` 安装 PowerShell `$PROFILE` 提示符标题复位与 CLI OSC 2 钩子（见 [`integrations/README.zh-CN.md`](../integrations/README.zh-CN.md)）。

### Ubuntu 桌面（GNOME & KDE Plasma 5/6，Wayland & X11）

- **零 root 桌面快捷键与通知**：在 **Ubuntu 22.04 / 24.04 LTS** 无头 CI 全链路验证，前向兼容 **26.04 LTS**（`🧪`）。执行 `agent-voice-input hotkey setup`（或 `init --setup-hotkey`；非交互脚本传 `--no-setup-hotkey` 跳过确认）即可经 GNOME `gsettings` 或 KDE Plasma `kglobalaccel` D-Bus 注册全局快捷键（默认 `F9` 开/停、`Shift+F9` 取消；KDE 下全局 `F9` 会覆盖 Dolphin 应用内 `F9`，可随时用 `--binding "Meta+Shift+V"` 修改），录音状态以非阻塞 `🔴` 桌面通知（`gdbus`）提示。
- **三层投递与上下文策略**：
  - **已绑定 `tmux` pane（`~/.tmux.conf` 配 `Alt+V`）**：在 Wayland 与 X11 下均享准确仓库/会话上下文与零剪贴板 `tmux paste-buffer` 定向直投。
  - **X11 全局 `F9`**：通过 `xprop` + `/proc` 路由窗口并由 `xclip` + `xdotool` 同窗自动粘贴与有界剪贴板恢复。
  - **Wayland 全局 `F9`**：安全退回 `general` 模式，经 `wl-copy` 复制到剪贴板由用户手动粘贴。
- **音频采集与宿主机依赖**：通过 PulseAudio / PipeWire-Pulse 采集（`ffmpeg`，`[audio].linux_source = "default"`，自动跳过 `*.monitor` 回环源）。Wayland 安装 `ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin`；X11 安装 `ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin`。

---

## 热词管理（支持让 Agent 帮你打理）

用 `~/.agent-voice-input/hotwords/personal.txt` 扁平纯文本统一管理人名、项目专名与顽固空耳（`agent-voice-input hotwords path` 查看真身路径；下次口述自动热加载；目录级 `flock` 写锁零 `.lock` 文件）：

- **初始开发者词表与 dotfiles 目录软链**：首次 `agent-voice-input init` 会写入约 18 个常见 AI/开发者初始词（可自由增删，`init --force` 绝不覆盖）。跨机同步时请**对 `hotwords/` 目录建软链**，不要对 `personal.txt` 建单文件软链（读写侧均会拒绝）：
  - **运行 `init` 之前**：`mkdir -p ~/.agent-voice-input && ln -s ~/.dotfiles/avi-hotwords ~/.agent-voice-input/hotwords`
  - **已运行过 `init`**：先把本地 `personal.txt` 备份/合并进 `~/.dotfiles/avi-hotwords/`，删除本地 `~/.agent-voice-input/hotwords` 目录后再 `ln -s ~/.dotfiles/avi-hotwords ~/.agent-voice-input/hotwords`（若本地仍是真实目录就直接 `ln -sfn` 会生成嵌套软链）。
- **置顶（`!`）与可选空耳（`<-`）**：核心词加 `!` 置顶（如 `!Antigravity` 或 `agent-voice-input hotwords add Antigravity --pin`）；顽固误听写 `规范词 <- 误识1, 误识2` 或 `agent-voice-input hotwords add Harness --alias 哈尼斯,哈尼思`（单条最多 5 个误识、拒单字、仅纯 ASCII 两字别名告警（中文等非 ASCII 两字别名默认放行）、多词共享的歧义别名自动隐藏且保留两侧规范词）。一阶段 ASR 仅收规范词，二阶段/单跳用空耳纠偏。
- **永久拒收表（`suppress.txt`）与 `# keep` 保留注释**：可在同目录维护 `~/.agent-voice-input/hotwords/suppress.txt` 记录永久拒收的整词（如 `CommonWord`）或定向危险空耳（如 `Claude Code <- 克的, 考的`），随 `hotwords/` 软链跨机同步；不参与 ASR/精修提示词，仅在开启默认内联语音词库且语音新增热词时于写锁内只读核对以避开已屏蔽词（运行期仍绝不自动写入 `suppress.txt`），`agent-voice-input hotwords check` 仅以非阻断的 `[SUPPRESS WARN]` 提示冲突。对低频但需长期保留的人名/专名，可在 `personal.txt` 行内追加 `# keep` 注释（如 `张明 # keep 家人`），供定期沉睡词复盘识别并自动豁免。
- **双阶段配额预算**：
  - **一阶段 ASR**：按权重分层（`! 置顶` > `带空耳` > `普通词`，层内保留文件行序）。`general` 模式 100% 归个人词；`agent` 模式为仓库/会话动态词保底至少 30% 并自动回流空位（阿里百炼 **150 词 / 1,800 字**、豆包 **50 词 / 1,000 字**、OpenAI `keywords[]` **50 词**、OpenRouter `keyterms` 在 `microsoft/mai-transcribe-2.5` 上 **1,000 词** / 其余已验证模型 **50 词** / 未验证模型不发送、Whisper **35 词 / 353 字**；`deepseek-asr` 由二阶段兜底）。
  - **二阶段 / 单跳块 0（`<vocabulary_hints>`）**：同样按优先级分层（`!` 置顶 → 有效 `<-` 别名 → 普通词，各层内保持文件行序）选取前 **350 条 / 3,000 字**（双模式统一生效）。随时用 `agent-voice-input hotwords list [--json]` 查看用量与告警。
- **两条 Agent 协作纪律**：**改 `personal.txt` 前必须先展示 diff 经你确认再落盘；不要凭空猜空耳，实战撞见真实错听后再补 `<-` 映射**。

```text
# 1. 首次冷启动建库（只提炼规范词，不猜空耳）
读我最近几个项目和 README/规范，帮我提炼一份去噪后的扁平个人与跨项目高频专名草案写入 ~/.agent-voice-input/hotwords/personal.txt（仅对最高频核心词加 ! 置顶），不要凭空猜空耳，先给我看 diff，确认后再落盘。

# 2. 遇错听秒补空耳映射
刚才语音把 "Harness" 听成了 "哈尼斯"，帮我用 `agent-voice-input hotwords add Harness --alias 哈尼斯` 补一条空耳映射（先给我看变动再执行）。

# 3. 定期体检瘦身与调优排序
运行 `agent-voice-input hotwords list --json` 检查是否临近一/二阶段预算或存在告警，把低频过时词裁掉、把跨项目高频词加 `!` 置顶，先出 diff 给我确认后再改。
```

如需基于真实转录与历史会话做定期 AI 驱动增量复盘（配合 `suppress.txt` 与 `# keep` 保护），详见 [architecture/hotwords.md](architecture/hotwords.md)。

### 语音维护词库（内联语音指令）

默认开启 `[hotwords] inline_commands = true` 且处于二阶段文本 AI 精修链路时，你可以直接用**任意语言**口述显式词库指令，自动更新 `~/.agent-voice-input/hotwords/personal.txt`，无需切窗手改文件：

- **支持的 5 类语音指令**：
  | 指令类型 | 作用 | 示例口令（中 / 英） |
  | :--- | :--- | :--- |
  | `add_term` | 新增规范词（词库已有时保持原大小写不变） | “把 KestrelDB 加进个人词库” / *“add KestrelDB to hotwords”* |
  | `add_alias` | 添加误听别名映射（`规范词 <- 误听`） | “把卡夫卡识别成 Kafka 记进词库” / *“map 'koffka' to Kafka in hotwords”* |
  | `set_case` | 原位修改大小写（保留 `!` 置顶、`<-` 别名与 `# keep` 注释；不存在时按新词写入） | “把词库里的 FooBar 改成全小写” / *“change FooBar to lowercase in hotwords”* |
  | `remove_term` | 删除未受保护的整条热词 | “从词库里删掉 OldTool” / *“remove OldTool from hotwords”* |
  | `remove_alias` | 删除指定误听别名（允许用于 `!` / `# keep` 词条） | “把热词库里 Kafka 的卡夫卡别名删掉” / *“remove alias 'koffka' from Kafka in hotwords”* |
- **支持的 5 种中文口语称谓**：直接说「**词库**」「**个人词库**」「**默认词库**」「**热词库**」「**术语库**」均可自然触发（英文支持 *hotwords* / *personal dictionary* / *glossary* 等）。
- **三种常见用法**：
  - **纯指令**：至少包含 1 条有效操作时，仅更新 `personal.txt` 并弹 HUD 提示，绝不粘贴正文、不碰剪贴板；若整批操作均被护栏拒绝（如冲突、未在口述中匹配到词条或英文别名过短），会安全回退为普通口述照常落字（绝不误吞），并补发柔和琥珀提示；
  - **混合句**：正文照常落字，仅剥离顺带提到的词库指令从句（如“帮我看下配置，顺便把 KestrelDB 加进词库”）；
  - **跨轮纠错** *（仅内存保存同作用域最近 180 秒 / 2 轮，不落盘）*：针对上一句误听即时补录（如“刚才那个听错了，不是黑盒，是 headless，记进词库”）。
- **触发与不触发对照**：
  - **会触发**：带有明确改词库意图——“把默认词库里的 FooBar 改成全小写” / *“change FooBar to lowercase in hotwords”*；
  - **不会触发** *（作为正常口述原文落字，绝不误吞）*：未提词库的普通大小写评论（“FooBar 应该是小写” / *“FooBar should be lowercase”*）、面向对话对象的错字澄清（“刚才打错了，我说的是 FooBar” / *“sorry, I meant FooBar”*），以及代码/配置中讨论内置词库的普通口述。
- **保护护栏、双语反馈与生效范围**：
  - `!` 置顶词与 `# keep` 词条受保护，语音 `remove_term` 会自动跳过（`remove_alias` 与 `set_case` 允许执行且保留原有保护）；`suppress.txt` 拦截语音新增，且绝不会经语音自动写入 `suppress.txt`。
  - Toast 提示跟随 `[ui].language` 自动切换中英文：包含任意成功变更的批次（含部分成功的混合批）使用绿色完成态；无成功变更的纯非致命护栏/跳过（受保护跳过、已屏蔽、词库未找到、冲突、未匹配、英文别名过短、词库忙、含敏感信息等）映射至非居中琥珀色警告态，仅真正的写盘失败才会触发错误告警。
  - **生效范围**：仅在**二阶段文本 AI 精修**（`agent` 与 `general` 双模式）下生效；默认在单跳多模态音频（非 `codex-cli`/`agy` 渠道显式设置 `refiner.force_on_single_hop = true` 启用二阶段时除外）或 `refiner.provider = "off"` 下不触发。可在 `config.toml` 设 `[hotwords] inline_commands = false` 关闭。

---

## 进阶配置、本地归档与 CLI 参数

- **统一应用家目录（`~/.agent-voice-input/`）**：`config.toml`、`.env`、`auth/chatgpt.json`（经 `auth login` 登录后）、`hotwords/personal.txt`、`general/history.json`（默认开启的通用模式滚动口述上下文）与可选 `audio/`、`transcripts/` 均位于 `~/.agent-voice-input/`（受 `AGENT_VOICE_INPUT_HOME` 覆盖）。`init` 生成默认全忽略、仅放行 `hotwords/` 的 `.gitignore`；`init --force` 仅覆写 `config.toml`，绝不覆盖 `.env`、`auth/`、`personal.txt` 与 `.gitignore`。
- **渠道默认模型与界面语言**：`model = ""` 时自动匹配渠道默认模型；CLI 切换 `provider` 且未传 `--*-model` 时重置为新渠道默认。`ui.language` 支持 `"auto"`、`"zh"`、`"en"` 及 BCP 47 标签（如 `"zh-CN"` / `"en-US"`）。
- **两阶段 vs 单跳协议（`asr.api`、`asr.doubao_resource_id`）**：`"auto"` 将专用 STT 路由至两阶段，将本机 CLI 原生音频（`codex-cli` 与显式启用的 `agy`：有 `ffmpeg` 且压缩成功时 `32 kbps` MP3 上限 `610s`，无 `ffmpeg` 或 MP3 编码失败回退 WAV 时强制 `180s` 串行切分，全程单路串行；纯单跳且拒绝 `refiner.force_on_single_hop = true`）、原生 `gemini`、百炼 `qwen*-omni*`、官方 OpenAI `gpt-audio-1.5` / `gpt-audio-mini` 或显式 `asr.api = "chat-completions"` 路由至单跳（共享 50K `<session_reference_log>` 块，非 `codex-cli`/`agy` 单跳 `>= 3s` 内存压 `64 kbps` MP3、上限 `610s`；默认跳过二阶段，非 `codex-cli`/`agy` 渠道可设 `refiner.force_on_single_hop = true`）。DeepSeek 官方 ASR 仅支持 `asr.api = "auto"`。
- **二阶段协议、思考档位与可选 Fast 提速（`refiner.api`、`effort`、`fast`、`session_max_turns`）**：`refiner.api = "auto"` 将 `chatgpt`（官方 OpenAI OAuth，别名 `codex`）与官方 `openai` 路由至无状态 HTTP `/responses`（`store=false`、`stream=true`），`codex-cli` 走本机官方 `codex app-server` stdio JSON-RPC，`agy` 走 `agy acp` stdio JSON-RPC，`gemini` 走 `:generateContent`，其余走 `/chat/completions`。`asr.effort` / `refiner.effort` 默认留空 `""`（`chatgpt`、`codex-cli`、`openai`、`agy` 与 `openrouter` 二阶段精修以及 `codex-cli` / `agy` 原生音频单跳默认为 `"low"`——其中 `chatgpt` 与官方 `openai` 显式指定 `gpt-6-luna` 时默认 `"none"`——其余二阶段渠道及其他一阶段单跳为 `"none"`），支持 `"default"` 或 `"none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"`。`refiner.fast` 默认关闭（`false`，严格布尔值，仅支持用户手动开启）：设为 `true` 时，`codex-cli` 仅在 `turn/start` 附加单轮 `serviceTierForTurn = "priority"`（绝不修改 `~/.codex/config.toml`，也不传 `-c service_tier` 或改动 `thread/start`），`chatgpt` 与官方 OpenAI `/v1/responses` 仅在官方端点附加 `service_tier = "priority"`（显式配置含 `agy` 在内的不支持渠道、第三方 `base_url` 或 `chat-completions` 时校验报错；`auto` 仅在解析到上述支持通道时生效）。`agy` **二阶段文本**的 `refiner.session_max_turns = 0` 按 200K 淘汰或词表变化自然轮换，而 **`agy` 原生音频单跳**执行有界会话复用（最多 `8` 轮、累计 `600s` 音频与 `600s` 空闲 TTL，累加超 `600s` 前先轮换关闭旧会话，单条 `> 600s` 音频强制独立冷建并在完成后立即关闭热清理）；`codex-cli` 单线程上限为 20 轮（或更小正整数 `session_max_turns`）与 `120K` 输入 token。
- **附加偏好指令、前缀缓存与冷启动回退**：通过 `refiner.extra_instructions` 追加个人偏好（上限 20 条 / 2,000 字，两阶段与单跳统一生效）。近期对话（`context_max_chars = 200000`）按 `50K` 封口块前置，末尾拼装 `<workspace_git_status>` 与 `<asr_draft_to_clean>`。已识别的编码会话新开为空/极短时，`cold_start_fallback` 控制同目录历史复用：`"auto"` 同时补一阶段热词并前置 1 块冻结的 `<= 40K` `<prior_session_reference>` 历史正文，`"hotwords"` 仅补一阶段热词，`"off"` 关闭历史回退。详见 [architecture.md](architecture.md)、[architecture/context-routing.md](architecture/context-routing.md) 与 [architecture/refiner-and-caching.md](architecture/refiner-and-caching.md)。
- **`general` 模式个人近期口述上下文（`[refiner.general_history]`，默认开启）**：默认开启（`enabled = true`、`persist = "always"`）。保存已确认粘贴的 `general` 模式终稿（全模式入桶前整条拦截含密内容），以只读 `<personal_dictation_log>` 前缀缓存块（默认 `chunk_chars = 10000`，范围 `500..max_chars`；`max_chars = 40000`，范围 `1000..200000`）送往你配置的**二阶段精修渠道**，并作为显式本机 CLI 单跳例外在 **`codex-cli` 与 `agy` 原生音频单跳**冷启动 `:audio` 线程/会话首轮注入（续轮直接复用 `:audio` 缓存、历史淘汰时随 `eviction_epoch` 自动冷重建、确认粘贴后按共享 `codex-cli` / `agy` 指纹回写历史，且任意含密输出会立即弃置并关闭/退订该 `:audio` 会话）；与 `agent` 编码会话、一阶段 STT 以及 Gemini 等其余单跳渠道完全隔离。持久化由 `persist = "always" | "on_exit" | "off"` 控制（默认 `"always"`），以 `0600` 权限、按接收方指纹隔离并受 `.gitignore` 拦截的方式存入 `~/.agent-voice-input/general/history.json`（`"always"` 每句确认粘贴后原子落盘；`"on_exit"` 启动加载后立即删盘、仅在守护进程退出时落盘；设 `persist = "off"` 切为纯内存模式并在重启时清空；设 `enabled = false` 可彻底关闭并在下次启动时清理残留快照）。其中官方 OAuth（`chatgpt`）渠道按登录账号自动隔离跨账号快照，HTTP API Key 渠道按渠道、端点（`base_url`）与 OpenRouter 上游厂商自动隔离（不以密钥哈希分桶）；而 `codex-cli` 与 `agy` 作为本地 CLI 会话渠道，受启动期懒加载限制仅做 provider 级指纹隔离——若在本机切换了 `codex` 或 `agy` 登录账号且希望立刻隔离旧的通用口述历史，请先完全停止守护进程（`agent-voice-input stop`，等待退出写盘完成），再删除 `~/.agent-voice-input/general/history.json`，切换登录账号后再重新启动（改用 `persist = "off"` 同样须重启守护进程才能清空当前内存历史）。`scope = "global"`（默认，`agy` 二阶段文本推荐）在日常应用间共享近期口述（一个日常应用内粘贴的文本会在另一日常应用口述时发给二阶段精修或 `codex-cli`/`agy` 音频单跳）；`scope = "app"` 按 `bundle_id`/进程名分桶隔离（绝不读窗口标题；**`agy` 二阶段文本**在 `app` 模式下每轮冷起，而 **`codex-cli` 与 `agy` 音频单跳**均按应用维护独立 `:audio` 会话）。使用 `provider = "agy"` 时建议中文场景 `max_chars <= ~50000`（受 175KB UTF-8 护栏限制，冷建有效上限约 52K 中文）。
- **可选跨平台切回自动填入（`[delivery].deferred_paste_timeout_sec`）**：默认关闭（`0`；可选 `0` 或 `10..600` 秒）。识别/精修期间切离原窗口或标签页时，单句文本按目标分槽存入内存 FIFO 信箱（最多 `4` 个目标、每目标 `4` 条、全局 `8` 条，独立双时钟 TTL 与 LRU 淘汰），支持 **macOS 单实例 Ghostty（`surface_id`）与 `tmux` 窗格**（零剪贴板直投 + 条件清残余板）、**macOS 单实例且已绑定具体会话的 Grok Bot（`com.anysphere.sand`）**（`no_fallback_write` 受护 `Cmd+V` 自动粘贴与 `2.5s` 剪贴板恢复/清板窗口，不做易漂移的 Electron AX 输入框强校验）及 **Windows / WSL 2 终端与专用 SSH 客户端**（`no_fallback_write` 自动粘贴与 `1.2s` 恢复窗口）。新开录音期间暂停投递；手动粘贴按桥接 `fallback_id` 精确去重，跨窗继续口述或复制其他内容不会误撤其余等待槽位；取消、休眠/锁屏或超时静默撤防。**行为与识别边界**：① 即使关闭延迟投递（`0`）或在不支持该能力的平台（Linux、普通 GUI 应用）上，连续跨窗回退剪贴板也仅保留最新一条干净纯文本，不再跨窗拼接历史未贴文本；② macOS Grok Bot 仅在单实例且已绑定具体会话时进入切回自动续贴（未选会话页及其他桌面端仅回退剪贴板并提示手动粘贴），投递前依赖窗口/会话身份与键鼠静默门禁，不强校验易漂移的 Electron AX 输入框角色；③ Windows Terminal 下无会话/序号/项目区分度的泛化裸壳标题（如 `Windows PowerShell`、`bash`、`Ubuntu-24.04` 等）会直接回退普通剪贴板不入自动投递信箱，而同一窗口内完全同名的非泛化标签页在缺少序号或会话指纹时也无法自动区分——推荐执行 `agent-voice-input integrate` 启用官方钩子写入 `[#token]` 标题指纹，或手动区分标签页标题。
- **静音压缩、同渠道重试与可选本地归档（`[audio]`、`max_retries`、`[archive]`）**：
  - `[audio].silence_trim = "balanced" | "conservative" | "off"` 上传前压缩长思考停顿；支持最长 10 分钟口述并按停顿自动切分（OpenRouter 超 `300s`、DeepSeek 超 `115s`、其余两阶段 STT 及无 `ffmpeg` 或 MP3 编码失败回退 WAV 的 `codex-cli`/`agy` 音频超 `180s`［`codex-cli` 与 `agy` 全程单路串行］、其余单跳及有 `ffmpeg` 压 `32 kbps` MP3 的 `codex-cli`/`agy` 音频超 `610s`，其余渠道最多 `2` 路并发）；失败或取消在途任务的录音以 `0600` 暂存于 `failed/`（24h 内最多 10 条）——用 `agent-voice-input retry --list` 查看，默认 `agent-voice-input retry 1` 会将恢复文本持久写入剪贴板而不自动粘贴（传 `--paste` 可自动粘贴到当前前台窗口，`--no-paste` 兼容保持仅写剪贴板，`--dry-run` 仅打印不写板；仍会请求所配云端模型，开启 `archive.save_transcripts = true` 时同步补入 `transcripts/`）。
  - 两阶段默认 `max_retries = 2`（`0..10`），受 `timeout_sec` 与 9 秒建连/TLS 上限约束；单跳渠道（`gemini`、`codex-cli`、`agy` 与多模态 chat-audio）在 `timeout_sec >= 10s` 且音频超过 `60s` 时，单分片超时会自动放宽为 `max(timeout_sec, 60 + audio_sec * 0.25)`（例如 10 分钟音频约 `210s`）。HTTP 一阶段分块识别时，`timeout_sec` 按单个分块计算请求与重试预算（不含本地预压缩与多分块排队等待）；`codex-cli` 与 `agy` 则将本地 MP3 预压缩计入单分片预算（若 `> 180s` 音频编码失败回退 WAV，外层分片管线会自动按 `180s` 重切并按片独立计预算串行发送）。一阶段遇 HTTP 429 会在冷却期自动降级串行并尊重 `Retry-After`，当 `max_retries > 0` 时在单分块剩余 `timeout_sec` 预算内允许最多 `max(max_retries, 5)` 次受控重试。
  - `[archive]` 默认全关（`0700` 目录 / `0600` 文件、受 `.gitignore` 拦截，在 `status`/`doctor`/`start` 中展示 `Archive:` 摘要）：`save_transcripts = true` 按月追加 **16 字段** 纯转录 JSONL（含 ASR 草稿、终稿及向后兼容的 `agent` / `agent_session_id` / `version` / `build_id`，兼容旧版 12/14 字段记录，绝不写上下文/热词/凭据）至 `~/.agent-voice-input/transcripts/YYYY-MM.jsonl`；`save_audio = true` 归档有效录音为 `16 kHz` `64 kbps` MP3 至 `~/.agent-voice-input/audio/<id>.mp3`（`audio_max_count = 1000`，`0` 不淘汰）。转录、音频与 `diag.jsonl` 共享短 ID（`YYYYMMDD-HHMMSS-<4hex>`）。

### 核心 CLI 覆盖参数

| CLI 参数 | 说明 |
| :--- | :--- |
| `--config PATH` | 指定 `config.toml` 或 `config.json` 路径（亦支持 `AGENT_VOICE_INPUT_CONFIG` 与 `AGENT_VOICE_INPUT_HOME`） |
| `--asr`, `--asr-provider` | 一阶段渠道（`auto`, `codex-cli`, `agy`, `dashscope`, `doubao`, `deepseek`, `openai`, `gemini`, `groq`, `openrouter`, `siliconflow`, `openai-compatible`；别名 `volcengine`/`volc` → `doubao`、`bailian` → `dashscope`） |
| `--asr-model`, `--asr-api`, `--asr-effort` | 一阶段上游模型 ID、协议（`auto`, `audio-transcriptions`, `chat-completions`）与思考档位 |
| `--refiner`, `--refiner-provider` | 二阶段渠道（`auto`, `chatgpt`, `codex-cli`, `agy`, `deepseek`, `dashscope`, `volcengine`, `openrouter`, `gemini`, `openai`, `groq`, `siliconflow`, `openai-compatible`, `off`；别名 `codex` → `chatgpt`、`doubao`/`volc`/`ark` → `volcengine`、`bailian` → `dashscope`） |
| `--refiner-model`, `--refiner-api`, `--refiner-effort`, `--effort` | 二阶段上游模型 ID、协议（`auto`, `chat-completions`, `responses`）与思考档位 |

*（环境变量仅留给厂商凭据、引导路径 `AGENT_VOICE_INPUT_HOME` / `AGENT_VOICE_INPUT_CONFIG` / `AGENT_VOICE_INPUT_RUNTIME_DIR` 及底层运行期诊断项；常规参数统一放 `config.toml`。）*

---

## 日常运维与常见问题（FAQ）

### 随终端自启、升级、卸载与文件位置

- **随终端幂等自启**（请先在独立图形终端手动验收 `agent-voice-input doctor --ping && agent-voice-input start` 通过后再配置；在 `~/.zshrc` 或 `~/.bashrc` 加入以下限定独立主终端、排除 SSH / `$TMUX` / IDE 内置终端的非阻塞后台启动）：
  ```bash
  if [ -z "${SSH_CONNECTION:-}${TMUX:-}${ZED_TERM:-}" ] && [ "${TERMINAL_EMULATOR:-}" != "JetBrains-JediTerm" ]; then
    case "${TERM_PROGRAM:-}" in vscode|cursor|Cursor|windsurf|Windsurf|zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro) ;; *) command -v agent-voice-input >/dev/null 2>&1 && (agent-voice-input start >/dev/null 2>&1 &) ;; esac
  fi
  ```
  > **警告（macOS）**：切勿用 `launchd`（LaunchAgent）在后台拉起守护进程。经 `launchd` 启动会丢失 GUI 终端的麦克风与自动化 TCC 权限归属，导致录音静默全 0 静音；请务必在本机已授权的独立图形终端内启动。
- **升级**：`uv tool upgrade agent-voice-input && agent-voice-input restart`（或重跑 `install.sh`；源码直跑用户执行 `git pull && agent-voice-input restart`）。**原生 Windows（PowerShell 5.1+）**避免使用 `&&`，改用 `uv tool upgrade agent-voice-input; if ($LASTEXITCODE -eq 0) { agent-voice-input restart }`（或重跑 `install.ps1`）。
- **卸载**：
  1. **卸载程序**（默认保留个人配置与热词，便于日后重装）：
     - **macOS / Linux / WSL 2**：
       ```bash
       agent-voice-input stop
       agent-voice-input hotkey remove           # 可选（Linux）：移除受管桌面快捷键
       agent-voice-input integrate --uninstall   # 可选：移除受管 CLI 钩子
       uv tool uninstall agent-voice-input       # 或 rm ~/.local/bin/agent-voice-input
       ```
     - **原生 Windows（PowerShell 5.1+）**：运行 `uninstall.ps1`（停止守护进程，通过 `agent-voice-input uninstall-service` 及直接 HKCU 清理移除 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\AgentVoiceInput` 登录自启项，并卸载程序；可先按需执行 `agent-voice-input integrate --uninstall`，或传入 `-Purge` 一并清理默认 `%LOCALAPPDATA%\agent-voice-input` 数据，详见 [`agent-setup.md`](agent-setup.md)）。
  2. **可选彻底清理**（如不再使用，手动删除以下个人配置、`.env` API Key、`auth/` OAuth 凭据、缓存与登录/shell 自启项）：
     - 可先执行 `agent-voice-input auth logout --forget-client`
     - `~/.agent-voice-input/`*（POSIX / WSL 2）* 或 `%LOCALAPPDATA%\agent-voice-input\`*（原生 Windows 默认应用目录，含 `config.toml`、`.env`、`auth/chatgpt.json`、`hotwords/personal.txt`、可选 `audio/`、`transcripts/`、`runtime/` 与 `cache\`；可经 `uninstall.ps1 -Purge` 一并删除）*
     - `~/.cache/agent-voice-input/`（或 `$XDG_RUNTIME_DIR/agent-voice-input`）
     - `~/Library/Caches/agent-voice-input/`（macOS）
     - `%LOCALAPPDATA%\agent-voice-input\cache`（WSL 2 原生桥接缓存）
     - 如曾在 `~/.zshrc` / `~/.bashrc` 添加过随终端自启行，请一并移除；原生 Windows 若单独配置过登录自启，运行 `agent-voice-input uninstall-service` 移除 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\AgentVoiceInput`
- **文件存放位置**：
  | 路径 | 用途 |
  | :--- | :--- |
  | `~/.agent-voice-input/` *（POSIX / WSL 2）* / `%LOCALAPPDATA%\agent-voice-input\` *（原生 Windows）* | 应用家目录（`config.toml`、`.env`、`auth/chatgpt.json`、`hotwords/personal.txt`、`general/history.json`、可选 `audio/` 与 `transcripts/`） |
  | `~/.cache/agent-voice-input/` *（或 `$XDG_RUNTIME_DIR/agent-voice-input`）* / `%LOCALAPPDATA%\agent-voice-input\runtime\` *（原生 Windows）* | 运行目录（`control.sock` / `control.json`、`daemon.lock`、`daemon.log`、`diag.jsonl`、`failed/`、`sessions/`） |
  | `~/.cache/agent-voice-input/integrate-backups/` *（POSIX / WSL 2，或 `$XDG_CACHE_HOME/agent-voice-input/integrate-backups/`）* / `%LOCALAPPDATA%\agent-voice-input\cache\integrate-backups\` *（原生 Windows）* | `agent-voice-input integrate` 修改配置前的自动备份目录 |
  | `~/Library/Caches/agent-voice-input/` *（macOS）* | 编译后的 `mac_shim` 缓存目录 |
  | `%LOCALAPPDATA%\agent-voice-input\cache\` *（Windows / WSL 2）* | 编译后的 `win_shim` 缓存目录 |

<details>
<summary>国内网络安装排错（下载 <code>uv</code>、Python 或 PyPI 较慢/超时时）</summary>

`install.sh` 与 `uv` 默认直连官方源，**绝不默认替用户切换第三方镜像**。如在国内网络下遇到下载阻塞，可按需选择：

1. **终端走 HTTP 代理**（安装前先导出）：
   ```bash
   export HTTPS_PROXY="http://127.0.0.1:<port>"
   ```
2. **或按需为 `uv` 指定镜像环境变量**（`UV_DEFAULT_INDEX` 控制 PyPI 源，`UV_PYTHON_INSTALL_MIRROR` 控制 Python 下载源）：
   ```bash
   UV_DEFAULT_INDEX="https://<your-pypi-mirror>/simple" \
   UV_PYTHON_INSTALL_MIRROR="https://<your-python-mirror>" \
   uv tool install --upgrade --python '>=3.10' agent-voice-input
   ```

</details>

### 高频排错 FAQ

- **为什么不推荐直接裸跑 `pip install agent-voice-input`？**  
  macOS Homebrew Python 与较新 Debian/Ubuntu 系统 Python 默认启用 **PEP 668（`externally-managed-environment`）**，在系统环境裸跑 `pip install` 会报错拦截。请改用 `install.sh` 或 `uv tool install --python '>=3.10' agent-voice-input` 独立安装，或直接克隆仓库软链 `bin/agent-voice-input`（无第三方 Python 运行时依赖）。
- **MacBook 没有右 Ctrl 键怎么办？**  
  无论是否运行过 `init`，MacBook 内置键盘均自动默认 `key = "RCommand"`（右 Command），台式 Mac（Mac mini 等）与 Windows/WSL2 默认 `key = "RControl"`。避坑提示：`ROption` 撞豆包输入法，`Fn` 撞 macOS 系统 🌐 键（如要用 `Fn` 需在 系统设置 → 键盘 将「按下 🌐 键时」设为**不执行任何操作**），`RShift` 撞第三方中文输入法单按切中英文。随时可在 `config.toml` 修改 `[hotkey]` 后 `agent-voice-input restart`，并用 `agent-voice-input key-test` 确认键码。
- **为什么通过 SSH 在 macOS 上启动/重启守护进程会被拦截或录不到声音？**  
  macOS 的麦克风 TCC 权限归属责任图形进程，经 `sshd`（或 `launchd`）拉起的守护进程会被系统静默喂全 0 静音帧。因此当系统探针回报 `has_graphic_session=false` 时，冷启动 `start` 与 `restart` 会主动拦截（`restart` 不会先杀掉本机正在运行的健康服务）。请新开一个**非 `tmux` 的本机图形终端窗口**（如 Ghostty、iTerm2 或 `Terminal.app`）执行 `agent-voice-input start` / `restart`。
- **`doctor --ping` 里一阶段语音正常、仅二阶段精修失败，还能先用吗？**  
  可以。`doctor --ping` 仍会严格返回非零退出码并在 `Next:` 分流提示旁路：若是鉴权或额度问题，可直接运行 `agent-voice-input start`，精修失败时会自动回退并按正常规则粘贴/复制识别原稿；若是网络超时，可先用 `agent-voice-input once --duration 4 --dry-run --refiner off` 验证，或暂设 `refiner.provider = "off"` 避免每句等待超时。
- **为什么 WSL2 下无法自动粘贴到 Windows 管理员窗口？**  
  Windows UIPI 机制限制非提权 `win_shim` 向管理员窗口发送模拟粘贴按键；此时精修结果已安全留存在剪贴板，手动按 `Ctrl+V` 即可。
- **后台守护进程怎么走代理？**  
  在终端导出 `HTTPS_PROXY`（配 `NO_PROXY=127.0.0.1,localhost`）或写入 `~/.agent-voice-input/.env`（系统环境变量优先），再执行 `agent-voice-input restart`。因纯标准库 HTTP 客户端仅支持 `http://` 代理，若代理客户端仅设了 `ALL_PROXY=socks5://...`，请同时设置其 HTTP 混合端口（`HTTPS_PROXY=http://127.0.0.1:<port>`），并用 `agent-voice-input doctor --ping` 验证。
- **为什么默认只粘贴不自动按回车？**  
  终端与 SSH 下误听命令直接回车风险太高，粘贴后便于扫一眼确认；处理期间若焦点切走，结果自动退回剪贴板，绝不强贴错窗。
