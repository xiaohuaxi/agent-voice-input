# 产品演进路线图（ROADMAP）

> **当前已发布基线**：`v0.30.2`（2026-12-26；历史问题举一反三系统加固：消除 8 处 `O(N²)` 正则回溯并完成五端 `[@host]` 标签线性化；补齐 21 处 `subprocess` 显式 UTF-8 解码防 `LC_ALL=C` 异常；修复 `app_scope` 托管标题剥离、五端 `[0:1]` tmux 前缀路由与 `remote-title-hook.sh` 主机标签对齐；补齐 3 处 Windows 私有原子写与 `replace_file` 重试；为 `deferred_paste` 补齐线程启动失败槽位回滚；将原生 Windows CI 测试矩阵扩至 69 模块并补齐 `POSIX_ONLY_TEST_MODULES` 互补门禁；此前 `v0.30.1`、`v0.30.0`、`v0.29.6`、`v0.29.5`、`v0.29.4`、`v0.29.3`、`v0.29.2`、`v0.29.1`、`v0.29.0`、`v0.28.1`、`v0.28.0`、`v0.27.0`–`v0.27.17` 与 `v0.26.0`–`v0.26.4` 已发布能力详见下方已归档里程碑与 [CHANGELOG.md](CHANGELOG.md)；主干未发布增量归入 [CHANGELOG.md](CHANGELOG.md)；版本号与 PyPI / GitHub Release 实际对外发布严格 1:1 绑定，未发布能力按里程碑组织而不预锁小版本号）
>
> **工程规范与核心架构文档**：[AGENTS.md](AGENTS.md) · [docs/architecture.md](docs/architecture.md) · [docs/architecture/daemon-and-pipeline.md](docs/architecture/daemon-and-pipeline.md) · [docs/architecture/platform-bridges.md](docs/architecture/platform-bridges.md) · [docs/architecture/context-routing.md](docs/architecture/context-routing.md) · [docs/architecture/refiner-and-caching.md](docs/architecture/refiner-and-caching.md) · [docs/architecture/hotwords.md](docs/architecture/hotwords.md)

本文档定义 `agent-voice-input` 的长期架构边界（Non-goals）、自动化验证分级体系，以及按能力里程碑组织的演进路线。

---

## 一、工程设计原则与不做边界

### 1.1 核心准则：重鲁棒性、反过度工程化

项目始终坚持**零第三方 Python 运行时依赖**（仅依赖 Python `>= 3.10` 标准库、宿主机 `ffmpeg` 及三端平台原生桥接）与**规模匹配运行边界**，明确划定以下架构红线：

- **精修输出契约保持纯文本直出，不上 `json_schema` 结构化输出**：
  - 语音精修本质是高保真序列编辑而非结构化抽取。JSON 字符串转义会引入换行/引号/反斜杠失真与额外输出 Token 开销，且在 `/responses`、`:generateContent` 与 `/chat/completions` 多渠道间参数契约不一，亦无法阻止模型在字段内部直接回答用户提问的语义级劫持。
  - 坚持**纯文本输出 + `<asr_draft_to_clean>` / `<task_reminder>` 三明治指令边界**。
- **精修提示词治理：现阶段坚持维护一套统一提示词**：
  - 所有精修渠道与模型共用同一套提示词真身，避免多套提示词漂移带来的维护与回归成本；按单模型分叉专属提示词仅作备选预案，启用前须经维护者明确批准。
- **统一家目录底座与个人热词存储/投影解耦，绝不让未确认的单次精修猜测直写持久化 `hotwords/personal.txt`**：
  - 配置、凭据、个人热词与录音归档统一收敛于 `~/.agent-voice-input/`（受 `AGENT_VOICE_INPUT_HOME` 覆盖，支持 `hotwords/` 目录软链同步与默认全忽略仅放行 `hotwords/` 的 `.gitignore`，仅在应用主目录首次初始化且文件不存在时创建）；个人热词采用扁平单文件 `hotwords/personal.txt`（支持 `!` 置顶与 `<-` 误听别名），与运行期双轨投影（Stage 1 权重分层保行序 + 30% 动态词保底、Stage 2 块 0 按 `!` 置顶 → 带别名 → 文件序选取前 `350 条 / 3,000 字`）解耦。
  - 未经确认的模型猜词一旦误判写入持久化词表，会形成“脏词声学偏置 → 后续识别持续带偏”的自激污染闭环，并挤占豆包 ASR 等窄配额渠道预算（`50 词 / 1,000 字符`）。
  - 坚持通过人工/CLI 确认维护个人词表，并配合确定性标识符提取、工作区源码/文件名兜底与低优先级内置词表覆盖高频术语。
- **桌面 GUI 适配抓大放小，不碰编辑器私有状态库与无障碍 DOM 抓取**：
  - 仅复用前台窗口进程/Bundle ID、窗口标题、macOS `AXDocument` 文档路径、同构明文会话日志及 AGY/Codex 只读会话索引获取上下文与热词。
  - **明确不做**：不读取 VS Code / Cursor 运行期持锁且表结构易变的内部 SQLite（`state.vscdb`），防锁竞争与版本升级断裂；不对桌面版 AI 聊天、IM 或浏览器遍历无障碍（Accessibility / UIAutomation）组件树抓取聊天正文，杜绝界面卡顿、改版脆弱性与隐私风险。
- **跨机 SSH 桥接坚持无状态探针，不在远端部署常驻守护进程或强制预装包**：
  - 跨机语音输入仅在本地宿主机运行守护进程与音频/密钥管线；远端 Linux 主机通过复用 SSH 连接执行轻量无状态只读探针拉取清洗后的上下文，**远端零常驻后台服务、零开放监听端口、零云厂商凭据落盘**。
- **单进程守护、被动旁路监听与默认绝不自动回车**：
  - 在途取消与有界并发精修保持本地单进程守护架构，**不拆独立通信 Worker 子进程**；
  - 双端键盘钩子保持纯被动旁路监听（不吞键、不改写系统事件流），跨端远程桌面让行统一在触发入口静默判定；
  - 无论本地终端、远程 SSH 还是桌面 GUI 应用，**默认只粘贴、绝不自动发送回车（`Enter`）**。

### 1.2 自动化验证分级：最大化自动闭环 + 薄人工真机卡点

1. **第一级：自动闭环门禁（主力签收基线）**
   - **离线单元测试套件**：`PYTHONPATH=src python3 -W error::ResourceWarning -m unittest discover -s tests -v`（全程离线可重入，覆盖协议解析、并发保序、在途取消、窗口/SSH 路由与剪贴板恢复状态机）。
   - **原生 Shim 离线自检**：macOS `mac_shim --self-check` 与 Windows `win_shim.ps1 -Mode self-check`，在无声卡、无全局钩子权限的 CI 环境中验证原生编译、按键状态机与粘贴键路由。
   - **隔离全链路自检与时间点回放基准**：通过 `.agents/skills/voice-eval/` 在独立运行目录与隔离 `AGENT_VOICE_INPUT_HOME` 下验证真 ASR、前缀缓存、并发保序落字与 `0600` 隐私脱敏契约；本地归档音频位于 `~/.agent-voice-input/audio/`，回放评测产物严格限定在仓外缓存目录（`${XDG_CACHE_HOME:-~/.cache}/agent-voice-input/eval-runs/`），严禁入库。
2. **第二级：薄人工真机卡点**
   - 仅当改动触及操作系统硬件链路、窗口焦点权限或跨机终端透传体感时，在自动门禁全绿后执行简短真机确认。

---

## 二、能力里程碑路线（Capability Milestones）

### 已发布基线（`已发布 · v0.1.0 – v0.8.0`）

- **双平台原生音频、热键与悬浮胶囊桥接**：Windows + WSL2 常驻 WASAPI 采集与 HiDPI 波形胶囊，macOS 原生 `mac_shim` 修饰键监听、Ghostty / `tmux` 零剪贴板直投及多终端 `Cmd+V` 安全粘贴。
- **共享 `50K` 封口前缀缓存与双模式管线**：两阶段转写+精修与单跳原生多模态音频统一共享 `50K` `<session_reference_log>` 前缀缓存块、自适应 `agent` / `general` 精修指令及全局桌面作用域 + 远程桌面自动让行（详见 [CHANGELOG.md](CHANGELOG.md)）。

---

### 已归档里程碑（`已发布 · v0.26.0`）

以下官方 ChatGPT OAuth 与免二次登录本地 `codex-cli` 订阅精修双通道、统一默认模型 `gpt-6.1-terra`、`general` 模式安全持久化、长尾词表后置召回、桌面/CLI 冷启动先验互通、`restart` 录音避让及全链路可靠性与架构卫生收口已在 `v0.26.0` 完成落地并正式发布：

1. **官方 ChatGPT OAuth（`chatgpt`）+ 本地 `codex-cli` 订阅精修双通道与 `gpt-6.1-terra` 默认升级**：
   - 新增零依赖 `openai_oauth.py`（OAuth 2.0 + PKCE + OIDC RS256 JWKS、`0600` `<app_home>/auth/chatgpt.json`、守护进程单 `stat` 热重载与 14 天空闲保活）及 `agent-voice-input auth login|status|logout`；将 `chatgpt`（兼容别名 `codex`）迁移至官方 `https://api.openai.com/v1/responses`，彻底移除旧私有 `chatgpt.com/backend-api/*` 路径与 `~/.codex/auth.json` 读取；
   - 新增免二次登录 `refiner_codex_cli.py`（经本机官方 `codex app-server`、`ephemeral = true` 纯内存线程与事件流 fail-closed 工具拦截），`auto` 路由按防误扣费顺序（显式提示 → 官方 `chatgpt` OAuth → `codex-cli` → 付费 API Key → `off`）统一经单次探测入口 `resolve_pipeline_snapshot` 裁决，并同步运行时持续性故障/恢复状态与 `30s` 预热冷却；将 `chatgpt`、`codex-cli` 与 `openai` 默认 Stage 2 精修模型统一升级为 `gpt-6.1-terra`（`effort = "low"`，保留显式 `gpt-6-luna` 支持）。
2. **`general` 模式跨重启个人口述历史持久化、长尾词表后置召回与精确目录冷启动先验互通**：
   - 新增 `general_history_store.py` 与 `[refiner.general_history] persist = "always" | "on_exit" | "off"`（默认 `"always"`），按接收方 SHA-256 指纹与 `scope` 原子落盘至 `<app_home>/general/history.json`（`0600`、`8 MiB` 上限、全模式入桶前 `redact_secrets` 整条拦截、OAuth 切号原子隔离清空）；
   - 为超 Stage 2 Block 0 预算（`350 条 / 3,000 字`）的大词库新增亚毫秒级草稿后置召回（`<= 16 条 / 500 字` 独立尾块，不破前缀缓存）；打通 Antigravity 2.0 桌面版与全部本地 CLI 同精确目录双向冷启动先验互通及 Claude Desktop Cowork 纯单本地目录正向借用；将百炼 Stage 1 热词切为换行隔离格式并在 `diagnose` 透出 `RECITATION_RESCUED`。
3. **`restart` 录音/在途避让、16 字段归档与 `10 MB` `diag.jsonl` 溯源及路由锁/并发加固**：
   - 为 `agent-voice-input restart` 增加前置 `status` IPC 门控（录音中拒停、在途处理最多等待 `10s`、`--force` 覆盖与换 PID 保护）；`transcripts/YYYY-MM.jsonl`（14 → 16 字段）、`diag.jsonl`（上限扩至 `10 MB` 逆序分块读取）、`diagnose` 与 `daemon.log` 补齐 `version` / `build_id` 溯源；
   - 闭合 SSH 远端 `_inspect_remote_agy_lock` 锁校验、本地普通 TTY / Darwin `tmux` 全局锁回退与 6–7 位短标签全路径歧义，收紧 macOS 多实例终端 `frontmost` 与双采样 `tmux` 漂移护栏。
4. **零依赖基础件 `py-zerokit 0.2.0` 接入与代码库卫生治理**：
   - 按模块 vendoring 引入 `py-zerokit 0.2.0`（`toml`/`_tomli`、`atomic_io`、`file_lock`）替代自研 TOML 与分散原子写/文件锁样板；清理生产代码测试兼容壳、折叠 `RegistryVerdict`、瘦身 `daemon.py` 捕获编排与 `AGENTS.md` 字节预算，并完成全仓测试套件硬编码 `time.sleep` 事件同步化治理。

---

### 已归档里程碑（`已发布 · v0.18.3`）

以下 14 字段转录归档扩展、开箱安装与文档分层、百炼热词保守回调、热词维护 Skill、macOS `mac_shim` `180s` 冷编译放宽及双平台安装脚本 CI 实测已在 `v0.18.3` 完成落地并正式发布：

1. **14 字段转录归档与 `doctor` 占位符自洽**：月度纯转录归档新增 `"agent"` 与 `"agent_session_id"`（向后兼容 14 字段，仅在 `agent` 模式绑定具体会话时记录）；修复 `doctor` `[pipeline]` 对 `.env` 模板占位符与过期 Codex 回退场景的摘要自洽。
2. **极薄 `install.sh`、双语文档分层与多环境 CI 实测**：新增零 `sudo`、零 rc 修改且按发行版适配 `ffmpeg` 提示的 POSIX `install.sh`，并在 CI 新增多版本原生 Runner（`ubuntu-22.04` / `ubuntu-24.04` / `macos-15` / `macos-26`）与精简容器（无系统 Python 的 `debian:bookworm-slim` + `fedora:latest`）实测矩阵；瘦身双语 README 并将选型与使用手册分层至 `docs/`，将 macOS `mac_shim` 首次冷编译超时由 `60s` 放宽至 `180s`（对齐 WSL2），同时在 `MANIFEST.in` 与发版门禁中排除 `docs/benchmarks/`。
3. **百炼 Stage 1 热词回调与 `manage-hotwords` 仓库 Skill**：将百炼 `qwen3-asr-flash` Stage 1 热词上限保守回调至 `150 词 / 1,800 字`（总预算 `3,800` 字）防高词数复述幻觉；新增 `.agents/skills/manage-hotwords/` 项目 Skill 支撑个人热词表梳理、校验与增量维护。

---

### 已归档里程碑（`已发布 · v0.18.1`）

以下实测驱动的默认模型与热词预算收口、Stage 2 分层保序投影与初始开发者热词、停录先切 HUD 反馈及开箱防呆优化已在 `v0.18.1` 完成落地并正式发布：

1. **实测驱动的 ASR / Refiner 默认值与热词配额收口**：
   - 将 OpenRouter 默认 Stage 1 ASR 升级为 `microsoft/mai-transcribe-2`（约 `$0.10/小时`，支持原生 `keyterms` 50 词热词）；将 `REFINER_AUTO_PRIORITY` 调整为 `openrouter -> deepseek -> dashscope -> ...`（`openai`/`gemini` 仍保留在 `dashscope` 之后，防静默消耗老用户全局 Shell Key）并为 `openrouter` 默认开启 `effort = "low"`；
   - 将百炼 `qwen3-asr-flash` Stage 1 热词上限放宽至 `250 词 / 2,800 字`（同步放宽 `_compose_context_text` 总预算至 `5,800` 字保底前缀不截尾且保持对话尾段独立 `2,000` 字上限），豆包 Stage 1 字符上限放宽至 `1,000 字`。
2. **Stage 2 分层保序热词投影与 `init` 初始开发者热词**：
   - Stage 2 / 单跳 `<vocabulary_hints>` 改为按优先级分层（`!` 置顶 → 带有效 `<-` 别名 → 普通词，各层内保持原文件从上到下顺序）选取并渲染前 `200 条 / 3,000 字`，消除底部 A 开头英文词挤掉顶部中文与 Z 开头词的问题；
   - 首次 `init` 新建 `hotwords/personal.txt` 时写入 18 个常见 AI/Agent/开发者初始词（可见可自由删改，`init --force` 绝不覆盖，同时照顾 `agent` 与 `general` 双模式）。
3. **停录即时 HUD 切换、开箱防呆与双语文档重构**：
   - 停录前先将 HUD 切至 `"recognizing"`（或下一活跃阶段）消除 `tail_drain` 体感延迟；
   - `bin/agent-voice-input` 新增 Python `>= 3.10` 守卫，`doctor`/`status`/`start` 补齐 `.env` 模板占位符检测、缺 Key 明确标 `FAIL`、macOS SSH 授权终端提示、WSL2 WASAPI `no_default` 与陈旧 `WSL_INTEROP` 诊断及 `config.toml` 损坏恢复指引；重构双语 README（平铺 PyPI 与零依赖直跑安装、补齐模型选型指南与 PEP 668 说明）。

---

### 已归档里程碑（`已发布 · v0.18.0`）

以下统一本地归档与短 ID 贯通、启动轻量预检与模型级探活、精修回退 HUD 提示、CLI 人类可读默认输出及全链路可靠性与发版门禁加固已在 `v0.18.0` 完成落地并正式发布：

1. **统一 `[archive]` 本地归档与 1:1 短 ID 贯通（`diag.jsonl` 彻底去遥测）**：
   - 将原音频归档与新建本地转录归档统一收归 `[archive]`（默认全关：`save_transcripts = false`、`save_audio = false`、`audio_max_count = 1000` 且 `0` 不淘汰）；
   - `transcripts/YYYY-MM.jsonl` 按月追加 12 字段纯转录语料（经凭据脱敏、绝不写入会话上下文、热词或凭据），`audio/<id>.mp3` 存档原音，与重命名后的本地诊断日志 `diag.jsonl` 通过短 ID（`YYYYMMDD-HHMMSS-<4hex>`）1:1 贯通且统一使用本地时区 ISO-8601 时间戳；`status`/`doctor`/`start` 新增 `Archive:` 状态摘要。
2. **启动轻量预检、`doctor --ping` 模型级核验与精修回退 HUD 提示**：
   - `start` 冷启动新增非阻塞同步轻量预检，升级 `doctor --ping` 校验目标模型可用性（规避专用 STT 与分页列表误报）；
   - Stage 2 精修失败回退 ASR 草稿时在 macOS / Windows 弹出双语非打断警告 HUD（区分鉴权、额度、模型、超时与通用异常）；`status`/`toggle`/`cancel` 默认输出人类可读摘要（`--json` 保留机器解析），并反映守护进程实时 `--hotkey` 覆写。
3. **MacBook 免 `init` 默认 `RCommand`、配置契约定稿与全链路加固**：
   - 无 `config.toml`（或未显式指定 `hotkey.key`）时，MacBook 内置键盘运行期自动默认 `RCommand`（台式 Mac 与 Windows/WSL2 保持 `RControl`）；
   - 定稿 `asr.doubao_resource_id`、`refiner.session_max_turns`、`refiner.extra_instructions`（替代 `prompt`）、移除 `effort = "auto"` 并落实全模型上下限夹紧、兼容 `ui.language` BCP 47 标签、移除 `only_in_terminals` / `winmm`；
   - `init --force` 保护 `.env`、`integrate` 精准钩子操作与自动升级包装软链、修复 macOS SSH 全 0 帧与 `stop` 卡死 `SIGTERM` 升级及 `expected_pid` 防换代误杀、补齐 HTTP 16 MiB 上限 / 转码超时保底 WAV / socket 长度预检 / WSL2 ASCII 路径解码与 `scripts/check_package.py` 三端发版前门禁。

---

### 已归档里程碑（`已发布 · v0.17.0`）

以下统一家目录与个人热词重构、静音自适应裁剪、多渠道缓存优化及 OOBE 体验打磨已在 `v0.17.0` 完成落地并正式发布：

1. **统一 `~/.agent-voice-input/` 家目录与扁平个人热词解耦**：
   - 配置（`config.toml`）、凭据（`.env`）、个人热词（`hotwords/personal.txt`）与归档音频（`v0.18.0` 已统一收口至 `audio/` 与 `transcripts/`）统一收敛于 `~/.agent-voice-input/`（受 `AGENT_VOICE_INPUT_HOME` 覆盖），原生支持 `hotwords/` 或整目录同 UID 软链与默认全忽略仅放行 `hotwords/` 的 `.gitignore`；
   - 个人热词采用扁平单文件（支持 `!` 置顶、`<-` 误听别名、目录 fd `flock` 互斥写），与双轨运行期投影解耦（Stage 1 保持优先级行序 + `agent` 模式 30% 动态词保底、DashScope 扩至 `150 词 / 1,800 字`、OpenAI `gpt-transcribe` 原生 `keywords[]`；Stage 2 块 0 `<vocabulary_hints>` 确定性排序保前缀缓存并扩至 `200 条 / 3,000 字`），同时移除非 Agent App 穷举与 `<target_app_hint>`。
2. **Pre-ASR 长静音自适应压缩（`[audio].silence_trim`）**：
   - 在 `process_wav` 归一化前纯标准库压缩长思考停顿与首尾冗余静音（默认 `balanced`，10 ms 线性淡入淡出，短句与 `retry` 旁路，音频归档保留原音），并在本地诊断日志与 `diagnose` 中汇报裁剪时长与切点数。
3. **多渠道精修缓存修复、无限 `AgyRefiner` 轮次与 OOBE 打磨**：
   - 官方 OpenAI 默认走无状态 `/responses`、原生 Gemini 落地 3-turn 缓存布局、OpenRouter `google/*` 跳过 `< 50K` 单块显式断点、解除 `AgyRefiner` 默认单线程轮次上限；
   - 修复 PyPI 绝对链接、HUD 剪贴板回退提示、`.env` 代理配置生效与 `doctor` SOCKS5 诊断，并将 WSL2 `win_shim` 冷编译超时放宽至 `180s`。

---

### 已归档里程碑（`已发布 · v0.16.0`）

以下一键安全集成命令、开箱与 CLI UX 升级、`AgyRefiner` 预热与增量续接提速及 Stage 3A 平台录音生命周期复评结案已在 `v0.16.0` 完成落地并正式发布：

1. **官方一键安全集成（`agent-voice-input integrate`）与开箱体验升级**：
   - 新增 `agent-voice-input integrate`（`--status`/`--dry-run`/`--cli`/`--uninstall`/`--json`），覆盖 Claude Code、Codex 与 Antigravity（`agy`），支持 dotfiles 软链写回真身、`~/.cache` 隔离备份、Codex TOML 保注释修补与卸载安全内联命令；
   - 升级环境感知非交互 `init`（MacBook 自动 `ROption`、台式 Mac 保持 `RControl`，支持 `--asr`/`--refiner`/`--hotkey` 与已配 Key/Codex 摘要）、修复 `doctor` 漏检 Codex `[tui].terminal_title` 与 `CODEX_HOME` 一致性并补齐 `--json` `hooks`/`[keys]`/`Next:`、将 `start`/`restart`/`stop`/`init` 重排为 10 列对齐短标签块与两行对齐 `integrate` 兜底提示；后置 `ASR_AUTO_PRIORITY` 中 `openrouter` 并将 OpenRouter 默认精修模型升至 `google/gemini-3.8-flash`；双语 README 首屏改版 60 秒路径并新增 `docs/agent-setup.md`。
2. **`AgyRefiner` 预热、增量续接与零正文思考观测**：
   - 将 `agy acp` 常驻 worker 空闲 TTL 放宽至 `60m`，新增基于纯只读 `session/list` 的无副作用异步预热（录音与 ASR 双触发），支持同会话末尾活跃块追加增长及跨 `50K` 封口续接复用同一 `conversation_id`，并补充 `agent_thought_chunk` 零正文纯计数观测。
3. **Stage 3A 平台录音生命周期复评结案与 WSL 护栏**：
   - 补齐双端状态不变量与锁序文档，为 `WslPlatform.stop_recording()` 增加 `_expected_gen` 错代保护与 `cancel_recording()` 强杀前 writer 归属复核，完成 Stage 3A 架构复评结案。

---

### 已归档里程碑（`已发布 · v0.15.0`）

以下 Claude 桌面版（macOS）本地会话绑定、剪贴板单所有权语音优先与防阻塞重构、桥接单写入/录音所有权收口以及核心模块与原生 Shim 多文件拆分已在 `v0.15.0` 完成落地并正式发布：

1. **Claude 桌面版（Code & Cowork）macOS 本地会话绑定与同窗防串台**：
   - 为 `com.anthropic.claudefordesktop` 落地有界只读 `AXWebArea` 路由与标题探测，同时兼容官方（`Claude`）与 3P（`Claude-3p`）元数据目录、`50K` 增量会话缓存、本地 Cowork 目录解析及落字前同窗线程复核；云端 Chat 继续严格隔离在 `general + ai_chat` 模式。
2. **单所有权语音优先剪贴板与 macOS 慢速粘贴板/无障碍解耦**：
   - 将双端剪贴板写入收口为原生桥接单一所有权，在瞬态冲突或超时下优先保障语音落字而非回滚旧剪贴板，并将焦点漂移或按住修饰键时的剪贴板回退 HUD 提示统一延长至 `5s`；
   - 将 macOS 粘贴板快照捕获隔离进可终止单槽位 worker 并将慢速无障碍探测解耦出热路径，彻底消除 Windows App / RDP 60s 剪贴板 Promise 对 HUD、热键与口述投递的卡顿阻塞。
3. **桥接单写入通道、录音所有权统一与零依赖多文件模块化**：
   - 将原生桥接 stdin 收敛为单写入通道、实现无锁非阻塞 HUD 派发并统一 macOS / WSL2 平台录音所有权，修复 WSL 停录/取消写超时状态恢复、提前释放槽位、控制套接字保序与管道关闭竞态；
   - 将守护进程拆分为聚焦模块（`control_ipc.py`、`daemon_pipeline.py`），并将单体原生桥接拆分为多文件源码（`mac_shim/*.swift`、`win_shim/*.cs`），同步打包元数据并保持零新增运行时依赖。

---

### 已归档里程碑（`已发布 · v0.14.0`）

以下 DeepSeek 一等官方 ASR、主流 AI 桌面端（Antigravity 2.0 / ChatGPT & Codex 统一桌面端）深度上下文绑定、性能与桥接防串台加固及双端对称回归验收体系已在 `v0.14.0` 完成落地并正式发布：

1. **DeepSeek 一等官方 ASR 与零推理延迟精修调优**：
   - 新增内置 `asr.provider = "deepseek"`（`POST https://api.deepseek.com/v1/tools/asr`，默认 `deepseek-asr`，支持 21 语言自动识别并纳入 `asr.provider = "auto"`），仅需一把 `DEEPSEEK_API_KEY` 即可零配置完成两段式口述（`deepseek-asr` + `deepseek-flash`），并统一自定义 `base_url` 与本地诊断日志字段契约；
   - 在二阶段精修系统提示词、`<task_reminder>` 及 `agy` 隔离规则中显式增加零反复推敲指令，降低精修输出延迟；在本地 `SessionTracker` 与 SSH `_remote_probe.py` 中共用字节级快速预过滤，跳过 Claude Code `2.1.330` 巨型非对话 JSONL 记录。
2. **Antigravity 2.0 与 ChatGPT / Codex 统一桌面端上下文绑定及同窗防串台**：
   - 支持 Antigravity 2.0 独立桌面版只读 `conversation_summaries.db` 精确/截断前缀标题匹配、工作区 URI 解析（含 WSL `vscode-remote://wsl+...`）、`annotations/*.pbtxt` 前台排序与 `brain/` `50K` 增量缓存，并兼容旧版 VS Code Fork；
   - 支持 ChatGPT / Codex 统一桌面端（`com.openai.codex` / `ChatGPT.exe` / `Codex.exe`）识别与只读 `~/.codex/sqlite/codex.db` + `~/.codex/sessions/*.jsonl` 绑定：本地仓库任务自动升格为 `agent` 模式并挂载项目热词与增量缓存，云端聊天严守 `general + ai_chat` 零串台，并在双端落字前复核同窗活跃会话防切换串台。
3. **双端桥接性能、兼容性透明矩阵与自动化真机回归体系**：
   - `mac_shim.swift` 将 CoreAudio 与无障碍查询卸载到后台串行队列、单屏 HUD 跳过 AX IPC 并引入剪贴板快照/投递截止预算；对齐 `platform_macos.py` 与 `platform_wsl.py` 修饰键与焦点守卫，并更新 `doctor` 支持 `~/.gemini/config/hooks.json` 与 dotfiles 软链；
   - 在双语 `README` 中新增 `✅` / `🧪` / `⚪` 兼容性与真机验证状态矩阵，明晰原生 Linux 边界、macOS/WSL2 `tmux` 投递差异及 IDE 内置终端边界；
   - 落地非阻塞 `control.sock` `probe_route` 与隔离的 `selftest_wav`，并在 `.agents/skills/voice-eval/` 中交付对称双端回归套件 `scripts/regress_matrix.py`（三层无头路由矩阵、守护进程健康探活与本机 CLI/DB 只读抽检）及桌面 GUI 端到端回归验收清单。

---

### 已归档里程碑（`已发布 · v0.13.0`）

以下默认模型升级、首屏开箱体验优化、并发与防串台深度加固及跨组件离线 E2E 能力已在 `v0.13.0` 完成落地并正式发布：

1. **主流默认模型升级与渠道连接池统一**：
   - OpenAI 默认升级为 `gpt-transcribe`（ASR）与 `gpt-6-luna`（Refiner），Gemini 公开 API 默认升级为 `gemini-3.7-flash`（AGY 订阅精修保持 `gemini-3.8-flash`），并将常驻 `agy acp` worker 空闲回收 TTL 由 `3` 分钟延至 `15` 分钟；
   - Codex / OpenAI Responses 代理连接池统一复用 `http_transport.py`（新增 `NO_PROXY` 的 `*.domain` 通配与不支持 scheme 的可读修复引导），并阻断单跳音频 `content_filter`/`safety` 截断及为 `gemini-flash-latest` 显式设置 `thinkingLevel="low"`。
2. **双端 HUD 视觉、内置热词与公开用户开箱闭环**：
   - 精修双端连发 HUD 玻璃态 `+1`/`+2` 队列小胶囊，扩充 76 词程序员 / Agent / 模型默认内置热词；
   - 完成双语 README 首屏改版与无作者服务器/零中转隐私声明，补齐 `SECURITY.md` 与 `.github/ISSUE_TEMPLATE/`，并修复热键名白名单校验、WSL 冷编译超时与 WSLg 无麦体检、全注释 `config.example.env`、`doctor` AGY hook 检测与 `start` 缺 Key/`ffmpeg` 提示。
3. **跨窗口防串台、并发竞态与 3 套离线跨组件 E2E 门禁**：
   - 补齐 Ghostty 同 surface 切换 `tmux` pane 防串台（0ms 并发起点采样 + 空窗口安全降级）、Windows Terminal 带标记标签页切普通 shell 拦截与双端 13 组标题标记对齐；
   - 加固 WSL `rec_gen` discard-stop 与原生 `StopRecording` 错代保护、macOS PTT 崩溃 EOF 先停麦不泄线程、取消录音撞 `stop`/`restart` 恰好暂存一次及 SSH 远端预取/缓存单调代号防倒退，并新增 3 套离线跨组件 E2E 场景测试。

---

### 已归档里程碑（`已发布 · v0.12.0`）

以下本地 `agy` 订阅精修、代理连接池复用、录音投递可靠性与全平台 CI 加固能力已在 `v0.12.0` 完成落地并正式发布：

1. **显式 `refiner.provider = "agy"` 本地订阅精修渠道**：
   - 支持显式配置复用本机 Antigravity CLI（常驻、空闲自动回收的单 `agy acp` worker）执行无工具纯文本隔离精修与跨轮增量续接（不参与 `auto` 自动选路），并在 `SessionTracker` 中排除精修自身会话防上下文自污染；同步收紧精修提示词防多余注释改写。
2. **HTTP/HTTPS 代理 Keep-Alive 连接池复用**：
   - 在 `http_transport.py` 中实现 `CONNECT` HTTP/1.1 隧道复用与单层 TLS 代理连接池，剥离并脱敏调用方 `Proxy-Authorization`，对不安全/畸形代理配置 fail-closed，大幅降低跨境及代理链路单次往返耗时。
3. **录音/投递可靠性与跨平台细节加固**：
   - 补齐多块 ASR 静默丢块保护、Windows `rec_stop` 竞态防阻塞、`failed/` 24h TTL 主动清理、`hotwords.txt` 异常编码优雅降级与统一 4 态 HUD/本地诊断日志契约；
   - 新增 macOS 多屏聚焦窗口 HUD 锚定、非中文内建热词语言过滤、Eternal Terminal（`et`）远端识别、`DOUBAO_SPEECH_API_KEY` 统一单头凭据、豆包极速优先回退链与异步轮询退避优化及 POSIX `LC_ALL=C` 严格 ASCII locale 兼容；
   - CI 矩阵扩展至 Python 3.10–3.14、三端 clean wheel 冒烟与真实 `sshd`/多进程 daemon 环回 E2E。

---

### 已归档里程碑（`已发布 · v0.11.0`）

以下三项上下文冷启动、热词管理与跨周长稳自愈能力已在 `v0.11.0` 完成落地并正式发布：

1. **Agent Session 冷启动回退（`[refiner].cold_start_fallback`）**：
   - 新增 `"auto"` / `"hotwords"` / `"off"` 三层冷启动回退链路：Layer 0 在远程防串台门控下安全复用 `win.cwd` 工作区上下文，Layer 1 按同 `cwd` 跨 CLI 提取历史会话热词，Layer 2 注入可随当前对话自然驱逐的 `<=25K` 冻结前缀块 `<prior_session_reference>`；
   - 同步补齐 SSH `_remote_probe.py` 单 RTT 远端冷启动对齐、macOS `/var -> /private/var` 软链 Claude 项目目录匹配，以及 `diagnose` 的脱敏 `ctx_fallback` 字段观测。
2. **一等热词管理（`agent-voice-input hotwords`）**：
   - 新增独立模块 `hotwords.py` 与 `hotwords list|add|remove [--scope global|chat|coding]` 子命令，支持 `[global]`/`[chat]`/`[coding]` 分段 `hotwords.txt`（保留 BOM/CRLF 与注释，经 `flock` + `0600` 原子写回），运行期免重启实时热加载；
   - 落地四级优先级合并与跨 Doubao / Whisper / DashScope / Gemini / OpenRouter 的统一预算裁剪（`budget_hotwords_for_provider`）及配额可视化。
3. **跨周休眠 / 切网长稳自愈**：
   - 强化连接与解析自愈：`_KeepAlivePool` 双时钟休眠/漂移逐出、`0ms` 过期探测、代理零 DNS 直连与可取消 `_BoundedDnsResolver`；
   - 强化双端唤醒与长跑稳定性：Windows `PowerBroadcastWindow`（`WM_POWERBROADCAST`）钩子原子重挂、macOS `didWakeNotification` 唤醒恢复与 PTT 安全收尾、O(1) 五元组 `verified_stat` 会话短路与 64 项有界 ETag LRU 缓存，以及 `2 MiB` `daemon.log` 原子轮转（`daemon.log.1`）与 `diagnose` 尾部回退读取。

---

### 已归档里程碑（`已发布 · v0.10.0`）

以下四条日常可用性与操控闭环已在 `v0.10.0` 完成落地与全平台 CI 签收并正式发布：

1. **极简幂等运维与官方诊断闭环**：
   - `start` 幂等启动并在运行期代码/版本漂移时明确提示，`restart` 无条件重建进程，`status` 区分 `stopped` / `unresponsive` / `error` 并展示当前生效管线与历史记录；全量子命令补齐 `--help`；
   - 新增官方 `agent-voice-input diagnose [--last N] [--json]` 只读诊断与豆包 ASR 1.0 `--ping` 连通性探活。
2. **零误扣费透明 `auto` 与跨阶段渠道别名**：
   - 统一 Codex 订阅登录与 API Key 认证模式判定及基础 URL 净化，`refiner.provider = "auto"` 仅复用已确认的本机 ChatGPT 订阅态、杜绝意外 API 扣费；
   - 支持跨阶段渠道别名（`doubao` ↔ `volcengine`/`volc`/`ark`、`bailian` → `dashscope`）无缝互认。
3. **三段式即时取消热键状态机与连发 HUD 自检**：
   - `tap_toggle` 升级为三段式实时状态机（`<= 500ms` 短按、`500–800ms` 犹豫死区、满 `800ms` 不等松手即时触发 `hold_cancel` 且吞掉后续松手），解除 `only_inflight=True` 实现当前录音与在途处理分层取消，按住 `250ms` 起原地轻提示，并平滑兼容旧 `tap_max_ms` 配置；双端补齐 Windows 陈旧 `_otherDown` 自愈与 macOS 定时组合键复查；
   - 三端同步微调录音文案（`"按右 Ctrl 结束"` / `"松开右 Ctrl 结束"` 及英文版）、新增连发后台在途角标 `+1`/`+2`，并落地 Windows（216 组）与 macOS Retina 双语离屏像素布局自检及 `e2e_system.py`（`C7`）接入。
4. **全平台 CI 零静默跳过与评测缓存隔离**：
   - GitHub Actions 全平台 runner 安装 `ffmpeg`/`tmux` 并禁止 CI 静默跳过单测；`eval_recordings.py` 隔离每槽位 ASR 缓存键并修复 `--manifest-from` 分母统计。

---

### 已归档里程碑（`已发布 · v0.9.0 – v0.9.1`）

以下核心能力与架构收敛已在 `v0.9.0`（及 `v0.9.1` 模块解耦、Windows `warp` 终端路由、100 MiB 剪贴板快照上限、WASAPI 零帧提示与架构/微秒并发/分层覆盖率门禁加固）完成发布：

1. **低延迟操控韧性与双端桥接 / 剪贴板自愈**：
   - 支持 `agent-voice-input cancel [--seq N]` 与长按热键即时中断在途识别/精修（`CancelToken` + `shutdown(SHUT_RDWR)` 唤醒阻塞连接，已过门控语音自动 `0600` 暂存 `failed/` 供 `retry` 恢复）；
   - Stage 1 保持串行防限流、Stage 2 无状态精修并发重叠，严格按 `seq_id` 先后保序上屏；
   - `win_shim.ps1` 编译 DLL 磁盘缓存（按 SHA-256 索引）消除冷启动抖动并支持辅助进程异常自愈；Windows 与 macOS 实现单槽位防连发竞态的多格式图文剪贴板备份还原，并对密码管理器敏感项到期清空而不重发。
2. **全桌面 GUI 场景感知与非 Git 目录支持**：
   - 主流桌面 IDE（VS Code、Cursor、Windsurf、Antigravity IDE、Zed、JetBrains、Xcode、Sublime Text）非递归定位本地工作区（含 WSL2 `/mnt/` 零慢盘 I/O 保护），硬隔离后台终端会话；桌面版 Antigravity IDE 通过三层路径证据绑定该工作区最新活跃的 `brain/<cid>` 主会话；
   - 跨本地 CLI、桌面 IDE 与远端目录统一支持**非 Git 普通文件夹**有界浅层文件名扫描兜底（严格排除 `~`、`/`、`/tmp` 等隐私根目录），并为桌面 AI 聊天与 IM 应用注入轻量 `<target_app_hint>` 场景微调。
3. **零门槛开箱、运行期自愈与三平台 CI 门禁**：
   - 默认 `refiner.provider = "auto"`（优先复用本地 `codex` 登录并支持公开轻量模型自动回退，继而按序匹配 API Key 或优雅旁路 Stage 2），新增一等公民 `deepseek`（`deepseek-flash`）渠道；
   - 提供 `agent-voice-input init [--force]` 与升级版 `doctor [--ping] [--remote] [--json]`（含可读修复建议与 5s 连通性探活），`retry` 自动粘贴免重复输出 `stdout`（配 `--print`）；
   - 引入持久化 `0600` `daemon.lock`（`O_CLOEXEC` `flock`）单实例互斥、过期死进程 `sessions/*.json` 节流清理、长静音稀疏叹气/敲击抗幻觉滑窗门控，以及 GitHub Actions `windows-latest` 无头 `win_shim` CI 自检。
4. **SSH 远端 Linux 零安装跨机上下文感知**：
   - **Phase 0 四路远程防串台硬否决**：零配置阻断本地后台会话误串入专用 SSH 客户端、远端窗口标题、前台 `ssh` 终端或 Remote-SSH IDE（含 macOS `iTerm2` 零弹窗 TCC 预检）；
   - **白名单无状态只读探针**：配置 `[remote] hosts` 后通过 `ssh -- <target> python3 -` 注入纯标准库探针，支持 ETag 未变短路、正向 `50K` 整块对齐裁剪（与本地增量分块保持逐字节前缀一致，高效复用上游前缀缓存）、热键按下后台异步预取、默认 `400ms` 松键剩余等待预算与主机级熔断器（完整匹配机制见 [docs/architecture/context-routing.md](docs/architecture/context-routing.md)）。

---

### 后续演进里程碑

#### 后续演进方向（`演进中`）

1. **个人词库与本机语料体系演进（基于 `~/.agent-voice-input/` 预留扩展位）**：
   - **项目级热词（`~/.agent-voice-input/hotwords/projects/<slug>.txt`，延后 · 已完成设计评估，暂不实施）**：按“项目 + 个人”生效的可选扩展层，通过文件头 `@match path=` / `@match remote=` 自包含匹配（`path` 优先，支持跨机与跨 SSH）；**安全红线**：绝不自动加载陌生或远端业务仓库内的未授权热词文件（防合法语义 Prompt Injection），团队共享术语表仅支持通过 CLI 显式确认导入。
   - **本机转录语料日志（`~/.agent-voice-input/transcripts/`，已于 `v0.18.0` 正式发布；`16 字段` 与 `diag.jsonl` `10 MB` 溯源已于 `v0.26.0` 正式发布）**：按显式隐私开关 `[archive]`（`save_transcripts` / `save_audio` / `audio_max_count`）落盘 16 字段「ASR 转录草稿 + 精修终稿 + 目标 `agent` / `agent_session_id` + `version` / `build_id`」按月 JSONL 语料并与 `audio/<id>.mp3`、`diag.jsonl` 按短 ID 1:1 贯通（受 `.gitignore` 默认拦截、绝不写入上下文/热词/凭据或 `diag.jsonl`）；`v0.26.0`（`c395958`）进一步为 `transcripts`、`diag.jsonl`、`diagnose` 与 `daemon.log` 就绪日志补齐 `version` / `build_id` 溯源，并将 `diag.jsonl` 轮转上限扩容至 `10 MB`（超限原子截留约 `8 MB` 尾部并支持逆序分块读取）。
   - **离线 Dreaming 自动挖掘与屏蔽表（`~/.agent-voice-input/hotwords-review.json` + `hotwords/suppress.txt`，已于 `v0.20.0` 正式发布）**：严格单写者隔离（不往 `personal.txt` 写频次或时间戳，删除本机 `hotwords-review.json` 不损人工词库）；独立轻量解析 `hotwords/suppress.txt` 避让用户已永久拒收的整词或定向误听别名（运行期零读取开销，产品 `hotwords check` 宽松告警、Skill 维护流严格拦截）；落地双源跨机 Tier 1 / 同机 Tier 2 去重、`user_revert` 反证识别、防既有别名自激、B1 切片与确定性原文硬校验及沉睡词三道护栏（完整机制见 [docs/architecture/hotwords.md](docs/architecture/hotwords.md)）。
   - **300–1,000+ 条大词库长尾草稿后置召回（已于 `v0.26.0` 正式发布）**：超过 Stage 2 Block 0 常驻预算（`350 条 / 3,000 字`）的长尾个人词条，在 Stage 1 ASR 产出草稿后于本机亚毫秒级执行双层精确别名与非精确大小写/形态变体后置召回，按 `16 条 / 500 字` 预算以独立尾块 `<vocabulary_hints read_only="true">` 注入末尾草稿块（兼容 `agent`/`general` 双模式与 `daemon`/`once` 路径、**不动 Block 0、不破前缀缓存**），并已打通全部 4 渠道透传与 `AgyRefiner` `175 KB` 冷热分级降级（完整机制见 [docs/architecture/hotwords.md](docs/architecture/hotwords.md) 与 [docs/architecture/refiner-and-caching.md](docs/architecture/refiner-and-caching.md)）。
   - **配套 AI-native 热词维护 Skill & 预算持续校准**：`.agents/skills/manage-hotwords/` 已升级支持四态提案裁决、单/双端增量复盘、凌晨无人值守 Dreaming 与 6 渠道精确投影 diff；后续基于真人录音回放持续校准强 ASR 配额上限与分桶比例。
   - **百炼 `qwen3-asr-flash` 高词数偶发背词幻觉专项治理**：实机捕捉到百炼 `qwen3-asr-flash` 在 `250 词` + `常用技术术语：A、B、C` 顿号串联下低概率触发“头部命中 → 单调背词吞音”的机理（当前保守维持 Stage 1 上限 `150 词 / 1,800 字`，由 Stage 2 `350 条 + 别名` 兜底长尾）；三层方案进展：① 后置确定性背词熔断 + 0 上下文单次重跑（已于 `v0.19.0` 落地）；② 拆掉顿号改为换行隔离格式 + `\n\n` 段间分隔以切断列举惯性，并补齐 `diagnose` 的 `RECITATION_RESCUED` 标记与摘要计数（已于 `v0.26.0` 正式发布）；③ 待层①②经线上实机稳定观察后，再重新评估是否放宽 `150 词 / 1,800 字` 上限。
2. **本地 CLI 订阅精修与零 Key 单跳音频演进**：
   - `asr.provider = "codex-cli"` 零 API Key 原生音频单跳（`gpt-6.3-astra`，已于 `v0.29.0` 正式发布）：复用本机官方 `codex app-server` 实现 `32 kbps` MP3 内存直传、`180s` 串行切分、`:audio` 线程缓存与双跳↔单跳 `general_history` 双向衔接、含密即弃护栏及 CLI/`--json` 透明订阅额度提示；长期观察项包括：① 单跳 vs 两阶段在未来轻量原生音频模型（如 `terra`/`sol`）开放后的性价比与延迟演化；② 为 `codex-cli` 单跳音频单独配置较紧上下文上限（如 `8K–16K` token）以压低大上下文冷切消耗；③ 运行期多渠道热切（含 `auto` 零 Key 单跳音频与后续 ChatGPT OAuth 登录之间的无重启切换）是否值得引入额外状态机复杂度。
   - `refiner.provider = "claude"`（`规划中`）：待本机 Claude Code 环境就绪后实测落地无工具精修渠道（`agy` 已于 `v0.12.0` 正式发布）。
3. **起录初始静音提醒（防蓝牙耳机未佩戴 / 系统挂空麦静默录空，已于 `v0.23.1` 正式发布，并于 `v0.27.13` 升级为屏幕正中醒目告警与单 toast 防挤掉保护；呼吸/闪烁动效明确裁剪不实施）**：在全平台实时采集路径（FFmpeg `InitialSilenceMonitor` 与 Windows WASAPI `InitialSilenceTracker`）统一按 10 ms 固定子帧跳过前 0.25 s 敲键抖动后执行分层监测——连续 2.0 s 全 0 静音或 5.0 s 低底噪未达有效人声时弹出单槽双语非打断 `initial_silence` 居中琥珀告警（三端静态持续驻留：`autoHideMs = 0` / Linux `expire_ms = 0` + `urgency=2` + `CloseNotification`，无蜂鸣防声学回授；`mic_no_stream` 同步升至居中 `4500ms`），受 `_hud_lock` 单 toast 保护不被后台完成、主槽刷新、延迟粘贴或过期 `mic_no_stream` 挤掉，直至开口累计 0.12 s 有效人声自动收起并永久闩锁（不再干扰后续录音中途停顿）或停录/取消/断连/超时/恢复/关机收起，同时旁路 loopback 与 `*.monitor` 回放源；呼吸/闪烁动效明确裁剪不实施（三端静态持久居中琥珀告警已解决真痛点，跨 AppKit/WinForms 新增动画定时器徒增复杂度与耗电，Linux `gdbus` 亦不支持）。
4. **面向非 Python 技术栈用户的极简安装与开箱演进**：单命令安装脚本已落地（POSIX `install.sh` 于 `v0.18.3`、Windows 零 UAC `install.ps1`/`uninstall.ps1` 于 `v0.27.0` 正式发布，配套 [docs/agent-setup.md](docs/agent-setup.md)）；仅保留 Homebrew tap / Scoop 等额外分发渠道按需评估。
5. **原生 Gemini 单跳定向补测与后续模型持续跟踪**：主力 ASR / 精修组合及百炼热词上限、OpenRouter 默认 ASR 已完成真录音实测收口，后续依托仓外隔离时间点回放基线按需补测原生 Gemini 单跳路径及新一代低延迟模型；**微软 Azure / Speech ASR 调研子项已裁剪关闭**——`v0.27.0` 已通过 OpenRouter 落地 `microsoft/mai-transcribe-2.5`（原生 `1,000` 词 `keyterms`、设为默认首要 ASR），零新增 SDK 与区域鉴权复杂度彻底突破百炼 `150` 词上限，不再单接 Azure Speech。
6. **桌面版全新空会话首轮上下文关联**：在 Antigravity 2.0、Claude Desktop 与 ChatGPT/Codex 统一桌面端中，新建空对话在首句生成标题/会话 ID 前均保守不绑定本地代码仓，宁缺毋滥防跨仓串台；另据实测，Antigravity 2.0 切回 `No Project` 时无障碍 `AXURL` 仍会残留旧项目参数，后续若探索桌面端 0 轮探测须专门防假阳性。
7. **笔记本待机（Sleep / Modern Standby）与休眠（Hibernate）唤醒全链路韧性专项**（`第一期 9 项核心修复已于 v0.29.1 正式发布，P1-4 tap_toggle 唤醒自动停录已于 v0.29.4 正式发布 · 剩余待双端真机合盖长稳验收`）：第一期已于 `v0.29.1` 落地 9 项无争议高 ROI 修复——Windows Modern Standby S0ix `RegisterSuspendResumeNotification` 唤醒注册、钩子重挂失败单次 1.5s 延迟重试与 `WTS_SESSION_UNLOCK` 解锁幂等重挂、`http_transport.py` 唤醒期 DNS（`socket.gaierror`）与 Windows `WSA*` 不可达/超时瞬态重试、`CodexCliRefiner`（含原生音频单跳）与 `AgyRefiner` 双时钟休眠漂移驱逐及 `evict_connections()` 异步后台回收（线程启动失败时回退同步回收，`close()` 按每线程 2s 有界等待收敛）、`OpenAIResponsesRefiner` 过期 OAuth 刷新仅对确认未发 POST 的前置网络故障预算重试（计入 `retries` 且绝不重放已发 POST 或 TLS 证书错误）、桥接重拉耗尽后 30s 空闲慢恢复自愈与停机窗口禁新建/禁重拉（同时允许已提交投递复用在线桥接）、`mac_shim` `didWakeNotification` CoreAudio 单设备与默认设备属性容错、监听校验/有限重查及 `hal_ok=false` 误断防护，以及 `codex-cli` DNS/unreachable 瞬态词元（含 `account/read` 在内的结构化认证/`401`、结构化 `usage_limit`、确定性额度耗尽短语、`413`/超限与 `no_audio_model` 保持优先，且不误判 `503 quota service timeout`）；后续按拍板补齐 `P1-4`——`tap_toggle` 录中遇 `power_resume` 时非阻塞异步向 capture lane 投递带 `expected_seq_id` 的 `drain=False` 自动停录，休眠前有效音频走正常识别精修与切窗剪贴板兜底（无有效语音时沿用既有音频门控与空音反馈、不进入识别与投递，并发 `recorder_lost`/`max_duration` 靠 `expected_seq_id` 零双提交）；剩余待办仅保留双端真机合盖长稳验收。
8. **桌面端后续扩展**：macOS Claude 桌面版 Code / Cowork 本地会话绑定已于 `v0.15.0` 正式发布；macOS **Grok Bot** `com.anysphere.sand` 原生只读会话绑定、增量 replica 缓存与切 Bot 防串台已于 `v0.24.0` 正式发布（v1.15 `.kblob` 持久化支持与未选会话焦点守卫已于 `v0.29.4` 正式发布）；**WSL2 跨系统读取 Windows 宿主机桌面 App 上下文子项已裁剪关闭**（原生 Windows M0–M3 已于 `v0.27.0` 正式发布，Windows 桌面 App 用户可直接使用原生版，无需在 WSL2 冒 `/mnt/c` 9P 慢盘阻塞与跨内核 SQLite 锁争用风险强行桥接）。
9. **Antigravity 2.0 桌面版 ↔ 全部本地 CLI 同精确目录冷启动先验互通（已于 `v0.26.0` 正式发布；侧边栏镜像 CLI 实时同步仍按条件触发保留）**：已在聚合层闭合同精确目录（`rank == 2`）下 Antigravity 2.0 桌面端与全部本地 CLI（Claude Code / Codex / `agy`）历史先验的双向互通，并补齐多工作区（multi-root workspace）单仓防线（非单一明确工作区不借用、不暴露先验）及永久损坏 DB 不毒化整轮合并的容错边界；另注：若后续需要支持在 Antigravity 2.0 桌面端侧边栏直接点开镜像 CLI 会话（`CORTEX_TRAJECTORY_SOURCE_CLI`）的实时会话同步，仍按条件触发保留，届时需另补跨目录直读与并发消歧机制。
10. **Claude Desktop Cowork → 同精确目录本地先验池冷启动正向借用（已于 `v0.26.0` 正式发布；反向 CLI 扫 Cowork 历史按需另议）**：当 Claude Desktop Cowork 显式且唯一绑定单一本地项目目录时，正向借用同精确目录的本地 CLI / Code / AGY 历史先验池作为冷启动上下文（严格限定纯单本地目录，多目录、本地+远端、未解析、畸形、沙箱或 0 目录会话一律禁借），并补齐多账户/沙箱/非本地 URI 消歧与 Stage 2 快照资格及并发降级双门控；反向由本地 CLI 扫描 Cowork 历史按需另议。
11. **原生 Windows 桌面端支持（无需 WSL 2 · M0–M3 已于 `v0.27.0` 正式发布，通过 Windows CI 与真机 Win11 389 单测及守护进程实测）**：
    - **M0–M1（通用口述 + API 与 ChatGPT OAuth 精修 + 零 UAC 安装自启，已于 `v0.27.0` 发布）**：基于纯标准库与复用的 `win_shim` 落地原生 Windows 底座——`WindowsPlatform`（`platform_windows.py`）复用 `WinShimPlatformBase` 经鉴权回环反向 TCP 通信并绑定 `KILL_ON_JOB_CLOSE` Win32 Job Object、回环 TCP 守护控制 IPC、`%LOCALAPPDATA%\agent-voice-input` 私有目录与最小 Win32 属主/受保护 DACL 加固（含独立 `openai_oauth.py` 自包含 Win32 属主校验与固定模板 DACL）、可重开 `daemon.log` 轮转、WSL 2 双桥热键冲突探测、零 UAC `HKCU\...\Run` 开机自启（`install-service` / `uninstall-service` / `service-status`）、零 UAC 纯 7-bit ASCII `install.ps1` / `uninstall.ps1` 及 `windows-latest` 精选离线单测门禁（`scripts/run_windows_ci_tests.py`）。**远期非阻断观察**：① `install-service` / `uninstall-service` 并发写 `HKCU\...\Run` 互斥（**已关闭/不实施**——单用户交互低频手工操作，加跨进程注册表锁违背规模边界）；② 自启脚本当前绑定启动时默认/配置路径，若用户依赖非默认环境变量 `AGENT_VOICE_INPUT_RUNTIME_DIR` 开机自启，后续按需明确绑定契约。
    - **M2（原生 Windows 终端与桌面会话路由 + 第三方 SQLite 零干扰门禁，已于 `v0.27.0` 发布）**：已在原生 Windows 上完成桌面 IDE / Agent 只读会话路由、跨平台路径/URI 归一、Windows Terminal / PowerShell Tier 1 OSC 2（`CONOUT$`）与活体 PID/锁校验注册表路由（配套 `agent-voice-input integrate` PowerShell `$PROFILE` 提示符复位与 CLI 钩子），并闭环全仓「第三方 SQLite 数据库只读低争用核查与硬门禁」（静态 AST + WAL 离线行为门禁，见下文专项跟踪）。
    - **M3（原生 Windows 本地 `codex-cli` / `agy` 订阅精修，已于 `v0.27.0` 发布）**：已正式解锁原生 Windows 下的本地 `codex-cli`（`codex app-server`）与 `agy`（`agy acp`）二阶段订阅精修，支持原生 `.exe` 与 npm `cmd-shim` 安全解包直启 `node.exe <entry.js>`、显式 `.bat`/任意 `.cmd`/UNC/`~other/...` 防 BatBadBut fail-closed 拦截（绝不静默回退 `PATH` 或付费 API）、挂起态 `KILL_ON_JOB_CLOSE` Win32 Job Object 进程树清理、多线程 `StdinPipeWriter` 背压防死锁以及内置工具 fail-closed 拦截（与 POSIX 共用全部零 Fast / 不读 `~/.codex/auth.json` / 禁 `chatgpt.com/backend-api/*` 红线），并彻底清理 M1 过渡期平台门控死分支。
      - **既有非阻断观察（`refiner_agy.py` 工具事件零放行，主干已收口）**：经 `2026-12-19` 本机 `agy 1.6.1` 6 轮隔离实测（零工具事件），已移除原 `_AGY_INTERNAL_TOOLS` 白名单并封堵缺失/空/非字符串 `name`/`title` 匿名 `tool_call`/`tool_call_update` 放行漏口，实现全量无条件零工具 fail-closed。
      - **既有非阻断观察（`refiner_codex_cli.py` item 校验，主干已收口 · `f2384b2`）**：已在 `_codex_find_disallowed_tool_item` 抽离 `_codex_check_item_type`，对 `item/started`、`item/completed` 与 `turn/completed.items` 中的非对象 `params`/`turn`/`item`/`items` 及缺失/空/非字符串 `type` 全面 fail-closed 拦截（保留合法省略/`None`/`[]` 的 `turn/completed.items`）。
12. **原生 Ubuntu / Linux 桌面端支持与后续演进（GNOME MVP 已于 `v0.21.0` 发布；KDE Plasma 5/6 完整支持与 Linux `🔴` 录音通知已于 `v0.22.0` 发布）**：
    - **已发布（Ubuntu / Kubuntu 22.04 / 24.04 LTS，前向兼容 26.04，CLI 优先，纯标准库零第三方依赖）**：支持 PulseAudio / PipeWire-Pulse 采集（`[audio].linux_source` + `.monitor` 拦截 + 蓝牙 `4.0s` 首帧与无锁取消）、GNOME `gsettings` 与 KDE Plasma 5/6 `kglobalaccel` D-Bus + `$XDG_DATA_HOME/kglobalaccel/*.desktop` 全局快捷键自动化（`agent-voice-input hotkey setup|status|remove`、冲突检测与空闲备选键建议、KDE 外部占键拒覆与卸载防孤儿保护、默认 `F9` / `Shift+F9`）与 `_entry.py` 极速 `toggle`/`cancel` 通道、可选 `tmux` 窗格内快捷键（Wayland/X11 通用精确上下文 + `tmux paste-buffer` 定向落字）、X11 窗口路由与 `xclip`/`xdotool` 自动粘贴及剪贴板恢复（含 `kate`/`kdevelop` 编码应用分类）、Wayland 全局快捷键保守 fail-closed + `wl-copy`、`gdbus` 双槽通知 HUD（原生 Linux 录音红点 `🔴`、GNOME/KDE 实时键名缓存与 Plasma `ExcessNotificationGeneration` 免退避修复）、`pacat`/`pw-cat`（WAV 头）提示音，以及 `install.sh`/`doctor`/`init` 桌面开箱闭环与 SSH 前检保护（注：KDE 默认启用 Klipper 剪贴板历史，经剪贴板投递的口述文本可能进入 Klipper 历史）。
    - **待验项（Ubuntu / Kubuntu 26.04 LTS）**：待手头具备 Ubuntu / Kubuntu 26.04 实机后补跑 GNOME 50 / Mutter 50 与 Plasma 6 / `kglobalacceld` 下 `wl-copy` 剪贴板、全局快捷键与 `gdbus` 通知卡片冒烟验收（Kubuntu 26.04 默认 Wayland，X11 自动粘贴需按需装 `plasma-session-x11`）。
    - **后续按需评估项（明确延后，不进当前主线）**：
      - **X11 单键 PTT（`XQueryKeymap`）与 `evdev` 低层按键监听**：避免引入常驻 C-ABI 辅助进程或引导用户加入 `input` 组扩大密码/锁屏安全暴露面，后续按真实需求再评估；
      - **GNOME Shell 扩展（Wayland 活动窗口探测）**：需维护 GNOME 42（legacy imports）与 GNOME 46+（ESM）两套扩展并要求注销重登，待团队明确需要 Wayland 全局键自动识别前台窗口时再评估；
      - **KDE Wayland 非 `tmux` 前台窗口只读探测（窄评估项）**：若未来 KDE Wayland 出现免自写 D-Bus 线协议、无需临时注入 KWin 脚本的标准只读前台探测途径，再评估非 `tmux` 场景下的只读仓库上下文识别；不规划 `wtype` 自动注入粘贴；
      - **Linux 桌面 GUI Agent 应用深度绑定**：当前聚焦 CLI Agent（终端 / `tmux`）与 X11 通用 IDE/应用，后续按需扩展原生 Linux 桌面版 AI 客户端会话绑定。
13. **非 Coding Agent 场景的个人口述历史上下文与热词演进**：
    - **阶段一（个人近期口述上下文 · 已于 `v0.24.0` 正式发布；跨重启安全持久化已于 `v0.26.0` 正式发布）**：已于 `v0.24.0` 正式发布（`[refiner.general_history]`，默认关闭），并在 `v0.26.0` 进一步补齐按接收方 SHA-256 指纹与 `scope` 隔离的单文件跨重启持久化（`persist = "always" | "on_exit" | "off"`，默认 `"always"`，原子落盘 `<app_home>/general/history.json`、`0600` 权限受 `.gitignore` 保护、`8 MiB` 上限、无 TTL、全模式入桶前 `redact_secrets` 整条拦截）；采用 `GeneralHistoryStore`（`scope = "global" | "app"`、`10K` 封口块、`40K` 上限），在 `general` 模式普通桌面应用（微信、IM、浏览器、文档等）口述时不碰对方消息或无障碍 DOM，仅将用户自己近期已确认上屏的口述以只读参考块喂给二阶段精修器（复用多渠道前缀缓存、严防回声复述，并与 `agent` 模式彻底隔离）；
    - **阶段二（非 Agent 个人日常热词与轻量上下文 · 方案待收敛，暂缓实施，先稳基建，后续多家共议收敛后再议）**：基于非 Coding Agent 场景的个人口述历史延伸出个人日常热词、人名与高频场景术语整理机制，逐步维护一套独立于 Coding Agent 的轻量个人上下文；全链路严守显式隐私开关、纯本机存储与跨场景防串台边界，当前拟收敛的关键思路如下：
      - **同一用户一致性优先**：同一用户在日常聊天/文档中的称谓与常用表达保持全局一致优先于按好友/对话细粒度防串台，兼顾实用性与复杂度；
      - **淘汰边界重叠与上下文幂等定期提炼**：在个人口述流接近淘汰窗口时保留边界重叠，并结合幂等定期提炼（含 `10K` 封口块淘汰前异步蒸馏）沉淀反复出现的称谓纠偏、个人备忘与非 Agent 高频术语，避免跨块截断漏提与重复写入；
      - **全模式（`agent` 项目 + `general` 通用）语音内联指令与热词动态学习（一期语音管理词库已于 `v0.27.0` 正式发布，并于 `v0.27.1` 完成去硬编码词法预门控的多语言 AI-native Arm B1 升级；隐式旁路学习与二期精修备忘列为远期可选探索）**：
        - **一期（语音管理个人词库 · 已于 `v0.27.0` 正式发布，并于 `v0.27.1` 完成去硬编码词法预门控 / 全语言 AI-native Arm B1 升级）**：`inline_hotwords.py` 与默认开启的 `[hotwords] inline_commands = true` 已在 `agent` 与 `general` 双模式全部 5 路二阶段文本精修渠道（`OpenAIResponsesRefiner`、`CodexCliRefiner` 双层 override 例外、`AgyRefiner` `systemPrompt.append` 对齐与 175 KB 优先裁剪 `<recent_dictation>` 同步 grounding、`OpenAICompatibleRefiner`、`GeminiRefiner`；单跳语音模型不启用）彻底移除中文硬编码正则预门控（`lexical_pre_gate` / `has_cross_turn_anaphora`）与 `<avi_vocab_gate>` 标签，改由静态 `INLINE_HOTWORDS_SYSTEM_ADDENDUM` 原生支持任意语言的显式个人词库增删改（并明确保留向对话对象澄清听写错字的完整正文，不误触发词库写入）；同步收紧轻量 `<recent_dictation>`（2 轮 / 180s / 每字段 `<= 180` 字符、ASCII 标识符边界安全头尾截断与模型/grounding 同源、标点等价省略 `final`、全保留标签统一转义、`general` 仅确认粘贴成功入桶）、唯一末尾闭合哨兵与异常/全拒绝不吞句安全回退（仅 `>= 1` 条有效操作且空正文判为 `pure_command`）、提交期 `hotwords_edit_lock` + CAS 原子写 `personal.txt`（守住 `!`/`# keep` 与 `suppress.txt` 护栏）、跨端 `layer="toast"` 中文结果提示及 `diag.jsonl`/`status` 零词条泄露枚举计数（完整设计见 [docs/architecture/hotwords.md](docs/architecture/hotwords.md) 第 7 节与 [docs/architecture/refiner-and-caching.md](docs/architecture/refiner-and-caching.md) 第 3.4 节）；
        - **远期可选探索（隐式听写纠错旁路学习 Arm C-Mixed & 二期精修备忘 · 暂缓）**：针对未提词库的自然听写纠错透传正文旁路学习（Arm C-Mixed）以及独立语音精修备忘/长期偏好维护机制，待 Arm B1 长期真机运行稳定并完成专门实验与用户授权语义收敛后再评估。
      - **跨重启恢复（阶段一原始历史已落地；阶段二蒸馏记忆按需演进）**：阶段一原始口述历史已通过 `<app_home>/general/history.json`（默认 `persist = "always"`、`0600` 权限、`.gitignore` 忽略、按接收方指纹与 `scope` 隔离）支持跨重启恢复；后续阶段二再评估提炼后的个人长期备忘与术语持久化。
14. **Agent 提交通道 Hook 内精修与外部免费语音输入法协作（调研已沉淀 · 备选思路留档）**：
    - **三家实证硬边界（2026 核实）**：Claude Code（`SessionStart` + `UserPromptSubmit`，CLI/IDE/Desktop Code 标签页）、Codex（`SessionStart` + `UserPromptSubmit`，需固定命令行经 `/hooks` 一次性信任）、Antigravity（`SessionStart` 支持 `injectSteps`，无 `UserPromptSubmit`，`PreInvocation` 因工具轮复触发且写轨迹不可用于逐轮注入）；**三家均不支持原地改写用户原消息**，仅支持旁路上下文注入或硬阻断。
    - **方向 A（最可行 · 零 LLM / 零 API Key 个人词表与别名注入）**：面向使用豆包输入法等外部免费语音输入法的用户，通过 `SessionStart`（三家通用）一次性注入精简个人词表 + `UserPromptSubmit`（Claude/Codex）精确 `<-` 误听别名命中注入，帮主 Agent 补齐私有专名与误听习惯；待宣发后先以 20–30 条真实豆包听写样本做零代码对照，确认净收益再评估 `hook-vocab`。
    - **方向 B（明确裁剪/否决留档 · 主会话自精修或 Hook 注入修订消息）**：输入提交后由当前主 Agent 自行做一次精修，或由 Hook 注入一条明确标注“对上一条用户输入的修订说明”的上下文消息；该做法违背本工具“先落字确认再回车”原则，且会在主会话上下文中并存“原始输入 + 修订说明”两份消息平添延迟与噪声，明确裁剪不予实施，仅留档防重复评估。
    - **方向 C（经三家评估暂否决 · Hook 内调外部精修模型）**：因仍引入外部凭据门槛、给普通键入平添 1–3 s 延迟、外部模型上下文少于主会话且无法原地替换原消息，明确记录暂不立项，避免后续重复踩坑。
15. **`restart` 避让录音中 / 在途处理态（已于 `v0.26.0` 正式发布）**：`agent-voice-input restart` 启动前通过 `status` IPC 探测守护进程状态——处于 `recording` 时立即拒绝退出并提示避免打断口述；处于识别/精修或排队在途处理态时按 `10s` 单调时钟预算轮询等待收口（超时拒绝、不打断）；同步落实等待与停机期间换 PID 保护（防并发新拉起实例被误杀或带入新录音）、`--force` 立即重启兜底、首次 `unresponsive` 恢复放行（避免僵死进程卡死重启）以及 `Ctrl+C` 中断优雅返回退出码 `130`。
16. **内联指令在 `agent` / `general` 模式下的正文保留策略与记忆层解耦研究（已实证结案 · 维持现行 `H0`，零代码/零提示词改动）**：经双渠道（`codex-cli / gpt-6.1-terra` + `agy / gemini-helium`）× 3 臂 × 20 样本 = **120 次**隔离受控回放实测，现行 `H0` 全部硬门禁零违规通过（误触发 `0/102`、协议/JSON 泄漏 `0/120`、误吞句 `0/102`、降级 `0/120`、思考膨胀 `0/120`），相对关闭内联基线 `Arm 0` 正常集相似度达 `0.966` / `0.950`，热轮缓存零退化（`codex-cli` `98.2%` 持平、`agy` `53.9% → 63.4%`），且在复合“错字澄清 + 记词库”与合法本义词保护探针上原生满分通过；额外 2 行提示 `Arm 2` 无跨渠道净胜故放弃引入。**自然表达边界明确如下**：纯指令句仅更新个人词库不落字；向对话对象澄清听写错字的纯澄清句按普通正文完整保留、不触发词库写入；混合句（正文或错字澄清 + 顺便记词库）由现行提示词原生按 `mixed` 保留完整正文/对比内容、仅剥离记词从句；不拆分 `general_history` 独立记忆副本，亦不新增配置开关。
    - **后续体验策略待讨论（混合句心智预期权衡）**：内联热词指令在混合句（前半句向对方澄清错字 + 后半句附带记词库）中剥离指令并保留澄清正文的行为，对新用户存在一定心智预期门槛，后续择机评估提示文案或产品交互取舍，以平衡零误吞与新用户直观体验。
17. **切窗期间识别失败的事后可见性提醒（第一层已发布，终态失败居中 HUD 与矢量徽章已于 `v0.29.4` 正式发布 · 重型第二层已按复杂度评估砍掉）**：
    - **第一层（主干已落地 · `6a265c9`）**：① 将精确 5 个可重试失败态（`error_retry`、`asr_empty_retry`、`paste_failed_retry`、`partial_asr`、`partial_asr_copied`）在 Python / macOS / Windows 三端统一延长至 `5000 ms`（对齐切窗 `copied` 时长，不可重试态与 `refiner_fallback` 保持原值）；② 修复 macOS `HudPanel.swift` 与 Windows `HudPill.cs` 双屏终结失败重锚——仅在 `clearMain == true` 的终结失败 toast 上显式绕过主 HUD 与旧 toast 双来源锚点继承、重锚至当前前台屏幕，严格保留并发录音/精修（`clearMain == false`）的同屏锚定保护；③ Linux `platform_linux.py` 将上述 5 个可重试失败态改为独立非瞬态桌面通知（`'transient': <false>`、`replaces_id = 0`、脱离 `_hud_toast_id` 替换与 `CloseNotification` 自动/停机关闭生命周期、固定脱敏错误文案），争取在通知中心留痕且天然覆盖 Wayland/X11。
    - **第二层（已按复杂度评估砍掉，不引入）**：经跨家族冷审复核，独立跨线程前窗轮询补弹状态机受限于独立 CLI `retry` 不经守护进程、Windows 无等价锁屏通知及并发代次/延迟粘贴争用，暂不引入第二层轮询状态机（若用户切离时间远超 5 秒，仍可通过 `agent-voice-input status` / `retry` 找回已暂存的 `failed/` 录音）。
18. **跨窗并发续录与按目标窗口内存待投递信箱（核心已于 `v0.27.14` 发布；D1 / D3 遗留技术债已于 `v0.27.17` 全部清零）**：已以按目标窗口/标签页分槽的内存 FIFO 待投递信箱（`PendingDeliveryMailbox`，支持 macOS 单实例 Ghostty/`tmux` 零剪贴板直投及 Windows/WSL2 终端与专用 SSH 客户端 `no_fallback_write` 延迟自动粘贴）替代全局 `_batch_unpasted_clips` 跨窗拼接，连续跨窗回退统一仅保留最新单句干净纯文本；原留存的 **D1**（`daemon.py` 状态锁外撤防日志 I/O 收口）与 **D3**（移除 `DeferredPasteController` 旧别名、平行参数、Windows 线程局部 `_last_paste_shim_id`/`on_sent` 与 `platform_macos.py` 冗余补齐切片）均已于 `v0.27.17` 清零移出待办。
19. **全渠道语音上传压缩策略与码率专项评估**（`已实证落地 · 已于 v0.29.2 正式发布`）：已完成多渠道真机字准与耗时实测，零新增配置项落地最小极简压缩策略——① OpenRouter `/audio/transcriptions` 由 `64 kbps` 降至 `32 kbps` MP3（与 `codex-cli` 对齐，实测 `mai-transcribe-2.5` 字准无损且跨境长段稳省 `0.3–1.0s`）；② 阿里百炼（`dashscope`）在 `>= 96 KB`（`3s`）时启用带 `deadline`/取消预算的 `32 kbps` MP3 预压缩（双路由发送 `data:audio/mpeg;base64,...`、原生路由同步 `parameters.format = "mp3"`、背词救援直接复用免重复编码、无 `ffmpeg` 自动回退 WAV，维持 `180s` 分片上限防无 `ffmpeg` 触碰 10 MB 硬上限）；③ 仅对官方 OpenAI `/audio/transcriptions` 端点在 `>= 480 KB`（`15s`）时启用 `32 kbps` MP3 预压缩（覆盖 `gpt-transcribe*` 与通用 Whisper 路径，自定义代理/`openai-compatible`/`groq`/`siliconflow` 严格保持 WAV）；④ 明确放弃 `24 kbps` OGG Opus（百兆上行下编码耗时收益倒挂且多渠道兼容面更窄），DeepSeek 官方 `/v1/tools/asr` 拒收 MP3 且直传 WAV 更快故维持原样，单跳 `encode_wav_to_mp3_bytes` / `_prepare_single_hop_audio` 保持 `64 kbps` 默认不变。
20. **终端标题信息密度与布局升级（`已于 v0.30.0 正式发布`）**：在 `v0.29.6` 四端任意截断 UUID 前缀容错与固定 20 位不可变槽位锚点基础上，已将 `agy` 与 Claude Code 终端标题统一升级为 `<cli> [#<id8>] · <末级仓库名> [· <会话标题>]` 前置指纹布局，零网络毫秒级读取本地会话标题（含 `/rename`）并做 36 字符限长与元字符清洗，通过 `integrate` 为双端补齐 `Stop` 钩子自动刷新标题，同时隔离自由文本会话标题避免误触发 SSH/远端 IDE 与目录提取启发式。

#### 近期架构复评与技术债跟踪

- **第三方 SQLite 数据库只读低争用核查与硬门禁（原生 Windows M2 收尾专项 · 已于 `v0.27.0` 发布闭环）**：已完成全仓（含 `src/`、`scripts/`、`integrations/` 与 `.agents/skills/*/scripts/`）第三方 SQLite 只读访问路径审计与加固——全部只读入口收口为白名单工厂（`workspace_ctx._open_readonly_sqlite`、`_remote_probe._open_remote_readonly_sqlite`、`extract_corpus._open_agy_readonly_sqlite`），统一 `uri=True`、`?mode=ro`（不对活跃库使用 `immutable=1`）、`isolation_level=None`、短锁等待超时（`timeout <= 0.3s`）、`PRAGMA query_only = ON` 与初始化异常确定性关闭；`_remote_probe.py` 已实现「连接内仅纯 SQL 取数 → 立即关闭游标与连接 → 连接外再做路径分类/转录探测/mtime I/O」解耦；`tests/test_architecture_contracts.py` 已升级静态 AST 门禁，覆盖常规 `sqlite3`/`sqlite3.dbapi2` 别名与只读工厂消费者、函数级白名单及危险写/绕锁参数与 PRAGMA 检测；`tests/test_sqlite_zero_interference.py` 已接入 `scripts/run_windows_ci_tests.py` 提供离线 WAL 行为门禁（覆盖活跃 WAL 读写隔离、退出后写端 `PRAGMA wal_checkpoint(TRUNCATE)` 返回 `busy=0`、连接先关后磁盘探测及免 `gc.collect()` 重命名/删除）。**客观工程边界**：SQLite 标准 VFS 在 WAL 模式下即便使用 `mode=ro` + `PRAGMA query_only = ON`，查询期间仍会短暂映射 `-shm` 并参与 WAL 读锁协调（宿主干净关闭后首次只读查询亦可能留存空 `-wal`/`-shm`，Windows 上在连接存续期内宿主无法删改主库/sidecar），且 `timeout` 仅约束锁等待而非整次查询上限；本实现通过「短连接快取快关 + 零连接内磁盘 I/O + 短锁等待 + 截止时间进度中断」将只读争用收敛至短查询窗口本身，复杂负载下的宿主共存表现继续以真机实测为准。

- **精修上下文组织架构统一梳理与多渠道缓存策略沉淀（核心缓存修复与架构设计文档已落地；线上缓存回归门禁持续跟进）**：
  - **历史角色切换教训（`8b315d5` / `b4a8b03` / `f7b11a0`）**：早期 `8b315d5` 确立单 `user` 消息前置 `<session_reference_log>` 的缓存友好布局（`OpenAICompatibleRefiner` 沿用至今）；`b4a8b03` 引入无状态 `/responses` 精修器（`OpenAIResponsesRefiner`，`store=false` + `prompt_cache_key`），将上下文块置于前置 `role="developer"`、尾段草稿置于 `role="user"`；随后 `f7b11a0` 曾评估将 `/responses` 历史块从 `developer` 降权回 `user` 以压低第三方日志的指令权重，但早期 `/responses` 实测证实 `store=false` 下**仅同步索引前置 `developer` 块做前缀缓存**（`developer` 约 `91%` 命中 vs `user` `0%` 命中），遂刻意锁定 `role="developer"` 并留注释防误回退。后续调整消息角色前须先核对该历史约束，避免反复踩坑。
  - **已落地的缓存修复与架构文档沉淀**：
    - **`openai` 官方渠道默认切至无状态 `/responses`**：`config.py` 中 `provider="openai"` 且未指定自定义第三方 `base_url`（或指向官方 `api.openai.com`）且未显式覆盖 `api` 时，默认路由至 `OpenAIResponsesRefiner`（无状态 `store=false` + `prompt_cache_key`，解决原默认 `chat-completions` 长上下文仅 `2.6%–2.7%` 命中的缺陷，同时为自定义第三方 `base_url` 保守维持 `chat-completions` 兼容，且显式 `api` 覆盖始终优先）；
    - **原生 `GeminiRefiner` 单轮多 `parts`、OpenRouter 粘性路由与断点加固**：原生 Gemini 移除合成 `"Understood."` 改为单轮 `user` 多 `parts` 消除 `< 50K` 单块期 Turn 1 缓存失效；OpenRouter 补齐官方 `session_id` 粘性路由、修正 `anthropic/*` 单活跃块 `idx >= 0` 断点并取消 `google/*` `< 50K` 单块显式写断点；共享层补齐 `6 + 1` 保留边界标签最小幂等转义与统一协议块回显回退；
    - **跨渠道上下文组织与缓存设计文档沉淀**：已将共享前置分块、5 套线上协议拓扑、防劫持与保真防线完整沉淀至 [docs/architecture/refiner-and-caching.md](docs/architecture/refiner-and-caching.md)。
  - **持续跟踪项与回归门禁**：
    - **公开 `api.openai.com` `< 50K` 单块增长与可选渠道亲和键跟进**：持续跟踪官方公开 `api.openai.com` `/responses` 可变尾块读写策略差异及火山方舟等渠道 `prompt_cache_key` 实测对照；
    - **多渠道真实缓存命中率回归门禁**：将覆盖多块增量续写、`< 50K` 单块增长、词表热更恢复与 `agent`/`general` 分列统计的真实上游复测纳入涉及精修消息结构、角色分配、分块边界或缓存断点改动后的必要回归验证，避免仅跑离线单测而漏测线上缓存退化。
    - **`AgyRefiner` 单请求 `192 KB` 静默截断止血（方案 A 已落地）与跨渠道 `> 80K` 轻量模型稳定性观察**：此前在 `agy` 长会话冷启动中观察到的“>80K 失控/幻觉”已定位真实根因为 `agy acp`（实测 v1.5.21）对单条包装后超过 **`192,000` UTF-8 字节**的 `session/prompt` 执行静默尾部截断（且仍正常返回 `stopReason: "end_turn"`，导致末尾 `<asr_draft_to_clean>` 与 `<task_reminder>` 丢失），而非轻量 Flash 模型本身的长上下文退化；现已通过**方案 A（`175,000` UTF-8 字节硬护栏 + 保词表/从新往前截头保尾 + 逻辑水位续聊 + 超大必需载荷 `payload_too_large` 降级）**在 `AgyRefiner` 侧彻底止血。跨渠道通用的 `refiner.context_max_chars`（默认 `200,000` 字符）在其他轻量 Flash 模型上的超长上下文指令遵循度与尾延迟观察继续保留，按实测证据评估是否校准。
    - **`AgyRefiner` ACP 长历史持续增长观察**：`AgyRefiner` 默认 `refiner.session_max_turns = 0`（不限单线程轮次），且每轮 `final_block` 会携带 `<workspace_git_status>` 与动态项目词子小节；需持续观察超长多轮 ACP 会话的累计上下文膨胀对延迟、成本与指令遵循度的影响，必要时结合实测评估轻量化或自适应滚动策略。
    - **`AgyRefiner` 方案 B（冷启动/重建分批预注入吃满 `200K` 上下文 + 录音期后台预热，按需演进）**：方案 A 将单次 `session/prompt` 压在 `175,000` UTF-8 字节内（纯中文约 `58K` 字符），超长中文会话冷启动或滑窗重建时会舍弃最旧背景块（实测多轮 ACP 续接的 `cachedReadTokens` 几乎覆盖上一轮全部输入、仅差约 `1` token，占当轮总输入比例随第 2/3/4 轮递进约为 `50%` / `67%` / `75%`）。**触发条件**：当真实长会话冷启动/重建频繁触发方案 A 裁剪，且离线回放证据表明被舍弃的较旧术语实质影响纠错准确率时启动评估——在**已确认会话身份的同一 ACP 会话**上按 `< 175 KB` 分批预注入历史块，并叠加录音期后台预热（在现有 `prepare_session` 仅做 `session/list` 暖进程之上进一步前移）以隐藏额外往返耗时。**验收标准**：末尾草稿哨兵 `100%` 存活、离线回放较旧术语召回相对方案 A 有可观测收益、停录到出字延迟不恶化，以及录音取消或切窗后零错绑与零残留。
    - **Stage 1 动态词（技能名 + 8 席文件词干）真音频声学配对评测**：后续在仓外真实录音回放基线上对新引入的 `.agents/skills` 技能名置顶与工作区文件 8 席限额做真音频声学配对 A/B 评测，验证豆包 / 百炼 / Whisper 等渠道下技能名召回收益与零背词退化。
- **启发式终端 / SSH 会话身份路由接缝专项复评（已复评结案 · 转为条件触发式前置清理）**：已完成三家独立源码与内存模拟复评，确认本地终端路由（`session_ctx.py` / `session_registry.py` / `session_discovery.py`）与 SSH 远端零包内依赖压缩注入探针（`_remote_probe.py`）受运行边界与测试契约硬约束，且 `_ResolveCtx` 中跨阶段作用域收紧与标题净化标志并非简单三态枚举可无损折叠，无足够净收益实施跨端统一裁决引擎大重构。现正式结案转为**条件触发**：仅当未来新增第 4 类 CLI 或宿主平台需复制整套裁决逻辑、同一负面证据连续跨两个以上阶段被丢弃需新增多组旁路输出箱，或调整第 0→1 句交接契约需联动改动身份裁决与缓存冻结规则时再重启（触发后亦优先收口具体接缝而非预设全局状态机）。**复评同步复现并单列追踪的 2 处本地窄缺口（均已于 `v0.26.0` 正式发布）**：
  - **本地普通 TTY / Darwin `tmux` 全局 `agy` 锁回退串台（已于 `v0.26.0` 正式发布）**：`_lookup_tty_in_registry` 透传 `_validate_registry_record` 产出的 `owner_unverified` / `lock_released` 负面证据，并在普通 TTY 与 Darwin `tmux` 分支阻断 `_find_storage_session_for_cli` 全局 `presence/*.lock` 回退（仅允许无钩子兼容路径或明确同进程新锁回退），闭合进程释放锁或 FD 不可读时的跨窗误绑；
  - **本地 6/7 位短标签跳过注册表校验与全路径歧义漏口（已于 `v0.26.0` 正式发布 · `42d0d4b`）**：`session_registry.py`、`session_ctx.py`、`_remote_probe.py` 与 `remote_ssh.py` 协同堵住 6–7 位短标签在本地未注册存储扫描、Darwin `tmux`、SSH 远端存储/注册表及远端交错预取中的全部歧义漏口——先扫描注册表记录并复用 owner / TTY / 锁校验，多候选歧义直接 fail-closed 拒收，同步闭合已知普通 TTY、异服 `tmux` 与兄弟窗格残留旧标签的跨窗串台路径。
- **SSH 远端 `agy` 注册表锁校验缺口（已于 `v0.26.0` 正式发布，并在 `42d0d4b` 同步收口 6–7 位短标签远端存储/注册表及交错预取歧义）**：已在 `_remote_probe.py` 单文件落地 `_inspect_remote_agy_lock` 四态校验（`valid` / `lock_released` / `owner_unverified` / `invalid`）与 fail-closed 裁决（前置拒收非法 CID、会话目录跨指软链 `brain/A -> brain/B`、异常转写路径（目录/坏软链/权限错）及 subagent/读错转写；在 `/proc` 宿主机区分 `FileNotFoundError` 与 `PermissionError`，仅对 `owner_pid == 0` 或无 `/proc` 主机回退 `_is_flock_held`；多目录扫描以合法命中优先于负面证据、无合法命中时封死 `_lookup_by_token` Step 2/3 跨窗捞回；远端 `tmux` 阻断 `pane_cands` 早返绕过，且仅在明确 `lock_released` 并核实原登记进程持锁新 `agy` 候选时恢复、其余结构拒收/不可验证/非原进程或跨 CLI 候选均降级工作区，并补齐活锁 0 句转写兼容），同时清理 `_remote_probe.py` 零引用死代码保持净行数与 SSH 注入载荷收敛，并在 `42d0d4b` 补齐 6–7 位短标签在 SSH 存储/注册表及远端交错预取中的歧义拦截。
- **`platform_macos.py` 前台窗口判定与无 shim / `$TMUX` 兜底收敛（已复评并闭合全部残余边界 · 决定不强拆模块，留存扩展项转为条件触发）**：Ghostty 多独立进程焦点修复与 macOS 焦点回归自动粘贴试水版（`61c0685`）曾暴露 `platform_macos.py` 多层路径状态交接偏紧。首轮多实例隔离与边界清理后，经三家架构共议评估，确认 `platform_macos.py` 各窗口/投递路径高度共享底层不变量，决定**不强拆模块**（录音显式状态机重构继续按「平台录音生命周期异步交接复评」延后），并在 `v0.26.0`（含 `42d0d4b`）精准闭合剩余 macOS 边界缝隙：① `Terminal.app` / `iTerm2` 在无 shim 未知实例数（`app_instances == 0`）路径补齐 AppleScript `frontmost` 核验，`not_frontmost` 时丢弃后台字段并 fail-closed；② `_append_tmux_pane_title` 在持有 `/dev/*` TTY 时按 `client_tty` 经 `tmux list-clients` 精确收窄，并与后续 `tmux` 目标快照校验双采样一致性，`42d0d4b` 进一步堵住空标题、通用标题及 AppleScript 已带标签场景下的双采样 pane 冲突误投；③ 单实例 Ghostty `deliver_text` 直投前对携带显式会话 token 的来源执行双边显式 token 及 `surface_id`/`frontmost` 预检。至此本专项窗口/投递缝隙全部收口，留存仅剩「焦点回归自动粘贴扩展至 WSL2 或 `Cmd+V` 通道」（以及下文单列延后的录音状态机）。
- **批后健康体检技术债跟踪（2026-12 已于 `v0.26.0` 正式发布收口）**：
  - **清理生产代码中迁就旧测试 mock 的兼容壳（已于 `v0.26.0` 正式发布 · `e64ecc1`、`faab09d`）**：原全仓约 35 处 `getattr(..., "__func__", None)`、21 处 `except TypeError:` 回退及 `platform_macos.py` 3 个孤立旧终端包装均已清理完毕，对应单测已同步改用真实接口；后续继续严禁新增此类兼容壳。
  - **会话路由负面证据旁路输出箱收敛与旗标/函数体量治理（已于 `v0.26.0` 正式发布 · `4f9098e`、`5138cc5`）**：`4f9098e` 已将 `session_registry.py` / `session_ctx.py` 并行传递的否定证据 `list[bool]` 旁路输出箱折叠为不可变 `RegistryVerdict` dataclass；`5138cc5` 已将 `daemon.py` 捕获通道触发/取消过胖编排函数拆瘦为单一职责 helper，并对 `platform_common.py` `ForegroundWindow` 字段完成分组盘点与职责边界注释。
  - **跨仓零依赖基础件与 `tomli` 接入（已于 `v0.26.0` 正式发布 · `67ad7cd`）**：已按模块 vendoring 接入 `py-zerokit 0.2.0`（`toml` / `_tomli`、`atomic_io`、`file_lock`），替换自研 TOML 解析器与分散原子写/文件锁样板，并同步补齐 `vendor.txt`、打包清单与配置防漂移单测门禁。
  - **`diag.jsonl` `10 MB` 扩容与 `version` / `build_id` 溯源（已于 `v0.26.0` 正式发布 · `c395958`）**：`transcripts/YYYY-MM.jsonl`（14 → 16 字段）、`diag.jsonl`、`diagnose` 与 `daemon.log` 就绪日志均已补齐 `version` / `build_id` 溯源，`diag.jsonl` 轮转上限由 `256 KB` 扩至 `10 MB`（超限原子截留约 `8 MB` 尾部）并支持逆序分块读取。
- **ChatGPT OAuth 切换后体检早期结构观察项（本批结构项已于 `v0.26.0` 正式发布收口，保留长期观察与待拍板项）**：
  - **`codex app-server`（`[experimental]`）上游协议漂移观察项**：`codex-cli` 渠道（`refiner_codex_cli.py`）依赖本地官方 `codex app-server`（上游当前标注 `[experimental]`，基线实证 `codex-cli 0.178.0`；已移除 `0.178.0` `-c/--config` 拒收的 `features.pets`，将 16 项含 `hooks`/`plugins`/`apps`/`shell_tool`/`shell_snapshot`/`view_image`/`image_generation`/`browser_use`/`computer_use` 在内的必选覆写锁定为 fail-closed，并为 3 项无独立副作用的非核心可选抑制键 `sleep_tool`/`goals`/`tool_suggest` 补齐严格 `-c/--config` 归属匹配、防截断流式 stderr 采集与仅对主动停止前自然正非零退出触发的启动期精准自愈）；后续升级 Codex CLI 时按需核验 `initialize`、`account/read`、`config/read`、`model/list`、`thread/start(ephemeral=true)`、`thread/unsubscribe`、`turn/start`、`turn/interrupt` 及 `-c` 弃用演进的协议兼容性与默认模型目录。
  - **OAuth 非就绪态分类与 `401` 刷新校验去重（已于 `v0.26.0` 正式发布 · `b8f338e`、`539bcc2`）**：`b8f338e` 已将 ChatGPT OAuth 非就绪态分类收口至 `config.py` `classify_chatgpt_status` 与 `cli_common.py` `_chatgpt_status_category` 单一真身（替换原 4 处平行分支）；`539bcc2` 已将 pinned `(profile, account_sub)` 单次 `401` 刷新身份与新令牌校验收口至 `openai_oauth.py` 的 `require_401_account_sub` / `is_fresh_401_token`（替换 `refiner_responses.py` 与 `cli_ping.py` 3 处平行逻辑）。
  - **管线选择单一入口 `resolve_pipeline_snapshot` 收口（已于 `v0.26.0` 正式发布 · `d22618d`）**：已在 `refiner.py` 落地单次探测组合入口 `resolve_pipeline_snapshot` 并完成 `daemon.py`、CLI（消除 `doctor` 二次 OAuth 读盘）及评测脚本全量迁移，同时保留 `config.py` 路由零子进程边界。
  - **`daemon.py` 精修器引用计数与不可用态 helper 收口（已于 `v0.26.0` 正式发布 · `6503cc8`；README 配图待办已于 `v0.26.1` 结案 · `d929928`）**：`6503cc8` 已在 `daemon.py` 文件内收口 refiner 引用计数/延迟释放与 `_UnavailableRefiner` 快照构建 helper；经跨家族架构共议确认暂不拆分 `daemon_refiner.py`。原留存的 4 张双语 README 配图 `docs/assets/{hero,architecture}-{en,zh}.png` 已于 `d929928` 按官方 ChatGPT OAuth / `codex-cli` / `agy` 链路更新完毕并结案。
  - **`refiner_codex_cli.py` 编排去重与运行时状态同步（本批已于 `v0.26.0` 正式发布 · `e2afc60`、`19f0663`、`e9f5020`；遗留边界已结案）**：`e9f5020` 已提取无状态 RPC 解析函数并统一 `_CodexCliWorker` 写行与退订去重；`e2afc60` 与 `19f0663` 已完成运行时持续性故障与恢复向 `active_pipeline` 的双向同步及持续性认证/配置/缺失错误后 `30s` 仅预热冷却，并已闭合旧请求延迟 `wake_cancel()` 无归属事件竞态与预热自身持续性错误冷却。**已结案边界**：
    - **`codex-cli`（与 `agy`）下 `[refiner.general_history]` 账号级隔离（已结案 · 保持 provider 级指纹）**：保持 `["v1", "codex-cli", "codex-app-server"]`（及 `["v1", "agy", "agy-acp"]`）provider 级指纹隔离，不引入启动期同步子进程探测或运行期中途清空；用户与架构边界已同步补齐至 [docs/guide.zh-CN.md](docs/guide.zh-CN.md)、[docs/guide.md](docs/guide.md) 与 [docs/architecture/refiner-and-caching.md](docs/architecture/refiner-and-caching.md)。
  - **`AGENTS.md` 24 KB 字节预算瘦身预警（已于 `v0.26.0` 正式发布 · `c31203a`）**：项目根 `AGENTS.md` 已从约 `21.6 KB` 瘦身至约 `18.0 KB`（腾出约 `6 KB` 余量；同步块保持原样未改，细则按域下沉至 `docs/architecture/*.md` 与 `docs/verification.md`）；后续新增或修订常驻规范条款时仍须保持 `24,000 B` 单文件加载预算纪律，防触顶截断。
- **全仓测试套件硬编码 `time.sleep` 清理与事件同步化治理（已于 `v0.26.0` 正式发布）**：`v0.25.0` 发版前 `macos-15` 3-worker CI 暴露 `tests/test_deferred_paste.py` 硬编码短 `time.sleep` 竞态（`c824e8d` 清零 `time.sleep`）；随后在零改动 `src/` 的前提下先后完成两期治理：首期（`2caa5d5`）调整并发自愈与启动预检预算并将首批固定等待改为事件、条件探针或受控时钟，同时隔离重点会话路由用例的宿主机 PTY 查询；二期进一步覆盖全仓剩余高危固定等待（10 个测试文件改用 gate 文件、`Event` 或 `Condition` 同步），仅保留合法超时、真实背压、内核时间戳、故障注入及跨进程条件轮询等有明确测试目的的等待，全仓未发现剩余高危竞态等待，该项技术债正式闭合。
- **冷启动先验扫描防 `meta_bytes` 溢出缓存毒化与退避修复（主干已落地并完成健康体检收口）**：修复重度 AGY/Codex 历史会话积累下 `_discover_agy_prior_meta` 在 DB 候选已满足时仍全量扫 `brain/` 读爆 `meta_bytes` 触发永久 `scan_incomplete` 拒写缓存与 5s 重试死循环，DB 校验与磁盘兜底统一复用带截止时间的 `_read_agy_prior_head_meta`，并在批量 DB 否决后保持磁盘候选统一 `mtime` 降序（防反向软链短会话截断更新有效历史）；同步补齐跨仓隔离（复用缓存 `slim` 核验目标 `cwd` 且深读 `_clean_jsonl_file` 同步提取可信 `SYSTEM` 目录证据，有冲突即拒收、仅无目录证据时回退信 DB）、`SessionTracker._prior_file_cache` 扩容、按会话保存且切仓即清零的 `5s -> 20s -> 80s -> 300s` 指数退避（无绑定工作区/零轮查询及外层软截止耗尽不立会话级退避）、SSH 冷却期 `prior_skip_*` 透传与 AGY IDE DB-full 早停，消除停录路径 500–1,300 ms 重复磁盘开销。
- **离线测试套件时序脆弱性专项治理（已完成两轮巡检与体检复核收口）**：`v0.26.2` 发版 CI 在 `macos-15` Runner 暴露 `tests/test_ffmpeg_recorder.py` 依赖固定 60 次 `time.sleep` 凑足字节在慢速机上触发超时失败（已由 `9256c23` 改为门控化驱动收口）；随后全仓巡检并完成首轮 **12 组高危（High Risk）** 时序脆弱用例加固（`6cf1b7e`，覆盖 10 个测试文件）；二轮全仓巡检全部 78 个测试文件并完成剩余 **11 组中危** 时序脆弱用例加固（覆盖 11 个测试文件），并在跨提交健康体检中补齐实时电平暂停门控排空、`encode_wav_to_mp3_bytes` 子进程启动同步取消以及短/慢 RPC 并发辨别力断言。
- **局部收敛热点预警（条件触发 · 不主动大重构）**：`_remote_probe.py`（当前约 `6,390` 行，受 SSH 单文件压缩注入约束）与 `session_ctx.py`（当前约 `5,980` 行）已在冷启动先验路径完成头读取器统一、去别名分阶段特例与退避状态更新收口；后续仅在再次扩展先验源/扫描阶段、修改 SSH 冷却或新增先验状态字段前，按需做局部接口与状态转换收敛（避免继续横向叠分支），不主动做无需求驱动的大重构。
- **全仓超时与单调共享预算梳理（已于 `v0.23.0` 正式发布）**：已确立「快取消 + 宽安全网兜底」原则并抽离零包内依赖取消与单调时钟核心（`cancel.py`），修复原生桥接默认重试翻倍与热路径同步冷启动阻塞、移除 WSL 180s 热路径冷探针并加固空窗误贴与 PTT 长锁、放宽 macOS 剪贴板快照/粘贴确认预算并消除写前超时误报与 `tmux` 超时双贴风险、补齐本地只读 SQLite 中断与可选上下文 2.5s 软上限，并统一优雅关闭、`SIGTERM` 急停归档与全程 IPC deadline。
- **Ghostty 直投改走标准输入传参（已于 `v0.26.1` 正式发布）**：macOS Ghostty 常规直投（`_deliver_to_ghostty_surface`）与焦点回归延迟自动粘贴（`deferred_paste_direct`）已统一从 `osascript` `argv` 传参切换为 JXA（`osascript -l JavaScript`）经 UTF-8 `stdin` 传递口述文本（仅 `surface_id` 走 `argv`，不落进程参数与环境变量，失败不回退 `argv`），彻底消除口述正文在系统进程列表中的短暂暴露面。
- **平台录音生命周期异步交接复评（已复评结案 · 转为条件触发式前置清理）**：已在 `v0.15.0` 发布后完成专项架构复评，确认 `MacOSPlatform`（`15s` 首帧授权等待、`0.45s` 尾音 `tail_drain`、热插拔自动恢复与 `close()` 收敛）与 `WslPlatform`（跨进程 WASAPI 管道三态写回执与停录/取消代次交接）约 **75%–80%** 属硬件、操作系统与跨进程边界的固有复杂度，当前 Daemon 生产运行路径已达 `0 P0 / 0 P1` 稳定基线；已完成无痛卫生清理（补齐双端状态不变量与锁序注释，并为 `WslPlatform.stop_recording()` 增加 `_expected_gen` 错代保护与 `cancel_recording()` 强杀前 writer 归属复核，闭合仅限平台直调并发的理论 P1）并正式结案。显式单会话状态机重构（macOS `phase`/`stop_intent` + 单一 `_live_recs`、WSL `_WslRecSession`）转为**条件触发式前置清理**，待未来启动「原生 Windows 桌面支持」或扩展 macOS 运行期音频采集能力前再分端实施。
- **`daemon.py` 录音控制面与后台管线收敛（已于 `v0.23.0` 正式发布；保留可选长尾）**：已将录音控制面收敛为单所有者串行 `capture_lane` + 三端可取消 `start_recording`（含 Windows `win_shim` 异步 WASAPI 起录）+ 起录 `try_commit()` 原子裁决，拆除了原 4 锁抢先取消机与 3 处平台断连转发线程；后台管线线性化为固定 `N=2` 全句工人 + 有序提交闸口 + `OperationCancelled` 异常退栈 + 纯推导 HUD，并统一实时守护与 `once` 精修路径。**可选长尾（按需观察）**：精修器预热锁与正常精修路径的进一步解耦（如后续实机出现预热持锁阻塞口述精修再拆离，当前保持简洁不预过度拆分）。
- **大文件按自然职责模块化整理（已于 `v0.23.1` 正式发布 · 11 个 A+B 级核心大文件拆分并过双线冷审）**：已完成 11 个 A+B 级核心大文件（`cli.py`、`refiner.py`、`session_ctx.py`、`workspace_ctx.py`、`config.py`、`asr_providers.py`、`hotwords.py`、`linux_hotkeys.py`、`http_transport.py`、`remote_ssh.py`、`platform_common.py`）按自然职责边界的扁平化拆分，全包从 31 个模块演进为 57 个严格单向无环扁平模块，全量单测、分层纯分支覆盖率门禁与双线跨家族独立冷审均已收口通过（零空壳重导出、零循环依赖、打包元数据同步对齐）。**刻意保留与延后边界**：`platform_macos.py` 随「平台录音生命周期异步交接复评」按事件绑定延后（待未来扩展 macOS 音频采集能力前再一并整理）；其余 C 级 6 个中等内聚模块（`daemon.py`、`_remote_probe.py`、`daemon_pipeline.py`、`platform_linux.py`、`audio_proc.py`、`linux_env.py`）刻意保持完整、不强行拆碎。
- **macOS `avfoundation` 起录首段全零死区与起录埋点（一期最小方案已于 `v0.26.1` 正式发布 · 待本机图形终端蓝牙耳机实机验收）**：三家跨家族共议收敛后，确认真因为蓝牙 A2DP→HFP/eSCO 切链预热期 CoreAudio/AVFoundation 提前交付 123–823 ms 全零占位帧、而旧逻辑读到首 2 字节即报就绪（热链下为 `0 ms`，排除了原生采集重写与常驻开麦/HFP 保活）。一期已在 `FfmpegWavRecorder` 落地连续 2×10 ms 采样对齐非零子帧判定（全平台 FFmpeg 路径零延迟被动测算 `startup_deadzone_ms`，供 Linux/WSL `pulse` 采集实证数据）、等待期停流守卫（`>= 0.5s` 断流不降级放行）与突发 `all_zero` 提前降级、停录单线程切片裁剪（整段全零绝不裁，保 `mic_no_stream`）、未超时首非零到达时就地 `InitialSilenceMonitor.reset()` 防 HFP 建链瞬态误锁存，仅对 macOS 常规非 `loopback` 首次开录启用 `1.2s` 非零等待与 `1.0s` 过渡 HUD 延迟（`v0.26.1` 初版为 `0.45s`，实机反馈普通蓝牙 ~625 ms 冷启频繁闪现后于 `v0.26.2` 调为 `1.0s`；`loopback`、`respawn_rec`、Linux/WSL `pulse` 与 `WasapiRecorder.cs` 一期保持零阻塞、`first_chunk_ts` 原语义不变），并将 `rec_start_ms`、`startup_first_byte_ms`、`startup_deadzone_ms`、`startup_nonzero_timeout` 经正常停录与 `recorder_lost` 双路径贯通至 `diag.jsonl` 与 `diagnose.py` 白名单。**待实机验收点**：① 蓝牙耳机（FreeClip）慢切态超过 `1.0s` 才显示过渡 HUD、常规 ~625 ms 冷启无过渡闪烁，建链通后切红点且句首否定词零吞音、波形无前导死零（并确认 `beep=True` 下 `Tink.aiff` 不诱发首字幻听）；② 连续短间隔热链 `< 1.0s` 无过渡闪烁且 `startup_deadzone_ms ≈ 0`；③ 静音麦/TCC 全零 `1.2s` 降级放行、`~2.25s` 弹 `all_zero` toast 与短录 `mic_no_stream`；④ `diag.jsonl` 与 `diagnose_live.py` 新字段观测正常。
- **跨端剪贴板与模拟快捷键投递深层结构观察项（三家共议收敛 · 一期最小修复外单列追踪）**：
  - **Windows / WSL2 `CaptureOpenClip` 同 STA 主线程同步读板阻塞隐患（暂缓 · 留待 Wave 4 专项）**：`win_shim/ClipboardGuard.cs`（原生 Windows 与 WSL2 共用）当前在承载 `WH_KEYBOARD_LL` 热键钩子的 STA 主线程上同步调用 `GetClipboardData`，若外部应用持有慢延迟渲染剪贴板（如 RDP/Office），存在阻塞全局钩子触发 `LowLevelHooksTimeout` 的结构风险；因 Win32 `OpenClipboard` 为全局互斥锁、同进程工作线程超时仍会持锁，暂缓留待专项在隔离 Win11 构造真实延迟渲染源，对比「隔离钩子线程」与「可终止读板子进程」两种方案后再拍板。
  - **`SendInput` 部分发送区分（窄切片主干已落地 · `f2384b2`；重写 `pasted` 语义与纯内存 `copy-last` 已裁剪关闭）**：`win_shim` 已通过 `ClassifySendInputResult` 与四参 `SendPasteChord`（紧随 `SendInput` 采样 `Marshal.GetLastWin32Error()`）区分 `send_input_partial`（`0 < sent < n`）与 `send_input_failed`（`sent == 0`），并在回复中透传 `send_input_sent` / `send_input_expected` / `send_input_err`、复用既有“无法自动粘贴”双语提示并记录脱敏 warning 日志（不改 `pasted` 语义、不做推测性二次 keyup）。模拟快捷键注入（`SendInput` / `CGEvent` / `xdotool`）天然没有应用层落字回执，`pasted=true` 仅代表组合键已进入系统输入队列；后半段「重写 `pasted` 语义 + 纯内存 `copy-last` 命令」已明确裁剪关闭（现有 `failed/` + `retry` + 切窗持久写板已兜底）。
  - **Linux X11 剪贴板文本相等对比与 selection 接管微窗口竞争**：X11 下 `xclip` 读回比对文本与恢复写板之间缺少原子序列号保护，存在极短并发修改竞争窗口，继续作为 X11 平台固有边界追踪。
- **`agy / gemini-4-hydrogen` 长上下文后期幻觉与漏删治理（一期已于 `v0.26.3` 正式发布 · N=100 跨家族四臂双盲实证定案）**：经三家跨家族共议与 N=100 真实多会话分层留出集（80 条 `agent` + 20 条 `general`、四臂 × 双独立只读盲评委 = 800 评次）实证，已落地原生系统提示词层与 `agent` 门控高保真尾注组合方案——在 `agy acp` `initialize`（含预热）探测 `agentCapabilities._meta.antigravity.systemPrompt.append`，只要底层支持该能力位，在 **`agent` 与 `general`（含无态与 `general_history` 全局线程）全模式**下均将完整系统提示归位至 `session/new` 原生系统层（剥离首轮用户消息重复前缀、保持 `175 KB` 预算、能力位双向切换冷重建；默认 `session_max_turns = 0` 时 `agent` 线程不限轮次，而 `general_history` 全局线程仍保留 60 轮上限），并仅在 `agent` 模式下严格耦合门控（`draft >= 400` 字或 `draft >= 300` 字且上下文 `>= 30K` 字，不进 `prompt_hash`、全量与降级候选同步生效）切换独立常量 `AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER`；老版本 `agy` 全模式整套回退现行内联行为（严禁脱离系统层单独启用新尾部提醒，实证该分支会使幻觉翻倍），`general` 模式不启用高保真尾注，全部跨渠道共享提示词常量保持逐字节零改动。**N=100 实证基线（`agent` 80 条 / 160 评次，新方案 vs 旧基线）**：严重失误（评分 `<=2`）从 `15 (9.4%) → 9 (5.6%)`（`-40.0%`，双评委共识 `4 → 1` `-75.0%`）、静默漏删从 `18 (11.2%) → 12 (7.5%)`（`-33.3%`，双评委共识 `3 → 0` 清零）、实体幻觉 `9 → 8`、长独白口语漏清理 `58.3% → 58.3%` 零恶化、热轮 KV 缓存均值 `85.0% → 85.0%` 零损耗、中位延迟 `+56 ms`、最优率 `44.4% → 53.1%`（6/6 留一链一致占优）；极少数强口音/强语境冲突残余属零思考轻量模型能力边界，极端高保真场景继续优先选用 `codex-cli / gpt-6.1-terra`。

- **`agy` 渠道默认模型换代韧性与 `minimal` 思考档跟进（默认路径动态轻量回退已落地；`minimal` 思考档持续跟踪）**：Google Antigravity 模型已转向高频无版本号元素周期表迭代（如 `gemini-4-hydrogen` 短期内即被 `gemini-helium` 替代），而实测 `agy acp`（`v1.6.1`）仅接受具体模型 ID、不支持 `flash` 等抽象轻量别名，且暂未开放 Helium API 已支持的 `minimal` 思考级别（当前最低仍为 `low`）。`v0.27.0` 已先将默认模型切至 `gemini-helium` 并在 `refiner_agy.py` 预留 `minimal` 直透能力；主干现已落地**未显式配置 `refiner.model` 默认路径**的零额外 RPC 轻量 `availableModels` 动态优先级回退（精确命中 `gemini-helium` 零变化，缺失时仅从严格排除 `orchestrator`/`neon`/`carbon`/`pro`/`claude`/`opus`/`sonnet`/`ultra` 的轻量 `gemini-*` 候选中按 `boron > beryllium > lithium > helium > flash-lite > hydrogen > flash` + 版本降序 + 原序择一并同步修补 `cli_ping.py` 显式标记透传，无合规轻量候选或显式配置缺失均严格 fail-closed 拒升档）；后续继续跟踪 `agy acp` 开放 `minimal` 思考档后的实机延迟与精修质量收益。
- **全局 `redact_secrets` 支持中文紧邻凭据前缀与 GitHub PAT（已于 `v0.27.1` 正式发布）**：已将 `config.py::redact_secrets` 中 7 条凭据正则的 Unicode `\b` 边界统一升级为 ASCII 字母数字边界 `(?<![A-Za-z0-9_])`（不误伤英文复合词）并补齐 GitHub PAT（`gh[pousr]_` / `github_pat_`），使 `general_history`、转录归档、`diag.jsonl`、日志与 `inline_hotwords` 获得一致的跨字符集敏感信息拦截能力。
- **`v0.27.0` 架构健康体检条件触发治债项（B 组 · 按事件触发，不为空构而重构）**：
  - **收敛 `_os_compat.py` 职责边界（本地 CLI 发现与反 BatBadBut 解包簇已拆出至 `local_cli.py` · 已于 `v0.29.2` 正式发布；Win32 私有 ACL 与替换重试已于 `v0.29.5` 收敛至 `py-zerokit 0.3.1`）**：本地 CLI 发现、反 BatBadBut npm `cmd-shim` 解包与 Microsoft Store Codex 注册表探测簇（28 个符号）已整体拆出至独立模块 `local_cli.py`（锁定单向依赖 `local_cli -> _os_compat`，零 re-export 兼容壳）；双份 Win32 SID/DACL 实现与替换重试亦已于 `v0.29.5` 统一收敛至 `_vendor/py_zerokit`（`private_fs` / `atomic_io`）；剩余 `StdinPipeWriter` 以及 `claude_desktop_data_roots` / `verify_windows_agy_presence_lock` 按需观察。
  - **统一单次/常驻提交业务判断、精修请求准备与 Windows 单代录音状态**：触发条件——下次新增提交期用户副作用（如新持久化通道）、新增精修渠道/上下文块，或再次改动 Windows WASAPI 采集状态机时：① `run_pipeline_once` 与 `finalize_commit_slot_outcome` 共用的纯提交业务决策（`_inline_after_delivery` / `_changed_inline_scope` / `_is_recent_candidate`）已抽离收敛，保留常驻 FIFO/HUD 与单次各自执行外壳（主干已收口）；② `refiner_core.py` 已收敛 5 路精修器重复的 `PreparedRefinerTurn` 轮次请求准备（已于 `v0.27.17` 正式发布收口）；③ `WinShimPlatformBase` 分散在多处异常分支清理的 9 个单代录音状态与待处理事件已以 `_RecordingSession` 数据容器收敛并净减代码，同时修复 `not_sent` 回滚保留早到待处理事件（已完成）；④ OpenRouter / 单跳全部 3 处 MP3 预压缩入口（`encode_wav_to_mp3_bytes`：`GeminiAudioProvider`、`AudioTranscriptionsAsrProvider`、`ChatAudioAsrProvider`）已纳入 `_os_compat.spawn_process_tree` + `CancelToken.on_cancel` 可取消进程树超时预算并透传 `self.env`（主干已收口 · `f2384b2`）。
  - **本地 CLI JSON-RPC 精修器公共 Worker 基类抽取**：触发条件——仅在启动 `refiner.provider = "claude"` 等第 3 条本地 CLI 渠道前再抽取 `_LocalCliWorkerBase`（复用进程树、`StdinPipeWriter`、stdout/stderr 读线程、队列、60m idle 定时器与 LRU 线程表）；`codex-cli` 协议层内部的局部减法留待下次改动协议时顺手收口（见下方 `v0.28.0` 跟踪项），不提前为既有双渠道做等价重写。
  - **扩大原生 Windows CI 覆盖面与测试按域归档纪律（精选跨平台矩阵与逐模块零执行门禁已落地）**：已将 `scripts/run_windows_ci_tests.py` 升级为逐模块加载执行 + `discovered > 0` 且 `executed > 0` 非零实际执行硬门禁（任一模块静默全跳返回退出码 `2`、含 `setUpClass`/`setUpModule` 整块全跳与 `subTest` 去重防护，配套离线单测验证），精选矩阵以 `scripts/run_windows_ci_tests.py` 的 `WINDOWS_CI_TEST_MODULES` 为准（覆盖 M1–M3 原生能力及 `test_config_and_audio`、`test_hotwords*`、`test_general_history*`、`test_architecture_contracts`、`test_chatgpt_oauth_integration`、`test_long_running_resilience`、`test_initial_silence_alert`、`test_diagnose`、`test_diag_observability`、`test_app_scope_and_global_delivery`、`test_delivery_focus_drift_matrix`、`test_deferred_paste`、`test_capture_lane_b1`、`test_cli_restart_guard` 等跨平台模块，仅对依赖 POSIX 原语的个别方法或子断言做精确 Windows 隔离且零削弱 POSIX 断言）；同步延续测试按域归档纪律——后续新特性与缺陷回归一律按领域模块命名或归入对应域测试文件，不再新增 `test_v0XX_batchN_*` / `test_mN_*` 批次命名碎片文件（既有历史文件仅在触及对应模块大改时顺手按域归并）。
- **HTTP 传输层畸形协议异常固定分类收敛（已于 `v0.27.7` 正式发布）**：已在 `http_transport.py` 新增 `sanitize_transport_exception_text`（先解包 `URLError.reason` 并严格保持 `RemoteDisconnected` 优先于 `BadStatusLine`，将 `RemoteDisconnected`、`BadStatusLine`、`UnknownProtocol`、`UnknownTransferEncoding` 映射为固定安全描述，其余异常继续经 `_redact_proxy_error_text` 脱敏且完整保留重试与取消分类语义），同步收口 `urllib_http_transport`、直连与代理 `refiner_responses.py`、`refiner_core.py` 及非 HTTP 重定向 `scheme` 拒绝提示，避免上游原始响应行或非 HTTP 重定向路径进入 `diag.jsonl` 与 `diagnose`，并清理 3 个零引用 `urllib` handler。
- **跨平台终端焦点守卫统一、焦点漂移测试基建与高价值卫生清理（Wave 1–3 已于主干收口；Wave 4 `ClipboardGuard.cs` 暂缓留待专项）**：
  - **跨端终端标题规范化与守卫闭环（Wave 1 · 主干已落地 · `ac668b0`）**：将终端标题清洗收敛至 `platform_common.normalize_terminal_title_for_drift` + `is_terminal_title_drifted` 单一真身（同步 Windows 显式 shell 保留 `[1/2]`/`0:0.1`、专用 SSH 客户端（含 Royal TS 系列）纳入标题守卫、桌面 AI `same_window_verifier` 通过后补传 `expect_desktop_title`、`mac_shim` `paste_cmd_v` 新增互斥 `expect_session_token`/`expect_title` 原子守卫、macOS/Linux X11 空标题 fail-closed 及 macOS Claude Desktop 云端 `/chat/<id>` `page_url` 漂移守卫）；
  - **跨端焦点漂移契约矩阵与桥接/X11 回归补强（Wave 2 · 主干已落地 · `ac668b0`）**：新增零 skip 跨端契约矩阵 `tests/test_delivery_focus_drift_matrix.py`（已纳入 `WINDOWS_CI_TEST_MODULES`）、扩展真 PowerShell 差分断言、`mac_shim --self-check` 新增隔离 `NSPasteboard` 拒贴与清洗/token 等价性 `paste_guard_checks`，并在 `tests/integration_linux/test_linux_desktop_e2e.py` 补齐 Xvfb 同 XID 切标签/空标题/spinner/token E2E；
  - **高价值卫生清理（Wave 3 · 主干已收口）**：将剩余重定向断言迁至活路径 `urllib_http_transport` / `_execute_keepalive` 后删除零生产引用死类 `http_transport._SameOriginSafeRedirectHandler`；`win_shim/NativeBridge.cs` `Process.GetProcessById(pid)` 补齐 C# 5 块级 `using` 释放；`daemon_pipeline.py` 自定义 `deliver_fn` 路径将 `cancel_token.try_commit()` 移至 `same_window_verifier` 之后、`deliver_fn` 之前并补齐事件同步取消竞态单测。
- **既有技术债观察（条件触发 · 按需择机收口）**：
  - `session_ctx.py` 既有 Darwin/Linux 显式标题 `ps` 超时处理与 `stale_hint_fallthrough` 语义边界，留待后续大路由重构时统一梳理。
  - **终端路由与延迟投递基线行为边界（`v0.29.6` 复盘顺带确认的既有行为 · 按需择机处理）**：① Ghostty 直投校验遇无 token 标题时当前按既有基线放行；② 同 `tmux` pane 切换会话时当前按标题/会话冲突直接终止投递；③ SSH 远端结构化 CLI 标题解析与本地存在细节不对称。三项均属既有基线行为边界，暂不扩改，留待后续触及对应路由/投递路径时一并收口。
  - **`v0.29.3..v0.30.0` 双模型健康体检留存观察项（非阻断 · 择机收口）**：① **Windows Codex 项目目录同名 `agy`/`claude` 时 `Action Required` 切态路由边界**：项目目录恰好名为 `agy` / `claude` 时，`agy | ... | <UUID>...` 会被 `structured_cli_prefix` 排除出 Codex 候选，而标题出现 `[ ! ] Action Required | agy | ... | <UUID>...` 状态前缀后又恢复命中 Codex（延迟投递槽位保持稳定、无跨窗误贴）；后续需先明确项目名与显式 CLI 声明的区分边界再调整，保留显式 `[claude:…]`/`[agy:…]` 隔离；② **短标签/截断 UUID 唯一性判定局部收拢**：`_remote_probe.py`、`session_registry.py` 与 `session_ctx.py` 中重复的 `len(tok) < 8 or is_truncated_uuid` 判定（及 `session_ctx.py` 冗余 `startswith(...) or session_tokens_match(...)`）留待下次触及对应路由逻辑时顺手收拢为单函数。
  - 原 `v0.27.14 → v0.27.16` 健康体检非阻断技术债（**D-01** `transcribe.py` 无状态精修阶段生命周期抽离、**D-02** `audio_proc.py` FFmpeg 编解码管道生命周期去重、**D-03** `platform_linux.py` 通知服务退避期关闭意图保留与独立退避/ID 复用修复）已于 `v0.27.17` 全部清零移出待办。
  - **`v0.28.0` 双模型阶段健康体检择机跟踪项（非阻断 · 按事件触发）**：
    - **Win32 私有 ACL 原语与 Windows 替换重试经 `py-zerokit` 上游统一（已于 `v0.29.5` 正式发布）**：已同步上游 `py-zerokit 0.3.1`（新增 `private_fs.py` 并在 `atomic_io.py` 公开 `replace_file()` Windows 替换重试原语），将 `_os_compat.py` 与 `openai_oauth.py` 的私有目录/文件创建、属主核验、只读 DACL 检查与原子替换重试全部收敛至 `_vendor/py_zerokit`，彻底消除双份 Win32 SID/DACL 实现与 `_os_compat.py` 对 `_zerokit_atomic_io` 私有符号的访问，同时移除 `openai_oauth.py` 独立 `ctypes` 依赖并将 Windows OAuth 凭据与锁文件升级至受保护私有 ACL（保持 `openai_oauth.py` 独立零业务依赖边界，不直接 import `_os_compat`）。
    - **`_os_compat.py` 本地 CLI 发现簇迁出至 `local_cli.py`（已于 `v0.29.2` 正式发布）**：已将本地 CLI 发现、Store 包版本排序与 npm `cmd-shim` 解包器（28 个符号）整体迁出至独立 `local_cli.py`（零 re-export 兼容壳，锁定单向 DAG 依赖 `local_cli -> _os_compat`），使 `_os_compat.py` 回归窄 Layer-4 OS 原语。
    - **`CodexCliRefiner._run_app_server_session` 下次协议变更时顺手局部减法**：公共 Worker 基类统一延后至新增 `claude` 等第 3 条本地 CLI 渠道前再抽取；`codex-cli` 协议层仅留待下次改动 `codex app-server` 协议时，顺手提取可选配置拒绝分类纯函数并收敛重复的 JSON 行读取/工具拦截循环。
    - **Windows CI 跨平台测试纪律**：原生 Windows 不执行的 POSIX/WSL 专用路径（如 `FfmpegWavRecorder` / `platform_wsl`，模块导入本身仍保持跨平台兼容）在测试侧使用 `skipIf` 隔离，不为迁就 Windows CI 向不会在原生 Windows 执行的生产代码追加兼容分支。
    - **超 7 天活跃会话清理路径的进程探测瞬态故障三态区分（已于 `v0.29.2` 正式发布）**：已为 `prune_stale_session_registry()`（`session_registry.py` / `_os_compat.py::probe_windows_cli_process`）补齐跨平台三态判定（`alive` / `dead` / `indeterminate`）——Linux `/proc/<pid>` 非 `ENOENT`/`ESRCH`/`ENOTDIR` 的权限或 I/O 错、Windows `OpenProcess` 资源错（如 `8`/`1450`）与 Toolhelp 中途截断快照（非 `ERROR_NO_MORE_FILES`）及创建时间/`perm` 瞬态失败、macOS `ps` 超时均判为暂无法核实并跳过本轮删除，仅对确认死亡（含 Linux `Z`/`X`/`x` 僵尸进程）或 PID 复用/身份不符条目执行清理；同时收紧三端路由查询与排他保护（Linux 拒绝 `cmdline` 缺失/读失败/空值，识别并拒绝 `/proc/<pid>/stat` 的 `Z`/`X`/`x` 僵尸态及 `stat` 瞬态读取错误并校验 UID，同时兼容无 `stat` 文件的轻夹具；TTY 路径不走 `ps` 预筛选且本地无标签 TTY 与远端 `agy` 锁主瞬态读错均保持 `owner_unverified` 阻断全局回捞；本地与远端 Claude 排他集合均保留瞬态探测失败条目防跨窗误认领；macOS/非 `/proc` 校验同用户交互式 CLI 身份并在主路由与 `tmux`/回退路径贯通复用 `pid_state_cache` 且对缓存 `'alive'` 命中补零子进程实时存活复核；Windows 经 `verify_windows_cli_process` 仅放行 `alive`）。

#### `v1.0` 正式版日常长稳签收（Production Readiness Gate）

`v1.0` 不预设硬性时间表，待当前已发布基线（`v0.10.0`–`v0.29.x`）核心能力在真实日常高频口述中完成长稳验证、满足以下四项准入标准后正式打标：

1. **外部用户零门槛开箱**：仅配置任意单一支持语音转写的主流渠道 API Key（可自动搭配本地 CLI 登录态或独立二阶段凭据），即可通过 `init` 与 `doctor --ping` 完成体检并稳定投入日常使用。
2. **全场景安全投递与零串台**：本地终端、跨机 SSH 远端 Linux、主流桌面 IDE、普通桌面 GUI 应用与远程桌面自动让行均长期稳定运行；跨场景上下文严格隔离，系统剪贴板零意外污染，全链路严守不自动发送回车。
3. **高保真精修与操控韧性**：跨句中途改口消解、中英技术术语还原、长静音稀疏底噪抗幻觉与抗指令劫持稳定达标；长会话前缀缓存高效命中；支持在途即时取消、连发并发保序落字与失败/取消录音无损 `retry`。
4. **三端平台桥接与三端 CI 长稳无回归**：macOS `mac_shim/*.swift`、Windows/WSL2 `win_shim.ps1` + `win_shim/*.cs` 与 Linux GNOME/KDE 自检及打包完整性校验持续通过 Linux / macOS / Windows CI 门禁，单实例锁、异常自愈与 `0600` 隐私脱敏契约经连续日常长稳运行零回归。

#### 远期可选扩展赛道（按实际需求演进）

- **更多生态工具上下文接入**：在保持零第三方依赖与只读明文解析边界的前提下，按需跟进新兴主流 CLI / 桌面 Agent 的会话日志结构与标题协议（`v0.27.7` 已先行整合多 Agent `REGISTRY_CLIS` / `ALL_CLIS` 与 `_publish_terminal_session()` 公共路由基座）：
  - **OpenCode（已暂停强合 · 待改走插件钩子路径）**：无钩子标题/进程启发式路由在 `session_ctx.py` 中复杂度失衡，已暂停直接合入主干；后续优先评估基于 OpenCode 原生插件钩子的精确路由，并复用已验证的只读 SQLite 读取核心；
  - **Cursor / DeepSeek Harness（前期调研已记录待办条件）**：Cursor 待实装环境获取真实 transcript 样本后再推进评估；DeepSeek Harness 待官方提供稳定 TUI/会话标识与 `zstd` 零依赖读取方案后再推进。
- **配置热加载（F2 · 已裁剪 / 列为 Non-goal）**：`personal.txt` 与 OAuth 凭据已支持轻量热加载、`restart` 已有录音与在途避让；全量配置热加载会破坏跨线程 `Config` 不可变假设且带来多模块状态重置与并发切换复杂度，明确裁剪不予实施。
- **ChatGPT OAuth 无浏览器 / Device Code Flow 跨机登录认证调研（远期 · 低优先级）**：面向 SSH、无头 Linux 与 CI 远端验收等本机无图形浏览器场景，调研在官方 OpenAI OAuth 协议支持范围内提供 Device Code Flow 或跨设备授权流（打印登录链接与设备码，在其他设备完成授权后回填凭据，继续严守独立 `0600` `<app_home>/auth/chatgpt.json` 存储与绝不读取 `~/.codex/auth.json` 红线）。
- **跟踪 ChatGPT 订阅 OAuth（`/v1/responses` 或 OpenAI API）及 `codex-cli`（`app-server`）开放订阅内语音转写（长期追踪）**：`codex-cli`（`app-server`）原生音频单跳路径已于 `v0.29.0` 正式落地（默认 `gpt-6.3-astra`），现持续跟踪官方 ChatGPT 订阅 OAuth `/v1/responses`（当前传入 `input_audio` 仍返回 `subscription_sharing_unsupported_capability`）与轻/中量模型（Terra / Sol）开放 `audio` 模态的进展，以进一步降低订阅额度消耗与单跳延迟。
