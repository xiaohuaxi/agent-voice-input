# 产品演进路线图（ROADMAP）

> **当前已发布基线**：`v0.33.4`（2026-12-31；`v0.33.4` 落地生产链路策略/安全/拒答零重试与线程隔离加固及实弹评测停批熔断：在 `http_retry.py`、`llm_common.py`、`refiner.py`、`refiner_responses.py`、`asr_providers.py`、`refiner_codex_cli.py` 与 `refiner_agy.py` 收口窄匹配策略分类（`is_policy_block_http_error`、`"content_policy"` HTTP 分类、`extract_http_error_fields` 与共享 `detect_policy_block_reason`），覆盖 Responses 非 200（含顶层与 `detail` 错误码保留）及 SSE `response.failed`/`refusal.*`/`content_part.added`/`.done`/`output_item.done`/`incomplete` 拒答路径、Gemini `promptFeedback`/扩展 `finishReason`、OpenAI 兼容与百炼 `message.refusal`、`codex-cli` 策略/拒答轮次与 JSON `additionalDetails` 以及 `agy` 扩展拒答停止与 RPC 策略错误，全路径严格零重试并丢弃/驱逐受污染 CLI worker 与线程且不污染 `config_error` 状态；在 `voice-eval` 套件 `bench_refiner.py`、`eval_recordings.py`（同时硬锁 `refiner.fast = False`）与 `e2e_system.py`（含观测代理共享中止透传）补齐统一策略停批熔断、脱敏 `stderr` 告警、报告标注与非零退出；`v0.33.3` 落地双端单次麦克风启动期软自愈与 `startup_reopen_count` 稀疏诊断字段：Windows/WSL2 WASAPI 在既有 `WasapiStartupFirstFrameTimeoutMs = 6000L` 预算内新增无 `Thread.Sleep`、可中断 `150ms` 退避的单次原位软重开（`1800ms` 探针、需 `remaining >= 1650ms` 且 `initialDeviceId` 非空，仅在非 loopback / `initHr == 0` / `!initInactive` / 0 字节 PCM 时重建全部 4 个 COM 对象并重取默认采集端点，不动中段 `wasapi_stream_stalled` 常量）并补齐无头 `RunWasapiStartupReopenSelfCheck()`；macOS `avfoundation` 在 `MacOSPlatform.start_recording()` 内新增单次软重开（`FfmpegWavRecorder` 零改动，Attempt 0 活流全零降级且共享 `overall_deadline` 剩余 `>= 2.5s` 时经 `0.4s` 合并宽限、无锁实时 CoreAudio/权限复查与突发全零快跳自愈，保护慢启动蓝牙耳机并跳过 `not_determined`/远端/无头/loopback/复用替身），收口全部 4 类启动重开竞态并为按名唯一解析的非默认设备启用锁 UID 断连检测；全链路新增稀疏数值白名单字段 `startup_reopen_count` 覆盖起录成功与失败路径，并扩展 macOS 全零 `mic_no_stream` 诊断文案保留既有 TCC 指引同时提示耳机连接/静音状态；`v0.33.2` 消除口述中途 CLI 退出/恢复标题切态触发的误判 `session_conflict` 与 600s 僵尸 `same_window_away` 延迟粘贴槽：在 Python、Ghostty JXA、Swift `mac_shim` 与 PowerShell `win_shim.ps1` 四端新增无状态仅守卫态 token 等价函数，对称放行 8-hex ↔ 20–36 位 RFC 4122 UUIDv4 前缀对且保持底层 `session_tokens_match`/路由/UUIDv7 碰撞防线与零新增 RPC/argv 参数不变，并接入全平台投递守卫及 macOS 三处源窗归属竞态校验；将已核实同 Ghostty `surface_id` 及同 TTY/同 `tmux_pane` 的会话切换解耦为独立 `"session_conflict"` 跳过延迟入槽并展示双语 `"✓ 已复制(会话已切换)"` / `"✓ Copied (session switched)"` HUD；在 `PendingDeliveryMailbox` 落地兼容槽复查、队头变更原位重键、全存活项校验、标准 `TargetKey` 冲突 `slot_key_conflict` 闭环拒绝、同 token 严格 `slot_cli` 与别名对 `eff_cli` 分治契约、多槽别名歧义拒绝与同 UUIDv4 跨 Ghostty surface 放行，以及 `macos_tmux` 豁免外层 `AXTitle` 硬拒绝；`v0.33.1` 修复 macOS `mac_shim` `CGWindowList` 瞬态微浮窗翻转 `hwnd` 与 HUD/AX 选窗边界：在 `WindowProbe.swift` 合并单一 `CGWindowListCopyWindowInfo` 扫描与共享 `isPrimaryWindowBounds` 门控（有限正宽高、`min(w, h) >= 40`、`w * h >= 10_000`）及可见性校验（`windowNumber > 0`、`alpha > 0.01`），阻止红绿灯悬停提示、输入法浮窗等 `L=0`/`L=3` 微浮窗在口述中途翻转 `hwnd` 触发误判 `focus_changed` 或锚错 HUD，并按调用方拆分全小窗回退语义——`queryFrontmostWindowNumber`（`L=0`）回退至最大可见有效 `L=0` 窗（同面积 Z 序优先）而仅剩不可见或零/非法尺寸壳时返回 `0`（`positive -> 0` 触发焦点漂移持久写板，`0 -> 0` 同应用无窗粘贴契约不变），`queryCgFrontmostWindowMatch`（`L=0...3`）禁用小窗回退使 HUD 回落鼠标所在屏，`queryWindowAxFrameOffMain` 复用同门控防微弹窗污染 `FrontmostWindowFrameCache`；`v0.33.0` 落地纯内存 5 槽 `copy-last` 恢复安全网并将 macOS 剪贴板恢复与连发静默窗升至 `2.5s` 及 `.currentHostOnly` 隔离：新增 `RecentDeliveryBuffer`（5 槽、每槽 `256 KiB` UTF-8、无 TTL、零落盘、含密与超限墓碑防静默错贴前槽，排除自检/演练/纯内联热词指令/取消与失败）、`copy-last [N] [--list] [--print]` CLI 与异步写板 IPC（单写者锁、`0.25s` 余量 `deadline` 透传、提交前断连/超时守卫、三端桥接剩余预算钳制、Linux X11 提交前保剪贴板备份、Windows/WSL2 预拉起桥接与 `PendingDeliveryMailbox` 防重投去重）及首条 `>= 60s` 模拟粘贴一次性 HUD / `status` 计数 / `retry` 空态引导；macOS 异步剪贴板恢复与连发 settle 窗由 `1.2s` 升至 `2.5s` 覆盖 AppKit/Electron 冷路径读板，并对瞬态写板/恢复切换 `prepareForNewContents(with: .currentHostOnly)` 阻断通用剪贴板跨机广播；`v0.32.5` 修复 macOS `deferred_paste_direct` 瞬态焦点/输入干扰误撤槽问题并对齐 Windows/WSL2 语义：Ghostty 与 `tmux` 通道在 settle 后窗口遇非前台、跨应用切换（含未漂移瞬态 `hwnd=0`）、鼠标/修饰键按下、按键活动或 `transient_busy` 时返回 `"retry_later"` 保槽重试而非永久撤槽，同时保持本目标 `multi_instance`、Ghostty 实时 `AXTitle` `session_conflict`（优先于并发按键活动）与本窗 `target_ambiguous`/`origin_drifted` 严格永久撤槽及 `tmux` 离窗优先，补齐 `MacOSPlatform.deferred_paste_direct()` 的 `on_consumed_fallback_ids` 透传防锁序反转与手动 `Cmd+V` 漏撤槽，并在 `PendingDeliveryMailbox` 新增受限枚举白名单（`ALLOWED_DEFERRED_PASTE_DETAILS`）`on_detail` 脱敏子原因日志与按 `(seq_id, detail)` 去重；`v0.32.4` 补齐单跳音频 HUD 与长口述上限体验：纯单跳模式新增紫色胶囊 `"◈ 识别精修…"` / `"◈ Refining audio…"`（复用 `"refining"` 态、零原生 shim/内部状态语义改动），`codex-cli` 在有 `ffmpeg` 时单段上限升至 `610s`（`32 kbps` MP3）且对 `>180s` MP3 预压缩失败回退 WAV 的单片与串行多片原位重切至 `180s`（保完整 `latency_ms`、单次跨片含密即时退订与分片统计），上调 `>60s` 单跳超时缩放至 `max(base, 60s + 0.25 * audio_sec)`，并在 `diag.jsonl` 与 `diagnose --json` 新增按原始片序记录的逐片耗时 `asr_chunk_ms`；`v0.32.3` 完成热词链路体检收口与纯减法精简：全热词链路统一 `normalize_hotword_key` NFC 身份键、补齐 `remove_term + add_alias` 防误删冲突拦截、收敛单一公开 `format_inline_hotwords_toast` 与 `parse_reject_reason_codes` 消除跨模块私有导入与双阶段重渲染漂移、单向四步截断瘦身与 `has_mutation`/`_insert_term_with_guardrails` 去重，并基于 `_SendGate.sent_at` 消除 `test_batch_a_reliability` 写线程发送预算竞态，`prompts.py` 0 改动；`v0.32.2` 为纯减法结构精简：删除无生产调用的 macOS 布尔探测兼容壳 `_darwin_is_unhooked_session_live`、收窄 `remote_ssh._terminate_and_reap_proc` 参数面至 `ChildProcessTree`、精简 `_remote_probe` 冗余参数透传并保留 `AVI_DISABLE_HOST_RUNTIME_DIRS=1` 隔离契约，行为严格等价；`v0.32.1` 承接未发包的 `v0.32.0` 正式发布，零提示词成本落地内联语音词库二期体验基建：全链路中英双语 Toast 与 `not_found`/护栏精细反馈、非致命跳过由 15s 居中红警修复为非居中琥珀态 `"refiner_fallback"` 与并发 `copied` 保护、Windows/WSL2 独立 CLI `ui_culture` 透传，以及 CLI/模板/双语指南/README 可发现性补齐，并将 `test_batch_a_reliability`、`test_long_running_resilience`、`test_ssh_remote_v011` 中紧墙钟 `sleep` 竞态全面改为确定性事件门控；`v0.31.1` 在 `decode_audio_bytes_to_wav` 新增纯标准库 `ogg_opus` RFC 3533 §4/§6 页边界完整性前置校验，拦截截断末页、缺 EOS、序号跳号、复用序列号串联、数据页后迟到 BOS 及 EOS 后尾随垃圾，避免 FFmpeg 静默丢音；`v0.31.0` 新增内联热词 `set_case` 原位改大小写指令（保留 `!` 置顶、`<-` 别名与行内注释）、口语词库称谓统一映射与防代码讨论误触发提示词优化、`folded_remove_add` / `conflict` / `\!` 防误删与诊断护栏，并修复 Stage 1 Pass 2 个人溢出词大小写覆盖；`v0.30.1`–`v0.30.11` 完成双模型体检、正则线性化、子进程 UTF-8 与 macOS 只读 `osascript` 可取消进程组隔离、跨四端 58 条共享标题契约向量、原生 Windows 远端 SSH 探针与进程组回收、`transcribe_audio()` ASR 生命周期清理及 `codex-cli` ASR `doctor`/HUD 提示加固，新增两项 AST 静态红线、原生 Windows CI `78/87` 模块扩面与防静默跳过双门禁，收口 macOS 显式标题 `ps` 超时三态与单 PID `partial` 缺正证据 `fail-closed`、SSH 路由隔离与唯一性判定、扫描/SSH/休眠/`handle_cancel` 异步落盘测试稳定化，升级全部 10 类高代价终态失败至 23 态居中 `15s` 告警、空闲/管线态即时清屏、双向防覆写保护、HTTP `402`/明确欠费 `billing` 独立零重试分类与 `daemon.log` 纯白名单脱敏诊断行，并修复 `webm_opus` 受限解码非单调 DTS 误杀，`0.30.6` 与 `0.30.8` 未发包至 PyPI / GitHub Release、分别由 `v0.30.7` 与 `v0.30.9` 承接；完整变更记录见 [CHANGELOG.md](CHANGELOG.md)；版本号与 PyPI / GitHub Release 实际对外发布严格 1:1 绑定，未发布能力按里程碑组织而不预锁小版本号）
>
> **工程规范与核心架构文档**：[AGENTS.md](AGENTS.md) · [docs/architecture.md](docs/architecture.md) · [docs/architecture/daemon-and-pipeline.md](docs/architecture/daemon-and-pipeline.md) · [docs/architecture/platform-bridges.md](docs/architecture/platform-bridges.md) · [docs/architecture/context-routing.md](docs/architecture/context-routing.md) · [docs/architecture/refiner-and-caching.md](docs/architecture/refiner-and-caching.md) · [docs/architecture/hotwords.md](docs/architecture/hotwords.md)

本文档定义 `agent-voice-input` 的待拍板与真机验收清单、工程不做边界、当前活跃演进与实证基线、`v1.0` 正式版准入标准，以及已发布里程碑归档。

---

## 待维护者拍板与真机硬件验收清单

### 待维护者拍板（产品与契约决策）

| # | 议题 | 待拍板的核心取舍 | 当前状态 |
| --- | --- | --- | --- |
| D1 | **内联热词混合句心智预期** | 前半句向对话对象澄清错字 + 后半句附带记词库时，现行 `H0` 保留澄清正文并仅剥离记词从句（N=120 实证零误吞）；需定是否维持现状或补充提示文案/交互引导。 | 维持现行 `H0` |
| D2 | **非 Coding Agent 阶段二（日常热词与轻量蒸馏上下文）** | 是否启动跨模型方案共议，敲定淘汰边界重叠、定期异步蒸馏与个人日常热词的存储及隐私边界。 | 暂缓，先稳基建 |
| D3 | **下一阶段新渠道与生态 Agent 优先级** | 拍板优先立项顺序：`refiner.provider = "claude"`（本地无工具精修）、OpenCode 原生插件钩子路由，还是等待 Cursor / DeepSeek Harness 样本就绪。 | 需求驱动 |
| D4 | **Windows/WSL2 `ClipboardGuard.cs` 延迟渲染防阻塞（Wave 4）** | 在隔离 Windows 11 构造真实慢延迟渲染剪贴板后，于「隔离钩子线程」与「可终止读板子进程」之间拍板。 | 暂缓专项 |
| D5 | **远期分发与无头/自启边缘契约** | 是否排期 Homebrew tap / Scoop、ChatGPT OAuth Device Code Flow 跨机登录，及原生 Windows 非默认 `AGENT_VOICE_INPUT_RUNTIME_DIR` 开机自启绑定契约。 | 低优先级待定 |

### 人工真机硬件验收（3 项）

1. **macOS 蓝牙耳机起录死区主观听感**：在已授权图形终端用蓝牙耳机实测：① 慢切态超过 `1.0s` 才显过渡 HUD、常规 `~625ms` 冷启无过渡闪烁，建链切红点后句首否定词零吞音（含 `beep=True` 下 `Tink.aiff` 不诱发首字幻听）；② 连续短间隔热链 `< 1.0s` 无闪烁且 `startup_deadzone_ms ≈ 0`；③ 静音麦/TCC 全零 `1.2s` 降级放行、`~2.25s` 弹 `all_zero` toast 与短录 `mic_no_stream`。
2. **双端物理合盖待机（Sleep / Modern Standby S0ix）与休眠（Hibernate）唤醒长稳**：在 macOS 与 Windows / WSL2 实机覆盖多次合盖与唤醒周期，验收钩子/CoreAudio 自愈、过期 OAuth 与连接池无阻塞恢复，以及 `tap_toggle` 录中遇唤醒自动停录零双提交。
3. **原生 Windows ChatGPT 桌面端 GUI 与 Ubuntu / Kubuntu 26.04 LTS 实机冒烟**：在原生 Windows 补验 ChatGPT/Codex 桌面端 GUI 端到端路由与落字；待具备 Ubuntu / Kubuntu 26.04 LTS 实机后补验 GNOME 50 / Mutter 50 与 Plasma 6 / `kglobalacceld` 下 `wl-copy` 剪贴板、全局快捷键与 `gdbus` 通知卡片。

---

## 一、工程设计原则与不做边界

### 1.1 核心准则：重鲁棒性、反过度工程化

项目始终坚持**零第三方 Python 运行时依赖**（仅依赖 Python `>= 3.10` 标准库、宿主机 `ffmpeg` 及三端平台原生桥接）与**规模匹配运行边界**，明确划定以下架构红线：

- **精修输出契约保持纯文本直出，不上 `json_schema` 结构化输出**：语音精修本质是高保真序列编辑而非结构化抽取；JSON 转义带来换行/引号失真、额外输出 Token 与跨渠道参数漂移，且无法阻止模型在字段内直接回答用户提问。坚持**纯文本输出 + `<asr_draft_to_clean>` / `<task_reminder>` 三明治指令边界**。
- **精修提示词治理坚持一套统一真身**：所有精修渠道与模型共用同一套提示词真身，避免多套提示词漂移；按单模型分叉专属提示词仅作备选预案，启用前须经维护者明确批准（`agy` 原生系统层门控尾注例外见下文实证记录）。
- **统一家目录底座与个人热词存储/投影解耦，绝不让未确认的单次猜测直写 `hotwords/personal.txt`**：配置、凭据、个人热词与本地归档统一收敛于 `~/.agent-voice-input/`（受 `AGENT_VOICE_INPUT_HOME` 覆盖，支持 `hotwords/` 软链同步与默认全忽略仅放行 `hotwords/` 的 `.gitignore`，仅在主目录首次初始化且文件不存在时创建）。个人热词采用扁平单文件（支持 `!` 置顶与 `<-` 误听别名），与运行期双轨投影解耦，防止脏词自激污染窄配额 ASR 渠道。
- **桌面 GUI 适配抓大放小，不碰编辑器私有持锁状态库与无障碍 DOM 抓取**：仅复用前台窗口进程/Bundle ID、窗口标题、macOS `AXDocument`、同构明文会话日志及 AGY/Codex/Grok Bot 只读会话索引。**明确不做**：不读取 VS Code / Cursor 运行期持锁且易变的 `state.vscdb`，不对聊天/IM/浏览器遍历无障碍组件树抓取聊天正文。
- **跨机 SSH 桥接坚持无状态探针**：本地宿主机独占守护进程与音频/密钥管线；远端 Linux 仅通过复用 SSH 执行轻量无状态只读探针，**远端零常驻后台服务、零开放监听端口、零云厂商凭据落盘**。
- **单进程守护、被动旁路监听与默认绝不自动回车**：在途取消与有界并发精修保持本地单进程架构，不拆独立通信 Worker 子进程；双端键盘钩子纯被动旁路（不吞键、不改写事件流），远程桌面自动让行；全场景**默认只粘贴、绝不自动发送 `Enter`**。

### 1.2 自动化验证分级：最大化自动闭环 + 薄人工真机卡点

1. **第一级：自动闭环门禁（主力签收基线）**
   - **离线单测与分层纯分支覆盖率门禁**：`python3 scripts/check_coverage.py --require-branch`（含 `ResourceWarning` 检查、SQLite 零干扰门禁及 `tests/test_arch_boundaries.py` 架构与 AST 红线——含 `subprocess` 文本模式显式 `encoding=` 与跨平台核心禁裸调 `os.killpg`/`os.getuid`/`os.geteuid`）；原生 Windows CI 运行 `scripts/run_windows_ci_tests.py`（当前 `79/88` 模块，配 `WINDOWS_CI_TEST_MODULES` / `POSIX_ONLY_TEST_MODULES` 精确互补门禁、逐模块 `MAX_SKIPPED_BY_MODULE` 跳过上限与 `ran < discovered` 防静默跳过硬门禁）。
   - **原生 Shim 与跨端标题契约离线自检**：macOS `mac_shim --self-check`、Windows `win_shim.ps1 -Mode self-check` 与跨四端 58 条共享终端标题契约向量（CI 环境下对缺失 `powershell.exe` / `swiftc` / `osascript` 强制 fail-fast 禁静默跳过），在无声卡、无全局钩子权限的 CI 环境中验证编译、状态机、粘贴路由与标题解析一致性。
   - **隔离全链路自检与时间点回放基准**：经 `.agents/skills/voice-eval/` 在独立运行目录与隔离 `AGENT_VOICE_INPUT_HOME` 下验证真 ASR、前缀缓存、并发保序落字与 `0600` 隐私脱敏契约；回放产物严格限定在仓外缓存目录，严禁入库。
2. **第二级：薄人工真机卡点**：仅在改动触及操作系统硬件链路、窗口焦点权限或跨机终端透传体感时，在自动门禁全绿后执行定向真机确认。

---

## 二、活跃演进事项与专项跟踪

### 2.1 历史问题挖掘与系统性举一反三（周期性基础加固）

基于全仓近 250 条提交历史归纳的 8 类高频故障根因模式（正则回溯、多端平行契约漂移、子进程编码与取消卫生、焦点/延迟粘贴竞态、外部存储演进韧性、Windows 私有原子写与线程回滚、CI 覆盖盲区、休眠自愈），在 `v0.30.1`–`v0.30.6` 完成首轮系统性反向全仓审计与闭环加固：

- **正则线性化与五端 `[@host]` 收口（`v0.30.1`–`v0.30.2`）**：修复 macOS `_TERM_DIM_RE`（1,000 字符空白 `~2.5s → <1ms`）与 `remote_foreground._strip_trailing_tags` 二次回溯，并全仓扫除剩余 8 处实测 `O(N²)` 正则热点（涵盖 `http_transport`、`session_ctx`、`inline_hotwords`、`workspace_agy`、`remote_foreground` 等），同步完成五端（Python / `win_shim.ps1` / `WindowProbe.swift` / `SelfCheck.swift` / Ghostty JXA）`[@host]` 解析单遍线性化与最坏输入回归单测。
- **子进程 UTF-8 编码与可取消隔离（`v0.30.2`–`v0.30.3`）**：全仓 21 处 `subprocess` 文本调用补齐 `encoding="utf-8", errors="replace"`，消除 `LC_ALL=C` / 非 UTF-8 locale 读取中文或 `·` 终端标题时的未捕获 `UnicodeDecodeError`；将 macOS 5 处只读 `osascript` 探测隔离至独立进程组（`start_new_session=True` + 50ms 有界分片可中断 `selectors` 排空 + `pg_lock` 统一回收）并将取消令牌透传至 `_OriginWindowProbe` 防孤儿进程，同时保住 3 处副作用投递与关停期已提交回退前景复核不受误杀。
- **多端终端标题契约与共享测试向量（`v0.30.2`–`v0.30.3`）**：修复 `app_scope` 托管标题清洗漏匹配 `[claude:#id8]`/`[§id6+]` 与五端 `[0:1]` 方括号 tmux 前缀漂移，对齐 `integrations/remote/remote-title-hook.sh` 尾分号与主机标签校验，并沉淀 **54 条跨四端（Python / Swift / PowerShell / Ghostty JXA）共享终端标题契约测试向量**（`tests/fixtures/title_contract_vectors.json`），根治手工维护 7 处同步点的长期漂移问题。
- **Windows 私有写盘、远端 SSH 加固、线程回滚、路由收口与 CI 扩面实证抓虫（`v0.30.2`–`v0.30.6`）**：将剩余 3 处持久化路径（`general_history_store.py`、`control_ipc.py`、`cli_setup.py`）收口至私有原子写与 `replace_file()` 共享冲突重试；补齐 `deferred_paste.py` 后台线程 `Thread.start()` 失败的槽位回滚与 `transcribe_audio()` ASR 资源 `finally` 释放；加固原生 Windows 远端 OpenSSH 路径解析、进程组回收（保活 `ControlPersist` 同时防挂起泄露）与 `codex-cli` ASR `doctor`/HUD 提示，统一远端/本地结构化标题解析并去重 `win_shim.ps1` 规则（共享标题向量扩至 58 条）；收口 macOS 显式标题 `ps` 超时三态 `fail-closed`、`_token_requires_unique_match` 跨模块唯一性判定与 `_remote_probe.py` `/run/user/<uid>` 运行目录隔离；将原生 Windows CI 矩阵由 67 模块逐步扩充至 **78/87 模块**，落地 `WINDOWS_CI_TEST_MODULES` / `POSIX_ONLY_TEST_MODULES` 精确互补门禁、逐模块跳过上限与 `ran < discovered` 防静默跳过双门禁及两项 AST 静态红线——扩面时直接抓出并修复 `workspace_agy.py` Windows 8.3 短路径 `~` 匹配缺陷。
- **周期性复盘触发原则**：每完成一个大阶段（约 3–5 个特性版本、新增平台/渠道/跨端解析器，或连续出现 2 起同类模式回归）后，对照上述高频根因清单执行一次系统性举一反三审计；修复后优先以**跨端共享测试向量或静态架构门禁**固化防线，避免点状打补丁。

### 2.2 上游生态与运行期实证基线（2026-12 刷新）

#### 上游 CLI 协议与模型能力探活基线

- **`codex-cli 0.180.0`（零漂移基线 · 持续追踪 `[experimental]` `app-server`）**：双模式（文本精修与原生音频单跳）只读探活通过；全部 16 项必选 `-c` 覆写、3 项可选抑制键（`sleep_tool`/`goals`/`tool_suggest`）及 4 步协议握手（`initialize`、`account/read`、`config/read`、`model/list`）零报错、零字段漂移、零自动裁剪。`model/list`（9 个非隐藏模型）中 `gpt-6.3-astra` 仍是唯一带 `audio` 模态的模型，`gpt-6.1-terra` / `gpt-6.2-sol` / `gpt-6.1-sol` 尚未开放 `audio`，现行单跳选模逻辑无需调整。后续升级 `codex-cli` 时继续按需核验上述协议方法、`-c` 弃用演进及轻量音频模型开放进展。
- **`agy 1.6.4`（`minimal` 思考档持续追踪）**：ACP 握手与 `systemPrompt.append` 能力正常；`gemini-helium`、`gemini-4-hydrogen`、`gemini-4-neon` 均仅暴露 `["low", "medium", "high", "xhigh"]`（向 `gemini-helium` 显式请求 `minimal`/`none`/`off` 均返回 `-32602`），最低可用档仍为 `low`，`refiner_agy.py` 映射逻辑无需改动。另留档：`initialize` 已声明 `promptCapabilities.audio = true`，后续若评估 `agy` 原生音频单跳可作为现成能力锚点。未显式指定 `refiner.model` 时继续保留零额外 RPC 的 `availableModels` 动态轻量回退以应对高频模型换代。

#### 诊断日志长期运行观测结案（1,440 条脱敏记录，覆盖 `v0.25.0`–`v0.30.1`）

| 观测专题 | 实证指标 | 结案结论与后续边界 |
| --- | --- | --- |
| **`AgyRefiner` 缓存与 175 KB 裁剪** | `<1m` 同会话续轮命中率 `96.5%–96.7%`，`0%` 未命中组绝大多数 `refine_init_ms=0` 且 `input_tokens` 单调递增；`175 KB` 裁剪触发 **0 次**（`ctx_chars` `p95=76.9K`、`max=98.5K`）；最长连续单会话 **113 轮 / 128K token** 延迟平缓且 `reasoning_tokens > 0` 为 `0/1,261`。 | **代码侧零缓存失效 bug**；**方案 B 远未触发，保持按需冻结**。留档非 bug 外部信号：`gemini-helium` 上游隐式缓存实效 TTL 显著短于 `gemini-4-hydrogen`（`2–3m` 命中 `34.0%` vs `83.1%`，单轮延迟高 ~0.6–1.0s），`<10K` tokens / `general` 窗口命中偏低，属上游缓存池策略特征。 |
| **百炼 `qwen3-asr-flash` 换行隔离** | `v0.26.0+` 180 条实机样本实现 **0 错误、0 重试、0 背词救援**（唯一 1 条非 `ok` 为 4.0s 空音正常走 `empty_asr`）。 | **正式结案**：主力 ASR 已切换为 `microsoft/mai-transcribe-2.5`（1,000 词原生 `keyterms`），无继续放宽百炼上限的诉求，维持现行保守 `150 词 / 1,800 字` + 换行隔离 + 救援兜底。 |
| **macOS `avfoundation` 起录死区** | 全量 869 样本 `startup_deadzone_ms`：`p50=300ms`、`p90=560ms`、`p95=680ms`、`p99=806ms`、`max=1,040ms`；全部 5 次 `startup_nonzero_timeout` 中 2 次精准拦截真全 0 故障、3 次为 880–980ms 边沿长死区后自然恢复出字。 | **无代码缺陷**；仅留顶部「人工蓝牙耳机主观听感」卡点验收。 |
| **`focus_changed` / `deferred_paste` / `inline_hotwords`** | 近期 `v0.29.4`–`v0.30.1` 全部 **14/14 次 `focus_changed`** 100% 触发 `deferred_paste`（13/14 切回自动补投、1 次主动取消、`daemon.log` 零告警）；`inline_hotwords` 全量零误触发、零异常。 | **正常闭环**：确认近期切窗比例系多会话长录音真实切窗，非 `v0.30.0` 标题升级引发的误判。 |

### 2.3 开放演进方向

1. **本地 CLI 订阅精修与零 Key 单跳音频演进**：
   - **`refiner.provider = "claude"`（规划中）**：待环境就绪后实测落地基于本机 Claude Code 的无工具纯文本精修渠道。
   - **零 Key 原生音频单跳长期观察（`codex-cli` 已于 `v0.29.0` 发布）**：持续跟踪：① `terra`/`sol` 等轻量模型开放 `audio` 模态及 ChatGPT 订阅 OAuth `/v1/responses` 放开 `input_audio`（当前仍返回 `subscription_sharing_unsupported_capability`）后的性价比演化；② 是否为 `codex-cli` 单跳配置较紧上下文上限（如 `8K–16K` token）压低大上下文冷切额度消耗；③ 运行期多渠道热切（含 `auto` 零 Key 单跳与 OAuth 登录间无重启切换）是否值得引入额外状态机复杂度。
2. **内联语音词库管理能力深度挖掘与体验打磨（差异化旗舰专项）**：
   - **二期进展（项 D 零提示词成本体验基建已落地）**：经三家跨模型共议收口，二期保持 `prompts.py` 与 `v: 1` 协议逐字节不变（0 字符 / 0 token 增量），落地双语 Toast（跟随 `ui.language` / WSL 宿主语言、拆分 `duplicate`/`not_found` 与全量细粒度跳过文案、英文 90 字符预算与 `set_case` 保目标拼写截断）、修复非致命护栏误触居中红色致命告警（改走既有非居中琥珀警告态 `"refiner_fallback"`，零新增原生 shim 状态，严守 15s 终态居中告警防抢占）及指南/README/`hotwords list`/`init`/`personal.txt` 模板可发现性补齐。
   - **条件触发池（二期暂缓，仅获实机需求证据后重开）**：
     - **`pin_term`（一句话置顶 `!`）**：主力 ASR 已切至 OpenRouter `microsoft/mai-transcribe-2.5`（1,000 词），窄配额挤词不再高频；仅在真实使用或 dormant 复盘中反复出现窄配额语音置顶强需求时重开（优先仅评 `pin_term`，撤顶留给 CLI/手改），且重开前须先独立完成提示词等价瘦身并满足净增量 `<= 0` token（硬顶 `<= 3,350` 字符）与双通道对抗门禁（误触发 `0`、误吞 `0`、协议泄漏 `0`）；
     - **纯指令后无读音追改（场景 C）**：不引入 `<recent_hotword_edit>`（防持久线程历史残留与 180s 近因误吸附），持续观察实际口述痛点；
     - **词库指令目标字形/意图不明确时的克制反馈**：当前协议在目标字形存在客观二义性或意图不明确时按 `never guess` 安全回退为纯文本（不发标签、静默贴出），守住「纯清洗器不与用户对话」与「YES/NO 二元零误触发」两条护栏；仅当真实使用中反复遇到口述改词库静默回退痛点时，再按「有限枚举码 + 固定本地提示文案 + 不吞正文（严禁自由生成对话解释）」的克制形态立项评估，并须经跨模型共议与双通道全量对抗门禁验证。
   - **护栏红线**：严守提示词精简与 `0` 误触发 / `0` 误吞句硬红线，后续若触及提示词改动须经双通道（`gpt-6.1-terra` 与 `gemini-helium` 各自独立达标）全套对抗评测验证后再合入。
3. **非 Coding Agent 个人日常热词、轻量上下文与内联指令演进**：
   - **阶段二（日常热词与定期蒸馏上下文 · 暂缓，待跨模型共议收敛）**：延续「同一用户一致性优先于按好友细粒度隔离」「淘汰边界重叠 + `10K` 封口块淘汰前幂等异步蒸馏」「严格本机显式开关与防跨场景串台」三条设计基线，待基建稳定后共议定案；远期再按需评估未提词库的隐式听写纠错旁路学习（Arm C-Mixed）与二期精修备忘。
   - **内联热词混合句体验权衡**：现行 `H0` 经双渠道 × 3 臂 × 20 样本 = 120 次受控回放验证全部硬门禁零违规（误触发 `0/102`、误吞句 `0/102`、协议泄漏 `0/120`、思考膨胀 `0/120`）；纯指令句仅改词库、纯错字澄清完整保留、混合句剥离记词从句并保留澄清正文。后续择机讨论是否优化提示文案以贴合新用户心智预期。
   - **项目级热词（`~/.agent-voice-input/hotwords/projects/<slug>.txt` · 延后）**：已完成设计评估（`@match path=` / `@match remote=` 自包含匹配），暂不实施；**安全红线**：绝不自动加载陌生或远端业务仓内未授权热词文件（防 Prompt Injection），仅允许经 CLI 显式确认导入。
4. **多渠道声学/缓存回归门禁与模型持续跟踪**：
   - **多渠道真实缓存回归门禁**：凡改动精修消息结构、角色分配、分块边界或缓存断点，均须在仓外复测多块增量续写、`< 50K` 单块增长、词表热更恢复与 `agent`/`general` 分列命中率，并持续跟踪公开 `api.openai.com` `/responses` `< 50K` 尾块读写策略与火山方舟等渠道 `prompt_cache_key` 表现。
   - **真音频定向补测**：依托仓外隔离时间点回放基线，按需补测原生 Gemini 单跳路径、新一代低延迟模型，以及 Stage 1 动态词（`.agents/skills` 技能名置顶 + 8 席文件词干限额）在豆包 / 百炼 / Whisper 下的声学配对 A/B 收益。
5. **生态 Agent、桌面端与平台可选扩展赛道**：
   - **新兴 CLI / 桌面 Agent（基于 `v0.27.7` 公共路由基座）**：**OpenCode** 暂停无钩子启发式强合，后续改走原生插件钩子路径并复用已验证的只读 SQLite 读取核心；**Cursor** 待获取真实 transcript 样本后再推进；**DeepSeek Harness** 待官方提供稳定 TUI 标识与 `zstd` 零依赖读取方案后再推进。
   - **桌面版全新空会话 0 轮关联防线**：Antigravity 2.0、Claude Desktop 与 ChatGPT/Codex 桌面端新建空会话在生成标题/ID 前保守不绑定代码仓；实测 AGY 2.0 切回 `No Project` 时 `AXURL` 仍残留旧项目参数，若后续探索 0 轮探测须专门防假阳性。
   - **外部免费语音输入法协作（方向 A 留档）**：三家 Hook（Claude Code / Codex / Antigravity）均不支持原地改写用户原消息；仅保留零 LLM、零 API Key 的 `SessionStart` 精简词表 + `UserPromptSubmit`（Claude/Codex）精确 `<-` 误听别名注入思路，待先用 20–30 条真实外部听写样本验证净收益后再评估。
   - **原生 Linux 明确延后项**：X11 单键 PTT（`XQueryKeymap`）与 `evdev`（避开 C-ABI 常驻进程与 `input` 组安全面）、GNOME Shell Wayland 活动窗口扩展、KDE Wayland 非 `tmux` 前台只读探测（待免自写 D-Bus 线协议与临时 KWin 脚本的标准途径出现再议；不规划 `wtype` 自动注入）以及 Linux 桌面 GUI Agent 应用绑定。
   - **分发与边缘契约**：Homebrew tap / Scoop、ChatGPT OAuth 无浏览器 Device Code Flow 跨机登录调研（仍严守 `0600` `<app_home>/auth/chatgpt.json` 与不碰 `~/.codex/auth.json`），以及原生 Windows 非默认 `AGENT_VOICE_INPUT_RUNTIME_DIR` 开机自启绑定契约。

### 2.4 条件触发型技术债与架构锁定（按事件触发，不为空构而重构）

- **Windows / WSL2 `ClipboardGuard.cs` 同 STA 主线程同步读板阻塞（Wave 4 专项 · 暂缓）**：当前在承载 `WH_KEYBOARD_LL` 的 STA 主线程同步调 `GetClipboardData`，外部应用持慢延迟渲染剪贴板时有触发 `LowLevelHooksTimeout` 的结构风险；因 Win32 `OpenClipboard` 为全局互斥锁，留待隔离 Windows 11 实测对比「隔离钩子线程」与「可终止读板子进程」后再拍板。另注：Linux X11 `xclip` 读回比对与写回间无原子序列号，列为 X11 平台固有微窗口边界。
- **Windows / WSL2 与 Linux X11 剪贴板恢复窗口按实证跟进（当前维持 `1.2s`）**：macOS 已因实测 AppKit 菜单冷路径 `+1609ms` 读板超窗将恢复窗口升至 `2.5s` 并启用 `.currentHostOnly` 隔离；Windows/WSL2（全量走剪贴板无直投通道）与 Linux X11 在未出现同类 Electron/应用实证超窗前维持 `1.2s`，避免放大连发等待与手动误贴窗口；后续若任一平台出现实证超窗再按需上调，届时 **Linux X11 须同步在 `_ensure_settled()` 之后重锚/顺延 `eff_deadline`**，防止连发 settle 等待挤占 `LINUX_DELIVER_BUDGET_SEC=5.0s` 中的修饰键释放预算。
- **精修消息角色与长上下文护栏锁定**：
  - **锁定角色教训**：`OpenAIResponsesRefiner`（`store=false`）实证仅同步索引前置 `role="developer"` 块做前缀缓存（`~91%` vs `role="user"` `0%`），调整消息角色前须先核实上游行为；
  - **`AgyRefiner` 方案 B（按需冻结）**：仅当真实长会话冷启动/重建频繁触发 `175 KB` 方案 A 裁剪且离线回放证实被裁旧术语实质影响纠错准确率时启动（同 ACP 会话 `<175 KB` 分批预注入 + 录音期预热），验收门槛为末尾草稿哨兵 `100%` 存活、旧术语召回有可观测收益、停录出字延迟不恶化、取消/切窗零错绑；
  - **超长上下文与无限轮次观察**：继续按实测观察跨渠道 `refiner.context_max_chars`（默认 `200K`）在轻量 Flash 模型上的指令遵循度与尾延迟，以及 `AgyRefiner` 默认 `session_max_turns = 0`（`general_history` 保留 60 轮上限）的超长历史增长。
- **会话路由、桥接与本地 CLI 局部收敛热点**：
  - **启发式终端/SSH 路由不强行重构为统一引擎**：仅在新增第 4 类 CLI/宿主复制整套裁决、多组负面证据跨阶段丢失或改动 0→1 句交接契约时重启局部收敛；`_remote_probe.py`（受 SSH 单文件压缩注入约束）与 `session_ctx.py` 仅在扩展先验源或改 SSH 冷却时局部收拢；
  - **路由与投递细节边界（下次触及对应路径时顺手收口）**：① Windows Codex 项目目录恰好同名 `agy`/`claude` 时 `Action Required` 前缀切态边界；② `v0.29.6` 确认的 3 处既有基线行为（Ghostty 无 token 标题放行——含标题完全丢失 session token 时 Ghostty JXA 既有直贴行为、同 `tmux` pane 切会话直接终止投递、SSH 远端结构化 CLI 标题解析细节不对称）；（原跨模块短标签/截断 UUID 唯一性判定收拢至 `_token_requires_unique_match`，以及 Darwin 显式标题 `ps` 超时三态 `fail-closed` 与 `stale_hint_fallthrough` 边界已于 `v0.30.6` 收口）
  - **平台桥接与本地 CLI 条件重构**：`MacOSPlatform` 显式单会话状态机与模块拆分仅在扩展 macOS 音频采集能力前实施；跨模块通用可取消子进程组运行器（统一 `_run_cancellable_osascript`、`platform_linux.py` 与 `_os_compat.ChildProcessTree`，`remote_ssh.py` 已收敛至 `_os_compat.ChildProcessTree`）仅在下次修改任一进程组回收路径时按需抽离；`title_contract_vectors.json` 覆盖面扩展在下次调整标题契约时顺手收敛（`win_shim.ps1` 正则去重与目标原生 CI fail-fast 已收口）；焦点回归自动粘贴扩至 WSL2 或 `Cmd+V` 按需；`daemon.py` 精修器预热锁仅在实机出现持锁阻塞精修时拆离；本地 CLI JSON-RPC 公共 `_LocalCliWorkerBase` 仅在启动第 3 条本地 CLI 渠道前抽取；`CodexCliRefiner._run_app_server_session` 仅在下次改协议时顺手收拢可选拒绝分类与读取循环；Antigravity 2.0 桌面端侧边栏镜像 CLI 实时同步与 Claude Cowork 反向先验借用均按条件触发；
  - **macOS `mac_shim` `CGWindowList` 主窗过滤残余边界（条件触发）**：统一采用 `min(w, h) >= 40 && w * h >= 10_000` 与 `L=0` 全小窗最大面积兜底后，保留四处低频残余边界暂不扩改：① 与短高搜索栏几何同形的宽条下拉弹窗（如 `1124×89`）无法单凭尺寸与 Spotlight/Raycast 区分；② 仅存在 `L=3` 置顶窗、无任何 `L=0` 窗的应用，`WindowProbe` 维持返回 `0`（避免副屏置顶窗抢占主屏焦点窗 ID）；③ 全小窗兜底在进程无任何达标主窗且同时挂有 `[711×16, 90×80]` 的理论边角下会按面积选中 `711×16`；④ 同 PID 低于 `min<40` 或 `area<10,000` 的独立可聚焦极小窗与主窗切换时会被跳过（本机实测常见桌面应用无此尺寸独立输入窗；刻意不引入后台 AX 混合身份状态机以免破坏主/后台同源一致与 `<1ms` 热路径，若真机出现具体样本再按实证微调）；另 macOS 15+ 绿灯悬停平铺菜单的 `layer` 与尺寸留待活跃桌面真机验收顺手核查。
  - **Windows CI 与测试归档纪律**：剩余 9 个 `POSIX_ONLY_TEST_MODULES` 中含可拆分跨平台逻辑的存量文件（如 `test_daemon_multiprocess_e2e`、`test_remote_ssh_loopback_e2e`）可按需渐进以 `skipIf(os.name == "nt")` 扩纳（`scripts/run_windows_ci_tests.py` 已覆盖 `79/88` 模块并启用逐模块 `MAX_SKIPPED_BY_MODULE` 跳过上限与 `ran < discovered` 防静默跳过门禁）；**严禁为迁就 Windows CI 向不会在原生 Windows 执行的生产代码追加兼容分支**；新测试按领域模块命名归档，不再新增 `test_v0XX_batchN_*` / `test_mN_*` 批次碎片文件；`AGENTS.md` 持续守住 `24,000 B` 加载预算。
  - **Windows / WSL2 中段 WASAPI 断流恢复验证窗口观察（条件触发）**：`WasapiRecorder.cs` 中段 `wasapi_stream_stalled` 恢复验证窗 `WasapiReopenVerifyTimeoutMs = 500L` 低于 WSL2 实测健康启动 p90（`642ms`），且首次重开 `Open` 成功但 `500ms` 验证未出包即跳出循环不再消耗剩余 `reopenCount`；因 14 天线上仅出现 1 例（0.4%）且已截断保底转写成功，本期克制不动中段断流逻辑及 `Join(2500)` 时序，待线上出现重复样本后再评估是否演进。
  - **`codex-cli` 首轮总预算绑定导致吃满总预算的 turn `hard_timeout` 实为 0 次外层重试（条件触发）**：`_run_refiner_retry_loop` 刻意让首轮 `req_timeout` 吃满总预算 `tsec`（90s），因此首轮吃满总预算的 turn 硬超时（`hard_timeout`）无余量可触发外层重试（5s 握手/`thread/start` 独立步进 `hard_timeout` 在仍有预算余量时仍按既有策略重试），以防误杀 `fast=false` 或宿主机 swap 下的正常慢句并销毁 32 槽热 thread 缓存；同时锁定四项不变约束（不拆 `_worker_lock`、不扩 2-worker 进程池、不做空闲 `account/read` 探活、不缩 `_CODEX_IDLE_TTL_SEC = 3600s`）。先由 `codex_turn:` 慢 turn 脱敏分段日志（`>=15s` 或 `err_n > 0`）破冰取证，仅当 14 天内出现 `>= 2` 次真实 `90s` `hard_timeout` 降级，或新日志多次实锤 `>= 25s` 静默/断流重连且可验证中断重发能显著改善端到端延迟时，再评估基于长静默优雅 `turn/interrupt` 或分段超时的定向治理。
  - **Linux 通知参数与多页串联 Ogg/Opus 边界（低优按需评估）**：Linux 热词 Toast 当前经 `gdbus` 命令行参数传递 summary，在允许跨 UID 查看进程命令行的环境中可能短暂暴露词条原文，留待后续按需评估无参数传输或零词条固定提示；`ogg_opus` 合法同声道多页串联（例如每段 1.0–1.5s）在 FFmpeg 严格 DTS 校验下可能报 `non monotonically increasing dts`，而单声道→双声道串联本身会被 FFmpeg Ogg demuxer 拒解（`Channel change is not supported`，加 `asetpts` 亦无解），留待后续按需评估方案，不盲目对 `ogg_opus` 开启 `asetpts`。

### 2.5 已裁剪与明确否决方案锁定表（防重复评估返工）

| 方案 / 想法 | 结论 | 核心依据 |
| --- | --- | --- |
| 精修输出 `json_schema` 结构化格式 | 明确不做 | 引入转义失真、额外 Token 与跨渠道契约漂移，且不防语义级劫持 |
| 配置全量热加载（F2） | Non-goal | `personal.txt`/OAuth 已有轻量热重载且 `restart` 支持录音避让；全量热载破坏 `Config` 不可变假设 |
| Hook 内调外部精修（方向 C）或主会话自精修/注入修订消息（方向 B） | 否决留档 | 违背“先落字确认再回车”原则，平添延迟、上下文噪声或外部凭据门槛，且无法原地改写原消息 |
| 微软 Azure Speech ASR 直连 | 裁剪关闭 | OpenRouter `microsoft/mai-transcribe-2.5`（1,000 词原生 `keyterms`）已零新增 SDK 彻底解决热词上限 |
| WSL2 跨系统强读 Windows 宿主桌面 App 上下文 | 裁剪关闭 | 原生 Windows M0–M3 已发布，避免 `/mnt/c` 9P 慢盘阻塞与跨内核 SQLite 锁争用 |
| 切窗识别失败第二层跨线程前窗轮询补弹状态机 | 裁剪关闭 | 独立 `retry` 不经守护进程且多态竞态复杂；15s 居中终态 HUD + Linux 非瞬态通知 + `status`/`retry` 已足够 |
| 起录初始静音告警呼吸/闪烁动效 | 裁剪关闭 | 三端静态持久居中琥珀告警已解决痛点，跨平台动画定时器徒增复杂度且 Linux `gdbus` 不支持 |
| 重写 `pasted` 语义（伪造应用层落字回执或读目标输入框） | 裁剪关闭 | 模拟快捷键天然无应用层落字回执；原同列“纯内存 `copy-last` 命令”已拆分并正式采纳为 5 槽纯内存安全网，配合 `failed/` + `retry` + 切窗持久写板形成闭环 |
| `24 kbps` OGG Opus 语音上传压缩 | 否决留档 | 常规上行带宽下编码耗时收益倒挂且多渠道兼容面窄，已统一收口至 `32 kbps` MP3 |
| `install-service` 跨进程注册表锁 | 裁剪关闭 | 单用户低频手工操作，加跨进程锁违背规模边界 |
| `codex-cli` / `agy` 下 `general_history` 账号级隔离 | 结案维持 | 保持 provider 级指纹，避免启动期同步子进程探测或运行期中途清空历史 |
| 内联语音词库永久排除项（语音查词、写 `suppress.txt`、批量清空/强删受保护词、经 LLM 一句话撤销 `undo`、单跳原生音频开启内联指令） | 永久排除 | 语音查词违背非对话编辑器红线；写 `suppress.txt`/批量清空风险不可逆；LLM `undo` 高频撞车 Coding Agent 口述且破坏声明式幂等 op；单跳音频缺少独立 `asr_draft` 无法做确定性 grounding 与防吞句回退 |

---

## 三、`v1.0` 正式版日常长稳签收（Production Readiness Gate）

`v1.0` 不预设硬性时间表，待当前已发布基线（`v0.10.0`–`v0.33.x`）核心能力在真实日常高频口述中完成长稳验证、满足以下四项准入标准后正式打标：

1. **外部用户零门槛开箱**：仅配置任意单一支持语音转写的主流渠道 API Key（或零 Key 使用本机已登录 `codex-cli` 单跳音频，搭配本地订阅态或独立二阶段凭据），即可通过 `init` 与 `doctor --ping` 完成体检并稳定投入日常使用。
2. **全场景安全投递与零串台**：本地终端、跨机 SSH 远端 Linux、主流桌面 IDE、普通桌面 GUI 应用与远程桌面自动让行均长期稳定运行；跨场景上下文严格隔离，系统剪贴板零意外污染，全链路严守不自动发送回车。
3. **高保真精修与操控韧性**：跨句中途改口消解、中英技术术语还原、长静音稀疏底噪抗幻觉与抗指令劫持稳定达标；长会话前缀缓存高效命中；支持在途即时取消、连发并发保序落字与失败/取消录音无损 `retry`。
4. **三端平台桥接与三端 CI 长稳无回归**：macOS `mac_shim/*.swift`、Windows/WSL2 `win_shim.ps1` + `win_shim/*.cs` 与 Linux GNOME/KDE 自检及打包完整性校验持续通过 Linux / macOS / Windows CI 门禁，单实例锁、异常自愈与 `0600` 隐私脱敏契约经连续日常长稳运行零回归。

---

## 四、已发布里程碑归档（`v0.1.0 – v0.33.4`）

> 以下能力与专项治理均已正式发布闭环且无悬留代码动作，按阶段精炼归档以便追溯核心架构演进；完整细节见 [CHANGELOG.md](CHANGELOG.md) 与 `docs/architecture/*.md`。

### 4.1 近期里程碑（`v0.26.0 – v0.33.4`）

| 版本区间 | 主题 | 已闭环交付与关键架构锚点 |
| --- | --- | --- |
| **`v0.33.4`** | 策略/安全/拒答零重试与线程隔离加固及实弹评测停批熔断 | 在 `http_retry.py`、`llm_common.py`、`refiner.py`、`refiner_responses.py`、`asr_providers.py`、`refiner_codex_cli.py` 与 `refiner_agy.py` 新增窄匹配策略/安全/拒答分类（`is_policy_block_http_error`、`"content_policy"` HTTP 分类、`extract_http_error_fields` 与共享 `detect_policy_block_reason`），覆盖 Responses 非 200（保留顶层与 `detail` 错误码）与 SSE 拒答/失败/不完整路径、Gemini `promptFeedback`/扩展 `finishReason`、OpenAI 兼容与百炼 `message.refusal`、`codex-cli`（`source="policy"`、`phase="refusal"` 与 JSON `additionalDetails`）及 `agy`（扩展拒答停止与 RPC 策略错误），全路径严格零重试并驱逐/丢弃受影响 CLI worker 与线程且不污染 `config_error` 状态；在 `bench_refiner.py`、`eval_recordings.py`（硬锁 `refiner.fast = False`）与 `e2e_system.py`（观测代理共享中止透传）补齐统一停批熔断、脱敏 `stderr` 告警、报告标注与非零退出。 |
| **`v0.33.3`** | 双端单次麦克风启动期软自愈与 `startup_reopen_count` 稀疏诊断指标 | Windows/WSL2 WASAPI 在锁定的 `WasapiStartupFirstFrameTimeoutMs = 6000L` 预算内新增单次原位启动软重开（`WasapiStartupProbeMs = 1800L`、可中断 `150ms` 退避、`remaining >= 1650L` 且 `initialDeviceId` 非空，仅在 `!loopback && initHr == 0 && !initInactive && Pcm.Length == 0` 时重建包含 `IMMDeviceEnumerator` 的全部 4 个 COM 对象并重取默认音频采集端点，无 `Thread.Sleep` 且不动中段 `wasapi_stream_stalled` 常量）并补齐无头 `RunWasapiStartupReopenSelfCheck()`；macOS `avfoundation` 在 `MacOSPlatform.start_recording()` 落地单次软重开（保持 `FfmpegWavRecorder` 不变，Attempt 0 活流全零降级且共享 `overall_deadline` 剩余 `>= 2.5s` 时经 `0.4s` 合并宽限、无锁实时 CoreAudio/权限复查与突发全零快跳自愈，保护慢启动蓝牙耳机并跳过 `not_determined`/远端/无头/loopback/复用测试替身），收口 4 类启动重开竞态（Attempt 0 `on_silence_state` 门控、门控异常清理活进程、Order Y `rec_1.stop(drain_sec=0.0)` + 动态 `_abort_on_cancel` + 单点 `_pending_stop_gen`/取消/预算仲裁、`_on_ffmpeg_unexpected_exit` 的 `expected_rec` 身份守卫）并为按名唯一解析的非默认设备启用锁 UID 断连检测；全链路在起录成功与失败路径补充稀疏数值白名单字段 `startup_reopen_count`，扩展 macOS 全零 `mic_no_stream` 诊断文案以同时提示耳机连接/静音状态并保留全部既有 TCC 指引。 |
| **`v0.33.2`** | 口述中途 CLI 退出/恢复标题等价匹配与 `session_conflict` 延迟粘贴解耦 | 在 Python、Ghostty JXA、Swift `mac_shim` 与 PowerShell `win_shim.ps1` 四端落地无状态仅守卫态 8-hex ↔ 20–36 位 RFC 4122 UUIDv4 等价匹配（零新增 `ForegroundWindow` 字段与原生 RPC/argv 参数，保持 `session_tokens_match`/路由/UUIDv7 碰撞防线不变）并接入全平台投递守卫与 macOS 三处源窗竞态校验；将已核实同 Ghostty `surface_id` 及同 TTY/同 `tmux_pane` 会话切换解耦为 `"session_conflict"` 跳过 600s 延迟粘贴入槽并新增双语 `"✓ 已复制(会话已切换)"` / `"✓ Copied (session switched)"` 提示；在 `PendingDeliveryMailbox` 实现兼容槽复查、队头变更原位重键、全存活项源校验、标准 `TargetKey` 冲突 `slot_key_conflict` 闭环拒绝、同 token `slot_cli` 与别名对 `eff_cli` 分治契约、多槽别名歧义 fail-closed 及同 UUIDv4 跨 Ghostty surface 放行，并豁免 `macos_tmux` 免受陈旧外层 `AXTitle` 硬拒绝。 |
| **`v0.33.1`** | macOS `mac_shim` `CGWindowList` 主窗过滤与共享 HUD/AX 几何门控 | 将 `CgWindowCandidate`（显式 `windowNumber`）、主窗尺寸门控 `isPrimaryWindowBounds`（有限正宽高、`min(w, h) >= 40.0` 且 `w * h >= 10_000.0`）、可见性校验（`windowNumber > 0`、有限 `alpha > 0.01`）与统一 Z 序选择收口至 `WindowProbe.swift` 单次共享 `CGWindowListCopyWindowInfo` 扫描，防止 `66×20` 红绿灯悬停提示与 `64×64`/`84×77` 输入法浮窗等 `L=0`/`L=3` 瞬态微浮窗在口述中途翻转 `hwnd` 导致误判 `focus_changed` 或 HUD 锚点错位；按调用方拆分全小窗回退：`queryFrontmostWindowNumber`（`L=0`）回退至最大可见有效 `L=0` 窗（同面积 Z 序优先），仅剩不可见或零/非法尺寸 `L=0` 项时返回 `0`（`positive -> 0` 触发焦点漂移持久写板，`0 -> 0` 同应用无窗粘贴契约不变），`queryCgFrontmostWindowMatch`（`L=0...3`）设 `allowSmallFallback = false` 使 HUD 回落鼠标所在屏，`queryWindowAxFrameOffMain` 复用 `isPrimaryWindowBounds` 防止微弹窗污染 `FrontmostWindowFrameCache`。 |
| **`v0.33.0`** | 纯内存 5 槽 `copy-last` 恢复安全网、macOS `2.5s` 剪贴板恢复窗口与 `.currentHostOnly` 隔离 | 新增纯内存 5 槽 `RecentDeliveryBuffer`（每槽 `256 KiB` UTF-8、无 TTL、零落盘、孤立 UTF-16 代理归一化、整条 `redact_secrets` 与超限墓碑防静默错贴前槽，排除自检/演练/纯内联热词指令/取消与失败且延迟补投不重入队）；新增 `copy-last [N] [--list] [--print]` CLI 与 `copy_last` IPC（`--list`/`--print` 只读锁快照直返，默认写板经 `_dispatch_control_async` 与 `_copy_last_lock`/`_deliver_lock` 走单剪贴板写者并透传 `0.25s` 余量 `deadline`，配套可中断 settle、提交前断连/超时守卫、三端桥接剩余预算钳制、Linux X11 `_wait_x11_restore_inflight` 提交前保剪贴板备份、Windows/WSL2 预拉起 `_ensure_shim` 与 `paste_not_sent` 归类，以及 `PendingDeliveryMailbox` 防重投去重）；补齐首条 `>= 60s` 模拟粘贴一次性 `4000ms` HUD 引导、`status` 纯计数 `Recovery` 行与 `retry` 空态提示；将 macOS 异步剪贴板恢复与连发静默窗由 `1.2s` 升至 `2.5s`（Windows/WSL2 与 Linux X11 维持 `1.2s`），并对 `writeTransient` 及 `.items`/`.clearOnly` 恢复改用 `prepareForNewContents(with: .currentHostOnly)` 阻断通用剪贴板跨机广播。 |
| **`v0.32.5`** | macOS `deferred_paste` 瞬态干扰保槽重试、`on_consumed_fallback_ids` 透传与白名单脱敏子原因日志 | 对齐 macOS `deferred_paste_direct()`（Ghostty/`tmux`）与 Windows/WSL2 瞬态干扰重试语义（非前台、跨应用切换含未漂移 `hwnd=0`、键鼠/修饰键活动及 `transient_busy` 返回 `"retry_later"` 保槽而非永久撤槽），严格维持本目标 `multi_instance`、Ghostty 实时 `AXTitle` `session_conflict` 优先与 `tmux` 离窗优先及录音期 `pre_commit_check` 保槽；打通 `MacOSPlatform.deferred_paste_direct()` 的 `on_consumed_fallback_ids` 透传避免死锁并覆盖手动 `Cmd+V` 撤槽；在 `PendingDeliveryMailbox` 落地受限白名单 `ALLOWED_DEFERRED_PASTE_DETAILS` 子原因脱敏日志与 `(seq_id, detail)` 去重。 |
| **`v0.32.4`** | 单跳 HUD「识别精修…」、`codex-cli` 610s MP3/180s WAV 重切与逐片 `asr_chunk_ms` | 纯单跳模式复用紫色 `"refining"` 胶囊展示 `"◈ 识别精修…"` / `"◈ Refining audio…"`（保持内部状态、取消语义与原生 shim 零改动）；`codex-cli` 有 `ffmpeg` 时单段上限升至 `610s`（`32 kbps` MP3）、无 `ffmpeg` 维持 `180s`，MP3 预压缩失败回退 WAV 且单片 `>180s` 时由 `AsrRechunkRequiredError(180.0)` 在单片及串行多片路径原位重切并保留总 `latency_ms`、跨片含密即时退订与分片统计；上调 `>60s` 单跳超时缩放至 `max(base, 60.0 + audio_sec * 0.25)`；并在 `diag.jsonl` 与 `diagnose --json` 新增按原始片序记录的逐片耗时 `asr_chunk_ms`。 |
| **`v0.32.3`** | 热词全链路 NFC 身份键统一、防误删护栏与内联 Toast 纯减法收口 | 全热词链路统一 `normalize_hotword_key` NFC 身份键、补齐 `remove_term + add_alias` 防误删冲突拦截、收敛单一公开 `format_inline_hotwords_toast` 入口与 `parse_reject_reason_codes` 消除跨模块私有符号导入与双阶段重渲染漂移、单向四步截断瘦身与 `has_mutation`/`_insert_term_with_guardrails` 去重，以及 `test_batch_a_reliability` 基于 `_SendGate.sent_at` 消除写线程发送预算竞态（`prompts.py` 0 改动）。 |
| **`v0.32.2`** | 路由与 SSH 探针辅助层纯减法精简 | 删除无生产调用的 macOS 布尔探测兼容壳 `_darwin_is_unhooked_session_live`（测试直连三态 `_darwin_check_unhooked_session_liveness`）、收窄 `remote_ssh._terminate_and_reap_proc` 参数面至 `ChildProcessTree`、精简 `_remote_probe` 冗余 `allow_host_runtime_dir` 透传并保留 `proc_root == Path("/proc")` 门控与 `AVI_DISABLE_HOST_RUNTIME_DIRS=1` 隔离契约，行为严格等价。 |
| **`v0.32.1`** | 内联语音词库二期体验基建（双语 Toast、琥珀告警路由与可发现性）与测试确定性事件门控加固 | 承接未发包的 `0.32.0` 正式发布；保持 `prompts.py` 与 `v: 1` 协议 0 字节 / 0 token 改动；落地内联热词全链路中英双语 Toast（跟随 `ui.language` 与宿主语言，拆分 `duplicate`/`not_found` 及全量护栏精细反馈，英文 90 字符预算与 `set_case` 保目标拼写截断）；将非致命跳过由 15s 居中红警修复为既有非居中琥珀态 `"refiner_fallback"`（零新增原生 shim 状态，保留 15s 终态居中告警与并发 `copied` 防覆写保护）；补齐 Windows/WSL2 独立 CLI `ui_culture` 透传以及 `hotwords list`/`init`/`personal.txt` 模板/`config.example.toml`/双语指南与 README 可发现性引导；将 `test_batch_a_reliability`、`test_long_running_resilience`、`test_ssh_remote_v011` 中紧墙钟 `sleep` 竞态全面改为确定性事件门控。 |
| **`v0.31.1`** | Ogg/Opus RFC 3533 §4/§6 页边界完整性前置校验 | 在 `decode_audio_bytes_to_wav()` 新增纯标准库 `_validate_ogg_page_integrity()`，对 `ogg_opus` 在拉起 FFmpeg 前严格校验页边界、BOS 分组、物理流序列号唯一性、页序号连续性与 EOS 闭合，拦截截断末页、缺 EOS、序号跳号、复用序列号串联、数据页后迟到 BOS 及 EOS 后尾随垃圾，消除 FFmpeg Ogg demuxer 返回 `0` 静默丢音隐患并补齐离线与真 `ffmpeg` 回归测试。 |
| **`v0.31.0`** | 内联热词 `set_case` 原位改大小写、提示词抗误触发与 Stage 1 溢出词大小写优先 | 新增内联热词 `set_case` 原位改大小写指令（`_replace_term_case_in_place` 完整保留 `!` 置顶、`<-` 别名、行内注释与换行风格，HUD 显示 `old→new` 反馈）；统一口语「词库/个人词库/默认词库/热词库/术语库」映射并强化防代码/配置/内置词库讨论与裸大小写评论误触发提示词护栏；落地 `folded_remove_add`（安全折叠同词 `remove_term + add_term` 为 `set_case` 防误删元数据，且不计入 `INLINE_HW_REJECT` 诊断告警）、`conflict` 冲突拦截与 `\!` 保留转义前缀拒绝护栏；修复 Stage 1 `agent` 模式 Pass 2 动态保留词与 `personal.txt` 溢出词大小写冲突时优先采用个人拼写并保持动态保留计数。 |
| **`v0.30.0 – v0.30.11`** | 终端标题信息密度升级、历史问题举一反三加固、终态失败告警升级与 WebM/Opus 受限解码修复 | `agy`/Claude 统一前置指纹标题 `<cli> [#id8] · <repo> [· <title>]` 与 `Stop` 钩子自动刷新、自由文本标题防误触发隔离；双模型体检与 8+2 处正则线性化、21 处 `subprocess` UTF-8 卫生、五端 `[0:1]` 与 `[@host]` 对齐、Windows 私有原子写收口、`deferred_paste` 线程失败回滚；macOS 5 处只读 `osascript` 可取消进程组隔离；跨四端 58 条共享标题契约测试向量与 `win_shim.ps1` / `_remote_probe.py` 结构化前缀解析对齐；原生 Windows 远端 SSH 探针与进程组回收加固、`transcribe_audio()` ASR `finally` 释放与 `codex-cli` ASR `doctor`/HUD 提示（含 `effort` 报错归类去重）补齐；收口 macOS 显式标题 `ps` 超时三态与单 PID `partial` 缺正证据 `fail-closed`、SSH 无标签取消/轮次隔离、空标题防 `remote_cache` 伪造标签、同 8 位显式标签乱序保护、无标签 SSH 标题结构化前缀优先、`_token_requires_unique_match` 唯一性判定与 `_remote_probe.py` `/run/user/<uid>` 运行目录隔离；落地 `subprocess` 编码与跨平台 POSIX 裸调用两项 AST 静态红线、防静默跳过双门禁并将 Windows CI 矩阵扩至 78/87 模块（期间修 `workspace_agy.py` Windows 8.3 短路径 `~`），收口跨提交健康体检（tmux `[0:1]` 跨标签防串台、`_commit_cv` 锁外取消、普通投递提交前只读探测取消透传与 sdist 共享标题向量补齐）并消除扫描预算/SSH/休眠恢复与 `handle_cancel` 异步落盘测试竞态抖动；升级全部 10 类高代价终态失败至 23 态居中 `15s` 告警、支持空闲/管线态即时清屏、落地双向防覆写保护与 Linux 独立 `alert` 槽、拆分 HTTP `402`/明确欠费为独立零重试 `billing` 分类并新增 `daemon.log` 纯白名单脱敏诊断行；修复 `webm_opus` 受限解码遇浏览器 `MediaRecorder` 重复/微倒退时间戳触发非单调 DTS 误杀并补齐 WebM 抖动与中途变参 MP3 回归测试。 |
| **`v0.29.0 – v0.29.6`** | 零 Key 原生音频单跳、休眠唤醒韧性与桌面/路由深度收口 | `asr.provider = "codex-cli"` 零 API Key 原生音频单跳（`gpt-6.3-astra`、`32 kbps` MP3、`:audio` 线程缓存与 `general_history` 双向衔接）；双端待机/休眠唤醒 9 项核心韧性修复 + `tap_toggle` 唤醒自动停录（`P1-4`）；`local_cli.py` 独立拆出与 OpenRouter/百炼/官方 OpenAI `32 kbps` MP3 预压缩；超 7 天注册表清理三态进程探测（`alive`/`dead`/`indeterminate`）与严密路由校验；Grok Bot v1.15 `.kblob` 支持与未选会话守卫、17 态居中终态失败 HUD 与矢量徽章；`py-zerokit 0.3.1` 统一 Win32 私有 FS 与 `replace_file()` 重试；四端任意截断 UUID 前缀容错与 20 位不可变延迟粘贴槽位锚点。 |
| **`v0.28.0 – v0.28.1`** | 原生 Windows 覆盖面与状态收敛 | 原生 Windows CI 矩阵扩充至 65 模块（配逐模块非零实际执行防静默跳过门禁）；新增 `_os_compat.is_private_path()` 只读 Win32 二进制 DACL 核验；将 `WinShimPlatformBase` 9 项单代录音状态与早到事件收敛为 `_RecordingSession` 容器。 |
| **`v0.27.0 – v0.27.17`** | 原生 Windows 全栈支持、语音内联热词、跨端焦点守卫与待投递信箱 | **原生 Windows M0–M3 全量发布**（零 UAC `install.ps1`/`HKCU\...\Run` 自启、回环 TCP 桥接与 IPC、Win32 Job Object、桌面/终端会话路由、本地 `codex-cli`/`agy` 反 BatBadBut 订阅精修与第三方 SQLite 只读低争用静态 AST + WAL 零干扰门禁）；OpenRouter 默认 ASR 升至 `microsoft/mai-transcribe-2.5`（1,000 词 `keyterms`）；`agy` 默认切 `gemini-helium` 并落地无额外 RPC 动态轻量回退；语音内联词库管理一期发布并升级为全语言无硬编码预门控 Arm B1；全局 `redact_secrets` 升级 ASCII 边界支持中文紧邻前缀与 GitHub PAT；HTTP 畸形协议异常固定分类脱敏；跨端焦点漂移守卫 Wave 1–3 与零 skip 契约矩阵落地；起录初始静音升级居中持久琥珀告警与单 toast 保护；落地按目标窗口分槽的内存 `PendingDeliveryMailbox` 替代跨窗剪贴板拼接并清零 D1/D3、`PreparedRefinerTurn` 等历史技术债。 |
| **`v0.26.0 – v0.26.4`** | 官方 ChatGPT OAuth / `codex-cli` 双通道、持久化与 `agy` 实证治理 | 官方 ChatGPT OAuth（`openai_oauth.py`）直连 `/v1/responses` + 本地 `codex-cli` 订阅精修双通道与 `gpt-6.1-terra` 默认升级（彻底移除旧私有路径）；`general_history` 跨重启 `0600` 持久化、超 `350 条` 长尾词库亚毫秒后置召回、AGY 2.0/Cowork 同精确目录冷启动先验互通与百炼换行隔离；`restart` 录音/在途避让、`16 字段` 转录归档、`10 MB` `diag.jsonl` 溯源、SSH `agy` 锁四态校验与 6–7 位短标签全路径歧义封堵；引入 `py-zerokit 0.2.0`、清理测试兼容壳与硬编码 `time.sleep` 并完成两轮时序脆弱用例治理、`AGENTS.md` 瘦身至 ~18 KB 与 `resolve_pipeline_snapshot` 收口；Ghostty 直投切换 JXA `stdin` 传参；macOS `avfoundation` 起录死区一期（`1.2s` 非零等待 / `1.0s` 过渡 HUD / 埋点）；`agy` 原生系统提示层 + `agent` 门控高保真尾注（N=100 双盲实证严重失误 `-40%`、静默漏删 `-33%`、KV 缓存 `85.0%` 零损耗）；冷启动先验扫描防 `meta_bytes` 溢出毒化与指数退避修复。 |

### 4.2 早期基线里程碑（`v0.1.0 – v0.25.0`）

| 版本区间 | 主题 | 已闭环核心能力 |
| --- | --- | --- |
| **`v0.19.0 – v0.25.0`** | Linux 全桌面支持、离线热词 Dreaming、管线收敛与大模块拆解 | 百炼后置确定性背词熔断救援（`v0.19`）；离线 Dreaming 热词挖掘与 `hotwords/suppress.txt` 屏蔽表（`v0.20`）；原生 Ubuntu / Linux GNOME MVP 与 KDE Plasma 5/6 完整支持（`v0.21`–`v0.22`）；全仓单调超时预算、`cancel.py`、`capture_lane` 录音控制面与 `N=2` 线性后台管线收敛（`v0.23.0`）；起录初始静音提醒与 11 个核心大文件扁平化拆分（31 → 57 无环模块，`v0.23.1`）；macOS Grok Bot 原生只读会话绑定与 `general_history` 个人近期口述上下文阶段一（`v0.24.0`）；架构卫生与双端回归加固（`v0.25.0`）。 |
| **`v0.15.0 – v0.18.3`** | 桌面会话深化、统一家目录/归档体系与开箱体验重塑 | macOS Claude Desktop（Code/Cowork）绑定、剪贴板单所有权语音优先、桥接单写入通道与 `mac_shim`/`win_shim` 多文件拆分（`v0.15`）；`agent-voice-input integrate` 一键安全集成、`AgyRefiner` 异步预热与 Stage 3A 平台录音复评结案（`v0.16`）；统一 `~/.agent-voice-input/` 家目录、扁平个人热词解耦、Pre-ASR 长静音自适应压缩与官方 OpenAI 默认无状态 `/responses`（`v0.17`）；统一 `[archive]` 12→14 字段月度转录归档与短 ID 1:1 贯通、`diag.jsonl` 命名落地、MacBook 默认 `RCommand`、Stage 2 分层保序热词投影、POSIX `install.sh` 与 `manage-hotwords` 仓内 Skill（`v0.18.0`–`v0.18.3`）。 |
| **`v0.9.0 – v0.14.0`** | 低延迟操控、SSH 跨机感知、本地订阅渠道与长稳自愈 | `cancel` 在途即时取消、并发保序落字、桌面 IDE 非 Git 路由与 SSH 远端零安装无状态只读探针（`v0.9`）；幂等 `start`/`restart`/`diagnose`、零误扣费透明 `auto` 与三段式长按取消状态机（`v0.10`）；Agent 冷启动三层回退、`hotwords` 子命令与跨周休眠/切网连接池自愈（`v0.11`）；`refiner.provider = "agy"` 本地订阅渠道、HTTP/HTTPS 代理 Keep-Alive 连接池与 `LC_ALL=C` 兼容（`v0.12`）；主流默认模型升级、跨窗防串台与 3 套离线 E2E 门禁（`v0.13`）；DeepSeek 官方 ASR、Antigravity 2.0 / ChatGPT & Codex 桌面端绑定与双端对称回归矩阵（`v0.14`）。 |
| **`v0.1.0 – v0.8.0`** | 双平台原生底座与共享前缀缓存管线 | Windows + WSL2 常驻 WASAPI 与 HiDPI 波形胶囊、macOS 原生 `mac_shim` 修饰键监听与 Ghostty/`tmux` 零剪贴板直投；两阶段转写精修与单跳原生音频共享 `50K` 封口前缀缓存块、自适应 `agent`/`general` 指令与远程桌面自动让行。 |
