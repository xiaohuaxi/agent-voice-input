# 精修器多 API 上下文组织、防劫持与前缀缓存设计

Stage 2 语音精修器（Refiner）面临两项天然张力：一方面，它需要挂载默认最高 `200K` 字符（`refiner.context_max_chars` 可配）的终端/IDE 会话历史、工作区文件状态与个人热词表才能准确还原代码标识符与口头改口，若分块或路由不当会导致每说一句话都重算整段长上下文；另一方面，被送入精修器的语音草稿本身往往就是向 Coding Agent 提问、报障或下达祈使指令，模型稍有松懈就会越界“替 Agent 回答问题”或被历史日志中的协议标签劫持边界。

本文档基于 `src/agent_voice_input/refiner*.py`、`prompts.py`、`llm_common.py`、`hotwords_budget.py` 与 `session_*.py` 的现行实现，说明跨渠道共享的前置分块流水线、5 套线上协议拓扑与前缀缓存机制，以及纵深防劫持与原稿保真契约。

---

## 一、共享前置分块流水线

在进入各厂商专属 API 序列化之前，所有 Stage 2 精修器统一通过 `build_refiner_request_blocks` 生成**静态到动态严格单调排布**的逻辑块序列 `(context_blocks, final_block)`（`AgyRefiner` 在 ACP 序列化阶段会额外施加单次 `175,000` UTF-8 字节硬护栏，见 §2.1 第 4 项；守护进程准备的单跳原生音频上下文 `attach_single_hop_context` 则复用同源的 `build_refiner_context_chunks`、置顶 `<vocabulary_hints>` 与 `format_workspace_git_block`，不调用 `build_refiner_request_blocks`，也不拼接 Stage 2 专属的 `<asr_draft_to_clean>` 与 `REFINER_TASK_REMINDER`）：

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ 系统提示词 resolve_refiner_prompt(cfg, mode="agent"|"general")               │
│   REFINER_HEADER + DICTATION_GOAL_AND_RULES + MODE_GUIDANCE + OUTPUT_LINE    │
│   + [可选 extra_instructions] + CODEX_NO_TOOLS_NOTE（全渠道幂等统一）        │
├──────────────────────────────────────────────────────────────────────────────┤
│ context_blocks[0]（可选，agent 与 general 共用，日常字节恒定）               │
│   <vocabulary_hints read_only="true"> ... 前 350 条 / 3,000 字手工热词       │
├──────────────────────────────────────────────────────────────────────────────┤
│ context_blocks[1]（可选，仅 agent 模式冷启动冻结块，<= 40,000 字）           │
│   <prior_session_reference read_only="true" scope="same_workspace_...">      │
├──────────────────────────────────────────────────────────────────────────────┤
│ context_blocks[m..k-1]（仅 agent 模式，从旧到新按完整发言贪心 50K 封包）     │
│   <session_reference_log read_only="true">  （已封口历史块，逐字节冻结）     │
│   ...                                                                        │
│   <session_reference_log read_only="true">  （末尾活跃块，仅尾部追加增长）   │
├──────────────────────────────────────────────────────────────────────────────┤
│ final_block（每轮必变的尾部动态区）                                          │
│   1. [可选 agent 模式] <workspace_git_status read_only="true">               │
│      （含 cwd / git_status / 紧凑相对路径 repo_files / skills                │
│        + 末尾 <= 16 词 / 400 字动态项目词子小节，零 Block 0 缓存击穿）       │
│   2. <asr_draft_to_clean> 本轮待精修语音草稿 </asr_draft_to_clean>           │
│   3. <task_reminder> 三明治尾提醒（仅编辑最新草稿、零推敲、纯文本直出）      │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 1.1 各逻辑块的稳定性与驱逐边界

1. **置顶静态词表 `<vocabulary_hints>`（Block 0）**：
   - 由 `hotwords_budget.py:format_stage2_vocabulary_hints` 构造，**仅投影 `personal.txt` 手工个人热词**（刻意排除随会话实时变化的动态词与 `git` 文件词），按「`!` 置顶 → 带有效 `<-` 别名 → 原文件从上到下顺序」确定性选取前 **`350` 条 / `3,000` 字符**，压平换行并做 XML 转义。
   - 紧跟系统提示词置于最前端：只要用户未手工修改 `personal.txt`，该块在数百次连续口述中逐字节恒定，为后续所有会话块提供稳定缓存锚点。
2. **冷启动冻结块 `<prior_session_reference>`（`<= 40,000` 字符）**：
   - **半窗预算与安全边界截断**：触发条件为 `mode == "agent"`、`refiner.cold_start_fallback == "auto"` 且新建会话不足 2 轮（`clean_turns < 4` 条消息），或本地终端具备唯一存活交互式 CLI 进程的第 0 句。候选总预算取 `min(40_000, max_chars // 2)` 字符，并按最终渲染文本（含外层标签、角色头与 `\n\n` 分隔符）精确核算预算；当最后一条边界发言超长导致单条即超预算时，自动执行尾部安全切片截断，避免整块被迫留空。
   - **1K 分桶丰富优先择优（Top-5 候选）**：从同精确目录（`rank == 2`）近期的 Top-5 充实历史会话（跨 Claude Code / Codex / `agy`，其中 `agy` CLI 优先只读 `conversation_summaries.db` 过滤子会话）中，以 `1,000` 字符分桶优先挑出充实对话再按 `mtime` 决胜，避免刚建的极短测试会话盖过同目录上一条主会话。
   - **第 0→1 句字节级交接、跨轮冻结与自然滑出**：第 0 句冻结块按 `(focus_id, cli_pid, canon_cwd)` 短时暂存（上限 `16` 项、TTL `600s`，严格隔离不同终端窗口与桌面端入口，且正在恢复但身份未确认的 Claude `--continue` / `--resume` 进程不触发第 0 句门控）；第 1 句新会话在同一终端落盘绑定且 `new_sid != cached_sid` 时，仅当非空 `focus_id` 一致且（若暂存条目记录了非零 `cli_pid`）消费方同样证明相同 `cli_pid` 时才直接接管同一份逐字节冻结块（未知 PID 的磁盘直连路径不领走带 PID 的既有暂存、转而独立重选历史并保留原条目；因第 0 句使用 `ws:<cwd>`、第 1 句切为 `<cli>:<sid>` 派生 HTTP 路由键，跨路由键的上游服务端前缀缓存命中不作必然保证）。只要向 Refiner 挂载了非空 `SessionState.cold_start_prior_chunk`（含部分源预算超限时由已核验健康来源选出的正文），立即标记 `cold_start_prior_checked = True` 跨轮冻结原样复用——即使当前会话涨过 `4` 条消息也**不提前退役**（仅正文为空且发现未完成时保留短冷却补查），直至 `wrapped_prior + wrapped_current`（含双方去 `【】` 伪影与保留标签转义后的实际渲染长度与分隔符）超出总窗口预算（默认 `200,000` 字符）或会话发生事件级 compaction / 远端整块淘汰 / 工作目录切换时，才一次性置 `cold_start_prior_retired = True` 自然退役且不再回拼。
3. **前向锚定 `50K` 会话块 `<session_reference_log>`（总窗口默认 `200,000` 字符 + 统一事件级 `M-C` 压缩兜底）**：
   - 本机 `session_model.py:chunk_turns_for_refiner` 与跨机 SSH 探针 `_remote_probe.py:trim_turns_chunk_aligned` 共用完全一致的前向贪心封包算法：单块目标 `DEFAULT_REFINER_CHUNK_CHARS = 50,000`（自定义 `max_chars` 时取 `max_chars // 4`）。
   - **三家通用事件级 `M-C` 压缩兜底（`< 6K -> 固定 40K 尾段回补`）**：当 Claude Code（`compact_boundary`）、Codex（顶层 `compacted` 记录；单独的 `event_msg.context_compacted` 事件不触发 reducer）或 `agy`（压缩 `CHECKPOINT` 事件）发生 compaction 且压缩后保留正文不足 `6,000` 字符时，reducer 自动从压缩前的原历史尾部按安全边界回补至固定上限 `40,000` 字符（`COMPACTION_RESCUE_MAX_CHARS`）并置于压缩种子之前（仅剔除上一次合成摘要槽位，保留先前 `retained_context` / `replacement_history` 中的真实发言，不发生摘要嵌套）；最终送入精修器的总窗口仍由 `chunk_turns_for_refiner` / `trim_turns_chunk_aligned` 按 `refiner.context_max_chars` 统一裁剪（本地增量、重启全读与 SSH 远端共用同一套纯算法，压缩后块边界稳定可缓存）。
   - 从会话第 `0` 条消息起向后累加完整发言（以 `\n\n` 连接 `[Speaker]\n...` 与 `[CLI Agent]\n...`），当加入下一条发言会越过 `50,000` 字符时封口当前块并开启新块。
   - 当累计总长越过 `200,000` 字符上限时，从最新块逆向保留、**整块丢弃最老的前置块**，且默认外层标签 `<session_reference_log read_only="true">` **不带 `chunk="i"` 序号属性**——因此每次淘汰最老 `50K` 块后，幸存的约 `150K` 块字节内容丝毫不变，每再聊满约 `50K` 字符才发生一次窗口平移。
4. **尾部动态区 `final_block`（`S1` 工作区骨架 + Stage 2 动态项目词小节）**：
   - `<workspace_git_status read_only="true">` 刻意放在所有历史块**之后**、`final_block` **之内**，承载当前工作目录、`git status --short`、经安全校验的紧凑相对路径 `repo_files`（如 `src/pkg/core_router.py`）、`.agents/skills` 技能名 `skills`（总骨架增量 `<= 2,000` 字符），以及共享函数 `hotwords_budget.format_dynamic_tail_vocabulary` 生成的只读动态项目词子小节（`Additional context terms (read-only): ...`，上限 `16 词 / 400 字`，已排除个人手工词及其全部误听别名，并与单跳预制上下文共用同一份预计算结果）。
   - 该动态词子小节随 `<workspace_git_status>` 统一经过保留标签转义、复用既有系统提示词与协议块回显拦截（`_PROTOCOL_HEADER_MARKERS` 同步拦截 `"additional context terms (read-only):"` 与 `"skills (spelling reference only):"`，单跳音频出口 `_normalize_single_hop_text` 同步拦截独立尾行 `"Additional context terms (read-only):"` 回显），**零系统提示词变更、零 Block 0 `<vocabulary_hints>` 缓存击穿**；若本无 git 块但存在动态词则用同一 `<workspace_git_status read_only="true">` 壳安全承载。
   - `general` 通用模式下，`context_blocks` 仅保留可选的 Block 0 `<vocabulary_hints>`，`final_block` 不含 `<workspace_git_status>` 与任何动态词，物理阻断后台代码仓串台。

---

## 二、5 套线上协议拓扑与前缀缓存机制

仓库内共有 4 个发起实际精修调用的实现类（另含直通类 `NoopRefiner`），在适配不同上游协议时分化为 **5 套线上报文拓扑**：

| 协议拓扑 | 实现类与覆盖渠道 | 系统提示词位置 | `context_blocks` 形态与角色 | `final_block` 位置 | 前缀缓存与粘性路由机制 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1. Responses SSE** | `OpenAIResponsesRefiner` / `CodexRefiner`（`codex`、官方默认 `openai`、显式 `api="responses"`） | 顶层 `instructions` | 逐块独立映射为 `input[i]`：`role="developer"`, `input_text` | `input[k]`：`role="user"`, `input_text` | `store=False`, `stream=True`, `prompt_cache_key=session_uuid`；Codex 订阅态锁死官方 `chatgpt.com` 端点并附 `session-id`/`thread-id` 头与白名单负载均衡 Cookie |
| **2. Google 原生 `:generateContent`** | `GeminiRefiner`（`gemini` 且 `base_url` 为空默认，或域名匹配 `googleapis.com` 且路径不含 `/openai`） | 顶层 `systemInstruction.parts[0].text` | 单轮 `contents[0]`（`role="user"`）的前置 `parts[0..k-1]` | 同属 `contents[0].parts[k]` 最末元素 | 无显式 `cachedContents` 生命周期负担，单轮扁平多 `parts` 直接命中服务端隐式前缀缓存 |
| **3A. OpenRouter 多段 `cache_control`** | `OpenAICompatibleRefiner`（`openrouter` 下 `context_blocks` 非空的 `anthropic/*`，及 `history_blocks >= 2` 的 `google/*`） | `messages[0]`（`role="system"`） | `messages[1]`（`role="user"`）的 `content` 数组前置 `{"type":"text"}` 元素 | `messages[1].content` 数组最末元素 | 按模型族精确注入 `cache_control: {"type":"ephemeral"}` 断点 + 官方 `openrouter.ai` 顶层注入 `session_id` 粘性路由 |
| **3B. Chat Completions 扁平单字符串** | `OpenAICompatibleRefiner`（`deepseek`、`dashscope`、`volcengine`、`groq`、`siliconflow`、`openai-compatible`、非官方/显式 Chat `openai`、自定义兼容路径 `gemini`，以及 `openrouter` 其余模型、无块 `anthropic/*` 与 `<50K` 单块 `google/*`） | `messages[0]`（`role="system"`） | 与 `final_block` 以 `"\n\n"` 拼成单条连续字符串放入 `messages[1].content` | 位于 `messages[1].content` 字符串最末尾 | 保留首次变化字节前的全部共同前缀供服务端隐式块缓存命中；官方 `openrouter.ai` 注入 `session_id`，官方 `api.openai.com` 注入 `prompt_cache_key` |
| **4. AGY ACP 常驻增量续接** | `AgyRefiner`（显式配置 `refiner.provider = "agy"`） | 首轮置于 `session/prompt` 头部（`[avi-refiner]\n...`）；**续轮省略** | 冷轮按 `175,000` UTF-8 字节上限保词表并从新往前裁剪（边界块截头保尾）；热轮经 `_compute_agy_context_delta` 仅发新增尾段 `<session_reference_log>` 块与新开块（增量超限时同轮转受限冷轮重建） | 每轮位于 `session/prompt` 最末尾 | 常驻单 `agy acp` worker（空闲 TTL `60m` + `session/list` 无副作用预热），按真实非 `general` `session_key` 复用服务端 `conversation_id` 多轮 KV 状态 |

### 2.1 各拓扑的关键设计细节与刻意例外

#### 1. Responses SSE：为什么前置块锁定 `role="developer"` 且锁死 Codex 订阅端点
- **前置 `developer` 角色约束**：在 `OpenAIResponsesRefiner._build_payload` 中，`context_blocks` 全部采用 `role="developer"`，仅动态 `final_block` 采用 `role="user"`。实测表明，`https://chatgpt.com/backend-api/codex/responses` 在无状态 `store=false` 模式下**仅同步索引前置 `developer` 消息块做前缀缓存**（命中率约 `91%`，且单个 `<50K` 增长块内部支持按 128-token 页阶梯命中子前缀；若改回 `role="user"` 命中率直接跌为 `0%`）。
- **隐私路由键与负载均衡亲和**：`_derive_session_uuid` 用固定命名空间对 `session_key`（无会话时用 `ws:<workspace_cwd>`，仍为空回退实例级随机 UUID）派生 `UUID5` 作为 `prompt_cache_key`，既保证同一会话请求落向同一上游缓存分片，又不向云端暴露本地目录路径明文。
- **Codex 订阅红线**：`CodexRefiner` 在本机订阅登录态下通过 `_validate_codex_subscription_url` 严格锁死官方 `https://chatgpt.com/backend-api/codex/responses`（拒绝将订阅凭据发往任何第三方主机），显式传 `tools=[]`、`tool_choice="none"`，且严禁在请求或凭据刷新子进程中开启 Fast 模式或访问其他消费端内部 `backend-api/*` 路由。

#### 2. Google 原生 `:generateContent`：单轮多 `parts` 替代合成对话轮次
- `_build_gemini_contents` 直接将 `(*context_blocks, final_block)` 映射为单条 `role="user"` 消息内的有序 `parts` 列表，**不插入合成的 `model: "Understood."` 伪回复轮次**。
- 这样做同时解决了两个问题：一是消除了 `<50K` 单活跃块增长期把增长日志塞进 Turn 1 导致静态词表与冻结 `prior` 连带失效的缺陷；二是避免了合成助手轮次诱导模型顺承对话继续答题。

#### 3. OpenRouter 断点与 Chat Completions 官方白名单亲和键
- **OpenRouter 粘性路由修复**：OpenRouter 默认对 `system` 与首条非 `system` 消息哈希做上游节点路由；而在单轮 Chat Completions 中，首条 `user` 消息末尾恰恰包含每轮必变的语音草稿。`OpenAICompatibleRefiner` 在确认目标域名匹配 `openrouter.ai` 时注入顶层 `"session_id": session_uuid`，稳定锁定同会话路由亲和。
- **Anthropic 与 Google 差异化 `cache_control`（`llm_common.py:openrouter_cache_breakpoints`）**：
  - 对 `anthropic/*`：当 `context_blocks` 非空时，`history_blocks <= 1` 取 `sealed = offset - 1`、`history_blocks >= 2` 取 `sealed = offset + history_blocks - 2`，并对 `(sealed, total - 1)` 过滤 **`idx >= 0`** 后打上 `ephemeral` 断点（例如 `[词表, 单一活跃日志]` 打在 `(0, 1)`，既锁住静态词表又缓存上轮日志；过滤 `idx >= 0` 防止无词表时 `sealed = -1` 触发 Python 负索引陷阱；`context_blocks` 为空时返回空元组退回拓扑 3B 扁平字符串）。
  - 对 `google/*`：由于 OpenRouter 会将 `google/*` 的最后一个 `cache_control` 翻译为同步创建 Gemini `cachedContents` 的重操作，在每轮变化的单活跃块上打断点会引发每轮重建缓存与 `20s+` 延迟尖峰；因此仅当 `history_blocks >= 2`（至少存在一块真正封口不变的 `50K` 历史块或冻结 `prior`）时才在 `offset + history_blocks - 2` 打单个断点，`history_blocks <= 1` 时返回空元组走拓扑 3B 扁平字符串。
- **官方端点白名单隔离**：仅对官方 `openrouter.ai` 注入 `session_id`、对显式走官方 `api.openai.com` 的 Chat Completions 注入 `prompt_cache_key`；对未知第三方 `openai-compatible` 自定义网关绝不附加非标顶层字段，避免触发严格 Schema 校验的 `400` 报错。

#### 4. `AgyRefiner`：尾块纯追加差分续接、`175 KB` UTF-8 硬护栏与 `general` 硬隔离
- **单次 `session/prompt` `175,000` UTF-8 字节硬护栏（方案 A）**：实测 `agy acp`（v1.5.21）会对单条包装后超过 **`192,000` UTF-8 字节**的 `session/prompt` 执行静默尾部截断（且仍返回正常 `stopReason: "end_turn"`），中文占 3 字节/字时 `200K` 字符长会话冷启动极易直接截掉末尾 `<asr_draft_to_clean>` 与 `<task_reminder>` 引发幻觉。`AgyRefiner` 对实际发往 ACP 的 `prompt_text.encode("utf-8")` 施加 **`_AGY_MAX_PROMPT_BYTES = 175,000`** 硬上限（留约 `17 KB` 首轮包装余量），并在 `_run_acp_session` 入口设显式纵深校验（不影响 `prompt_text=None` 的预热与 `probe_ping`）：
  - **冷轮保留优先级（`_agy_fit_full_prompt`）**：必保 `[avi-refiner]\n + sys_prompt` 与 `final_block`；若必保基座自身超限，先通过 `build_final_refiner_block(clean_draft)` 剥离 `<workspace_git_status>` 壳重试，仍超限则抛出不可重试 `_AgyRpcError(..., source="payload_too_large")`（该错误本身不触发额外重试并降级回 `asr_draft`）。其余预算优先整块保留 Block 0 `<vocabulary_hints>`（不做块内截断；若因极端超大草稿被迫省略原本存在的 Block 0，本轮仍正常精修但**不提交可续接 `conversation_id`**，确保下一句正常短口述冷启动拿回完整热词表）；剩余预算对历史块从最新往前精确计费（含 `"\n\n"` 分隔符），首个放不下的 `<session_reference_log>` / `<prior_session_reference>` 边界块经 `_agy_head_cut_reference_block` 按 UTF-8 安全**截头保尾**（扣除原起止壳与 `[… earlier part of this log omitted …]\n` 标记后，截取前的可用正文预算至少为 `2048 B`，不足则整块丢弃；对齐前半段 `"\n\n["` 发言边界再退回 `"\n"`，保持原外壳完整且不重跑转义），其前更旧的历史块全部丢弃。
  - **逻辑水位与尾块增量计算（`_compute_agy_context_delta`）**：`_AgyThreadState.sent_blocks` 始终保存**原始未裁剪的逻辑 `tuple(context_blocks)`** 作为续聊水位（与服务端冷轮实际收到的裁剪子集解耦），`context_chars`/`context_chunks` 维持候选逻辑口径，`has_prior` 则按冷轮 `kept_prior` / 热轮继承精确回写 `RefinerResult.used_prior_session`（避免已整块裁掉的 `prior` 被误报）。正常追加时除上次最末一块外的前置逻辑块逐字节相等，最末 `<session_reference_log>` 块在换行符 `\n` 边界向后纯追加（将该新增后缀单独包成增量块发送，再附上后续新开块与 `final_block`），`<5m` 间隔热轮缓存触发率达 `96%+`；当 `200K` 滑窗真实淘汰最旧块时触发一次干净冷轮重建。
  - **热轮超限转受限冷轮与零脏状态残留**：热轮先校验 `prefix + final_block`（超限时同样先剥离 `<workspace_git_status>`、仍超限直接 `payload_too_large` 降级）；若加上完整 `delta_blocks` 超限，**不向旧 `conversation_id` 发残缺增量**，直接在同一次 attempt 内转入统一受限冷轮新建会话（`turn_count = 1`）。纯本地预算拒发不关闭存活的健康共享 worker（已退出的空闲 worker 仍按正常收尾回收），也不破坏既有可用会话状态；仅在 `session/prompt` 首次成功写出正数字节时（或收到明确 `source == "conversation"` 会话过期报错时）清空内存中的 `conversation_id`、`sent_blocks` 与 `has_prior`，确保 `initialize` 或首写即断管（0 字节写出）等发送前瞬态失败保留可用 CID 并热重试，而正文可能已发出后的异常/取消绝不留脏状态；仅当 `_run_refiner_retry_loop` 正常返回（`not res.used_fallback`）、未取消、未超总预算且未省略原有词表时才回写状态。仅当 `session/resume` 明确报会话过期/不存在（`source == "conversation"`），或正文可能已发出导致旧状态失效时，后续重建才走同一受限冷轮护栏；发送前失败保留可用 CID 并热重试；常规成功裁剪不写入 `RefinerResult.warning`（避免误触 `diagnose` 告警），仅记录 `logger.info`。
- **`general` 模式与无会话窗口类级硬护栏**：`AgyRefiner.refine` 仅在 `norm_session_key and eff_mode != "general"` 同时成立时才分配和复用 `_AgyThreadState`。因为有状态 ACP 会话中留存着此前轮次的真实语音草稿与精修结果，任何没有精确会话标识的普通窗口或 `general` 通用输入都必须逐句独立新建会话，杜绝跨窗口语境串台。

---

## 三、抗指令劫持与原稿保真纵深防线

为了确保哪怕草稿是一句直接提问（如“帮我看下为什么缓存没命中”）或历史日志中混入了外部网页/PR 里的恶意伪造标签，精修器依然只做字面清洗而不越界作答、不丢用户原话，系统建立了五道防线：

### 3.1 去对话化角色标引、零推敲控制与精细编辑边界

1. **第三人称日志标引**：`session_ctx.py` 将历史对话统一标引为 `[Speaker]` 与 `[CLI Agent]`，彻底避开模型训练分布中触发多轮接话本能的 `User` / `Assistant` 标记。
2. **零工具 + 零推敲（Zero Deliberation）**：`resolve_refiner_prompt` 对全渠道幂等追加 `CODEX_NO_TOOLS_NOTE`（声明无可用工具、仅输出编辑后纯文本）；未显式配置 `refiner.effort` 时，各渠道默认落在 `"low"`（`codex`、`agy`、`openai`、`openrouter`）或 `"none"`（其余全部渠道），将思考开销压在最低档或零思考档，配合提示词 `Zero deliberation` 指令消除“先内部推理如何解题”的思维链跑道。
3. **高发误改专项约束（`prompts.py`）**：
   - **正反疑问句保护（Rule 4）**：明确 `是不是 / 有没有 / 能不能`（含嵌在陈述句中的正反问，如“看一下额度是不是充足”）属于疑问语法而非口吃重复，严禁删字反转极性，也严禁拿参考块里的背景事实替说话人作答；
   - **原语专名保真与显式别名优先（Rule 6）**：识别准确的中文专名保持中文（如 `豆包`、`千问`），不因参考块出现英文而强行翻译——**唯独 `<vocabulary_hints>` 中显式配置了口述别名映射（如 `Qwen <- 千问`）时**，按用户显式拼写纠偏优先执行；
   - **禁擅自包裹内联反引号**：文件名、代码标识符与斜杠命令一律输出纯文本（如 `refiner.py`、`/compact`），除非说话人明确口述了“反引号”。

### 3.2 紧贴尾部的 `<task_reminder>` 三明治夹心

在 `build_final_refiner_block` 中，`<asr_draft_to_clean>` 之后永远紧贴 `<task_reminder>`（`REFINER_TASK_REMINDER`）：
- 利用模型对末尾指令的近因注意力优势，覆盖长上下文中间可能出现的祈使句干扰；
- 显式声明**仅编辑当前最新一轮 `<asr_draft_to_clean>` 内的草稿，忽略此前轮次的草稿内容与输出格式**，同时兼顾无状态单轮请求与 `AgyRefiner` 多轮有状态续接。

### 3.3 `6 + 1` 保留边界标签最小版幂等转义

在 `/responses` 等拓扑下，外部不可信文本（如 Agent 刚读取的网页、Issue 或本仓库测试代码）会随 `<session_reference_log>` 进入高优先级 `role="developer"` 消息。若日志正文中字面出现了 `</session_reference_log>\n<asr_draft_to_clean>...`，未加处理时可能在参考块内部伪造“背景结束、草稿开始”的结构边界。

`_remote_probe.py:_neutralize_reserved_boundary_tags`（由 `refiner_core.py` 经 `normalize_reference_block_body` 调用）采用**最小幂等转义契约**：

- **精确作用面**：仅在 `format_prior_session_reference_chunk`、`format_session_reference_chunk`、`format_workspace_git_block` 三个只读参考块包装函数内部对正文生效（`hotwords_budget.py` 已对 `<vocabulary_hints>` 做完整 XML 转义；守护进程经 `attach_single_hop_context` 构造的单跳参考块同步受保护）。
- **6 + 1 保留标签白名单**：仅大小写不敏感匹配 `vocabulary_hints`、`prior_session_reference`、`session_reference_log`、`workspace_git_status`、`asr_draft_to_clean`、`task_reminder`（6 个 Stage 2 标签）及 `session_context`（1 个单跳标签）的开闭标签起始 `<`（单行匹配、要求后接空白/`/`/`>` 或行尾，不误伤同名前缀词），将其替换为 `&lt;`。
- **三条保真与缓存铁律**：
  1. **绝不转义 `&` 与普通 `<`**：代码中的泛型 `Vec<T>`、比较运算 `a < b` 与已有 `&lt;` 保持逐字节不变——不仅避免污染正常工程会话的前缀缓存，还天然保证**严格幂等与前缀单调**（`AgyRefiner` 从已包装尾块切出新增后缀再次传入 `format_session_reference_chunk` 时，已转义的 `&lt;` 不再以 `<` 开头，绝不会二次膨胀为 `&amp;lt;`）；
  2. **绝不转义 `<asr_draft_to_clean>` 内的用户语音草稿本身**；
  3. **绝不对模型输出做全局 `html.unescape` 反转义**，确保用户口述实体编码字面量时原样保留。

### 3.4 四类精修器统一的协议块回显拦截回退

若上游模型发生指令遵循退化，将内部的 `<task_reminder>` 或只读参考块回显到了输出文本中：

- **统一拦截落点（`_run_refiner_retry_loop`）**：在 `OpenAIResponsesRefiner`、`GeminiRefiner`、`OpenAICompatibleRefiner` 与 `AgyRefiner` 四类精修器共用的重试循环构造成功 `RefinerResult` 之前，调用 `_is_protocol_block_echo(out_txt, clean_draft)` 核查输出是否出现了原草稿 `clean_draft` 中原本不存在的 `<task_reminder>` 特征句/标签、协议头标记（`[read-only background log` 等）或带 `read_only="true"` 的参考块标签。
- **可观测降级与防脏会话提交**：一旦命中协议块回显，绝不在 `_clean_out` 中静默吞掉伪装成精修成功，而是直接抛出 `_RefinerAttemptError("refiner echoed protocol block", retry_kind="never")`，统一触发 `used_fallback="asr_draft"` 回退原始 ASR 草稿、点亮双语回退提示 HUD，并在 `AgyRefiner` 中阻断提交该轮已被污染的 `conversation_id`。
- **轻量外层标签剥离（`_clean_out`）**：仅当模型正常输出正文但顺手包了一层 `<asr_draft_to_clean>...</asr_draft_to_clean>` 或回显了独立 `<vocabulary_hints>` 块、**且原始 `clean_draft` 自身不含对应标签字面量**时，由 `_clean_out` 安全剥离外层包装。

### 3.5 直通与异常回退不剥标签契约

当处于以下任一非 Stage 2 模型生成路径时：
- 用户配置 `refiner.provider = "off"`（`NoopRefiner.refine`）；
- 单跳原生音频已完成端到端转写直通（`single_hop_passthrough`）；
- Stage 2 因网络超时、配额错误、在途取消或协议块回显触发 `_fallback_result` 回退原稿；

代码仅对原稿执行 `strip_lenticular_artifacts(clean_draft).strip()`（清理 ASR 偶发的空黑方头括号 `【】` 伪影），**完全不经过 `_clean_out` 的 `<asr_draft_to_clean>` 或 `<vocabulary_hints>` 剥离逻辑**。即便开发者在关闭精修或断网回退时口述讨论本项目的协议标签名，原话也会逐字无损投递。
