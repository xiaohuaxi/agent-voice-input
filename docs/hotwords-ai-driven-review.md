# AI 驱动的热词增量复盘设计

个人热词表如果只进不出或缺乏真实口述反馈，很容易陷入两难：完全靠手工记忆补词会漏掉大量日常高频误听；而让运行期精修模型在后台自动猜词直接改写词表，又会引入脏词声学偏置与窄配额挤占。本文档说明 `agent-voice-input` 如何通过「确定性去噪去重 + 常规档 AI 阅读 B1 干净切片 + 确定性原文硬校验 + 四态人工裁决」闭环，在零运行期开销、持久状态零隐私正文落盘的前提下完成个人热词的持续演进。

---

## 一、家目录数据布局与双轨运行期投影

所有个人配置、归档与热词状态统一收敛于 `~/.agent-voice-input/`（受 `AGENT_VOICE_INPUT_HOME` 环境变量覆盖）：

```text
~/.agent-voice-input/            （受 AGENT_VOICE_INPUT_HOME 覆盖）
├── .env                         （本机厂商凭据，0600）
├── .gitignore                   （默认全忽略本地运行/派生数据，仅放行 hotwords/）
├── config.toml                  （本机运行配置）
├── audio/                       （可选：本机原音 MP3 归档）
├── transcripts/                 （可选：按月 YYYY-MM.jsonl 14 字段纯转录归档）
├── hotwords/                    （支持同 UID 目录级软链同步至 dotfiles 仓库）
│   ├── personal.txt             （生效个人热词表，运行期唯一热词真源）
│   └── suppress.txt             （永久拒收整词与定向危险别名，运行期绝不读取）
└── hotwords-review.json         （纯本机复盘状态单文件，0600，不进 Git，零嵌套目录）
```

### 1.1 三文件职责隔离与软链边界

| 文件 | 容量上限 | 谁读写 | 核心职责与隔离边界 |
| :--- | :--- | :--- | :--- |
| `hotwords/personal.txt` | `256 KiB` / `2,000` 条 | 用户 / CLI / `apply`（需人工确认）；守护进程只读热加载 | **运行期唯一生效真源**。保持纯文本所见即所得（`!置顶`、`规范词 <- 误听形`、`#` 注释），绝不混写频次、时间戳等机器状态。 |
| `hotwords/suppress.txt` | `256 KiB` / `2,000` 条规则 | 用户 / `apply`（当裁决 `reject` 时追加） | **永久拒收黑名单**。拦截不希望再被推荐的整词或危险误听别名；Stage 1 与 Stage 2 运行期热路径**绝不读取**，零识别开销。 |
| `hotwords-review.json` | `2 MiB` | `review_cycle.py` 独占维护 | **纯本机增量状态**。记录各源游标、已处理事件短哈希、词条建档日期、`watchlist`、`pending_proposal` 及可选短文本本机偏好 `local_note`；删除该文件绝不损毁 `personal.txt` 与 `suppress.txt` 两张人工词表，但会清空未审 `pending_proposal`、`defer` 冷却记录、`term_first_known` 建档词龄与 `local_note` 并退回近 30 天重扫。 |

**符号链接安全契约**：允许将整个 `hotwords/` 目录（或整个 `~/.agent-voice-input` 家目录）软链至同一 UID 下的受版本管理 dotfiles 仓库，实现多机同步 `personal.txt` 与 `suppress.txt`；但 `personal.txt`、`suppress.txt` 与 `hotwords-review.json` **单文件自身严禁为符号链接**（读写侧统一以 `lstat` + `O_NOFOLLOW` 拦截），防止跨目录覆盖意外目标。

### 1.2 存储与双轨运行期投影解耦

词表文件本身不迁就最窄 ASR 渠道做硬裁剪，而是在运行期按两阶段不同物理特性做双轨确定性投影（[`src/agent_voice_input/hotwords_budget.py`](../src/agent_voice_input/hotwords_budget.py)，词表解析底座见 [`hotwords.py`](../src/agent_voice_input/hotwords.py)）：

1. **Stage 1（ASR 声学偏置投影）**：
   - 按「`!` 置顶词 → 带有效 `<-` 别名的规范词 → 普通词」三层优先级保持原文件从上到下顺序选取；当某长词超出剩余字符预算时，跳过该词继续向后回填可容纳的短词。
   - 在 `agent` 模式下，为当前会话与工作区动态提取词预留 `30%` 词数槽位（第一遍个人热词字符上限控制在 `70%`），动态词填完后若有剩余配额，再由溢出的个人热词与低优先级内置词依次回填。
   - 6 类主流渠道配额：`doubao`（`50` 词 / `1,000` 字）、`openai` `gpt-transcribe`（原生 `keywords[]` `50` 词）、`openrouter`（已验证模型的原生 `keyterms[]` `50` 词）、`whisper`（`35` 词 / `353` 字）、`dashscope` `qwen3-asr-flash`（`150` 词 / `1,800` 字）、`single_hop`（`350` 条 / `3,000` 字）。
2. **Stage 2 与单跳音频（Block 0 `<vocabulary_hints>` 投影）**：
   - 仅收录 `personal.txt` 手工热词（不含会话动态词，确保日常连续口述期间字节恒定、不击穿前缀缓存）。
   - 按「`!` 置顶 → 带有效 `<-` 别名 → 普通词原文件顺序」确定性选取前 **`350` 条 / `3,000` 字符**，将 `<-` 别名展开为显式误听纠偏提示并对特殊字符做 XML 转义，固定置于精修请求最前端（详见 [`docs/refiner-context-and-caching.md`](refiner-context-and-caching.md)）。

---

## 二、为什么采用「确定性预处理 + AI 读 B1 切片 + 原文硬校验」三明治架构

在真实双端编码与日常口述语料上，单一技术路线均存在明显短板：

- **纯正则 / 词频 / PMI 统计的局限**：中文复合专名与中英混排术语边界多变，纯统计切词极易产生半截残词或把高频口头禅误判为领域词；同时增量复盘单日新增口述往往只有数十条，统计显著性不足，且无法理解跨句语义改口（如“不对，我说的是 X”）。
- **全量会话（或无差别附带助手长回复）直接喂给模型的局限**：Coding Agent 会话中，助手生成的代码、工具输出、终端日志与方案长文体量通常是用户真实口述的 `10–30` 倍。直接喂入不仅浪费大量上下文预算、冲淡口述焦点，更会导致严重的**助手词汇溢出**（模型把助手自己提及的底层库名、内部符号当作用户口述习惯词提议出来）与偶发幻觉造词。

因此，`.agents/skills/manage-hotwords/scripts/review_cycle.py` 采用三层分工的**三明治架构**：

```text
[原始多源语料: transcripts/ + Claude / Codex / Antigravity 主会话]
       │
       ▼  1. 确定性无锁预处理 (prepare)
  • 48h 重叠游标截取 + redact_secrets 脱敏 + 剥离代码块/粘贴/日志/路径/URL
  • 过滤 refiner_fallback=true 与 ASR 热词循环背诵脏记录
  • 双源 1:1 关联去重（Tier 1 跨机会话对齐 + user_revert 识别 / Tier 2 同机唯一对齐）
  • 按会话边界封包 25K–35K 字符 B1 切片（纯用户发言为主，仅信号邻域 ±2 轮带 turn_id 去重后的末条实质助手回复）
       │
       ▼  2. 常规档模型语义阅读 (AI Reading + 可选 expand-turns)
  • 结合会话语境识别个人专名、高频术语与真实误听纠错对
  • 仅输出结构化 op、canonical/wrong、白名单 reason_codes 与 cited_event_ids（禁自由文本）
       │
       ▼  3. 确定性原文硬校验与投影门禁 (verify)
  • 原文逐字存在性核验（拦截仅出现在助手回复中的溢出词与幻觉词）
  • add_alias 三条确定性纠错链闭合核验 + 全量 user_revert 反证扫描
  • 写侧零告警校验（禁 <=2 字符短别名、<=5 别名上限、零碰撞）+ suppress.txt 严格拦截
  • 单日弱证据自动分流 watchlist + 实时计算 6 渠道双模式与 Stage 2 精确投影 diff
```

**B1 切片机制要点**：
- 单批目标控制在 `25,000–35,000` 字符（约 `14K–18K` tokens），严格在会话边界切分；超长单会话在轮次边界切分并保留前 `2` 轮只读上下文重叠（不重复附带已展开的助手回复）。
- 默认只展示去噪后的用户发言（`USER:`）以及确定性提取的新增词级差异（`DIFF:`）或回改差异（`USER_REVERT:`）。
- 仅当某事件命中 `user_correction_signals`、`assistant_echo_signals`、`user_revert` 或 `novel_diffs` 四类信号之一时，才在该事件前后 `±2` 轮窗口内附带**末条实质助手回复** `ASST(last)`（跳过工具调用中间进度播报），且在同一会话内按 `turn_id` 严格去重；若模型阅读时需补看某轮助手回复，可通过 `review_cycle.py expand-turns --work-dir ... --turn-id ...` 按需查询。

---

## 三、双源关联去重、反证识别与防自激契约

当用户开启 `[archive].save_transcripts = true` 时，同一句语音会先写入本机 `transcripts/YYYY-MM.jsonl`，随后粘贴发送到终端或桌面端，再次出现在 Claude Code、Codex 或 Antigravity 的会话日志里。若直接合并统计，同一句话会被算作“两个不同来源的独立事件”，虚增跨源置信度。

`deduplicate_and_align_events` 在过滤 `seen_events` **之前**先按精确时间戳升序做 1:1 贪心对齐（仅当配对双方所有原始事件短哈希均已在 `seen_events` 中时才整条跳过，确保 48h 重叠窗边界不拆散配对）：

### 3.1 Tier 1：同 `agent + agent_session_id` 精确与跨机配对

当转录记录携带 `agent` 与 `agent_session_id`（`v0.18.3+` 14 字段归档）时，按 `(agent, raw_session_id)` 索引候选会话轮次，**明确允许跨主机配对**（例如本地 `mac` 守护进程收音转写，经 SSH 投递到远端 `wsl2` 或 Linux 主机的 CLI 会话），精确时间戳搜索窗为 **`[-2m, +30m]`**，按时间距离从近到远分三级匹配：

1. **归一化全文精确匹配（`tier1_exact`）**：剥离空白与标点并做 `NFKC` 小写化后完全一致，1:1 锁定并消费该轮文本。
2. **同会话子串匹配（`tier1_substring`）**：当归一化长度 `>= 8` 且作为子串出现在该轮剩余未认领文本中时命中，覆盖“用户在一次提问中连续口述多段”或“口述前后手动敲字补充”的高频场景，并在剩余缓冲中扣减已匹配片段防止重复认领。
3. **长句 `user_revert` 反证识别（`tier1_fuzzy_revert`）**：当归一化长度 `>= 20`、未命中前两级，但在窗口内存在**唯一**一条 `SequenceMatcher` 相似度 `>= 0.90` 的提交文本时，比对精修终稿 `final` 与用户最终发出的 `submitted_user`：
   - 提取词级替换差异、单字同音回改的 `±2` 字上下文短语（如精修误改为某专业词后被用户手动改回日常词），以及 `draft -> final -> submitted_user` 还原链；
   - 一旦确认存在回改（`user_revert = true`），`verify` 会在全量事件索引（`_scan_all_revert_refs`）中检索该 `(canonical, wrong)` 词对的反证指针写入 `revert_refs`，**自动阻断对应误听别名（`add_alias`）进入 `pending_proposal`**（含禁止后续从 `watchlist` 跨夜晋升，以及在多晚合并时将已累积 `revert_refs` 的待审项降回 `watchlist`）。

### 3.2 Tier 2：无会话 ID 同机唯一匹配与 `uncertain_match` 遮蔽

对于历史 12 字段归档、`general` 模式或未绑定具体会话 ID 的转录记录，退入保守的 **Tier 2**：

- **严格同主机隔离（Same-host only）**，精确时间窗收紧至 **`[-2m, +10m]`**，且要求归一化长度 **`>= 12`**；
- 仅当窗口内存在**唯一**精确或子串命中（且无仅具日期精度的模糊同文干扰）时才合并为配对事件；
- 若出现多候选并列，或时间戳非 `exact`（如仅具日期/文件修改时间精度）**且存在同文或子串文本命中**时，绝不强行合并，而是将该转录标记为 `uncertain_match = true`（无文本命中则不打该标记）。在 `verify` 核算独立事件与跨日票数（`_effective_vote_stats`）时，任何与同机同日（或 `[-2m, +10m]` 跨 UTC 零点）会话轮次重叠的 `uncertain_match` 转录均被自动遮蔽，不会产生双倍计票。

### 3.3 防既有别名自激与脏记录拦截

- **拆分 `novel_diffs` 与 `existing_alias_hits`**：如果 `personal.txt` 中已配置 `Qwen <- 千问`，日常口述中 Stage 2 将 `千问` 替换为 `Qwen` 属于预期内命中，配对器会将其归入 `existing_alias_hits` 并在 `verify` 中以 `existing_alias_self_excitation` 拒绝作为新别名证据，切断“旧规则改写 → 复盘当作新采纳证据”的自我强化回环。
- **前置剔除 ASR 循环背诵污染**：在进入配对与沉睡词统计前，统一调用 `is_asr_hotword_loop_dirty` 丢弃偶发的热词表背诵脏记录，防止假阳性拉高词频或掩盖真实沉睡词。

---

## 四、`suppress.txt` 规则与 `hotwords-review.json` v1 状态契约

### 4.1 `hotwords/suppress.txt` 独立语法与分级门禁

`suppress.txt` 由 `hotwords.py` 中的 `parse_suppress_text` 独立解析，不复用 `personal.txt` 解析器：

- **两类规则语法**（大小写不敏感，支持 `#` 注释与全/半角逗号，总展开规则上限 `2,000` 条）：
  - `Term`：**整词永久屏蔽**——阻断该规范词的 `add_term` 及其名下所有 `add_alias` 提案；
  - `Term <- 误听形1, 误听形2`：**定向别名屏蔽**——仅屏蔽指定危险误听形，不影响 `Term` 本身及其他安全别名的提议。
- **与 `personal.txt` 刻意区分的边界**：
  - 不设单条 `5` 个别名上限，不报 `2` 字符短别名告警，且允许不同规范词同时屏蔽同一个高频误听词；
  - 裸 `!` 前缀视为非法行告警跳过（字面 `!` 开头词条支持 `\!` 转义）；
  - **显式追踪 `<-` 防静默扩大化**：若某行写了 `Foo <-` 但右侧为空或全部为非法控制字符片段，整行作为非法行跳过并记录告警，**绝不静默退化为整词屏蔽 `Foo`**。
- **产品宽松 vs Skill 严格双轨门禁**：
  - **产品 CLI（`agent-voice-input hotwords check`）**：检测到 `personal.txt` 与 `suppress.txt` 存在规则重叠或 `suppress.txt` 含格式告警时，展示 `[SUPPRESS WARN]` 提醒，但保持 `ok = true`、退出码为 **`0`**（用户手工写入 `personal.txt` 的词条始终优先，不阻塞日常使用）；
  - **Skill 工具链（`validate_hotwords.py --suppress` 与 `review_cycle.py`）**：`validate_hotwords.py --suppress` 遇 `suppress.txt` 不可读、行级格式告警或与候选表冲突一律 **fail-closed 返回非 `0`**；`review_cycle.py` 在读侧遇 `suppress.txt` 不可读错误（`has_read_error`：软链、超限、坏编码等）时立即直接报错，单条 AI 候选命中 `suppress.txt` 时在 `verify` 中归入 `rejected_candidates` 拦截，而 `suppress.txt` 的行级格式告警或残余冲突则在 `verify` / `apply` 调用的 `validate_hotwords` 门禁中返回非 `0`。

### 4.2 `hotwords-review.json` v1 结构与隐私防线

`hotwords-review.json` 严格锁定 `schema_version: 1`（非整型、布尔值或未知版本号一律抛 `ReviewStateSchemaError` 停机，绝不静默覆盖）：

```json
{
  "schema_version": 1,
  "updated_at": "2026-11-30T04:00:12+00:00",
  "local_note": "本端 mac，默认经 SSH wsl 汇总 wsl2 语料",
  "cursors": {
    "mac:transcripts": "2026-11-30T04:00:00+00:00",
    "mac:agy": "2026-11-30T04:00:00+00:00"
  },
  "seen_events": {
    "2026-11-29": ["3a91bc04e812", "7f02d19ca440"]
  },
  "term_first_known": {
    "ghostty": "2026-10-01",
    "worktree": "2026-11-15"
  },
  "watchlist": {
    "alias:0053c2ed0753": {
      "kind": "alias",
      "canonical": "Worktree",
      "wrong": "沃克吹",
      "first_seen": "2026-11-29",
      "last_seen": "2026-11-29",
      "days": ["2026-11-29"],
      "hosts": ["mac"],
      "sources": ["transcripts"],
      "reason_codes": ["draft_final_diff"],
      "evidence_refs": ["tr:mac:2026-11-29:4b81e20a"],
      "revert_refs": [],
      "deferred_at": null,
      "deferred_until": null
    }
  },
  "pending_proposal": {
    "proposal_id": "20261130-040012-8a3f",
    "created_at": "2026-11-30T04:00:12+00:00",
    "updated_at": "2026-11-30T04:00:12+00:00",
    "next_item_seq": 2,
    "window": {
      "from_ts": "2026-11-28T04:00:00+00:00",
      "to_ts": "2026-11-30T04:00:00+00:00",
      "hosts": ["mac"],
      "sources_covered": ["mac:agy", "mac:transcripts"],
      "sources_incomplete": []
    },
    "items": [
      {
        "id": "p1",
        "op": "add_term",
        "canonical": "Ghostty",
        "wrong": "",
        "tier_hint": "plain",
        "reason_codes": ["draft_final_diff", "multi_day"],
        "days": ["2026-11-28", "2026-11-29"],
        "hosts": ["mac"],
        "sources": ["agy", "transcripts"],
        "evidence_refs": ["tr:mac:2026-11-28:19fa002c", "agy:mac:2026-11-29:71cd883e"],
        "revert_refs": [],
        "independent_events": 2,
        "first_proposed_at": "2026-11-30T04:00:12+00:00"
      }
    ]
  }
}
```

关键状态治理不变量：

1. **零自由文本隐私红线与顶层 `local_note` 隔离**：状态校验器与 `verify` 共同封禁候选及状态条目内的 `reason`、`reason_text`、`explanation`、`note`、`notes`、`local_note`、`snippet`、`excerpt`、`quote`、`raw_text` 字段，防止模型在理由字符串中夹带用户私密口述原话落盘；盘上只存 9 个白名单 `reason_codes` 与短哈希定位符（`<src>:<host>:<YYYY-MM-DD>:<8hex>`），展示时由脚本模板确定性渲染中文说明。仅状态根对象允许可选字符串字段 `local_note`（上限 `500` 字符、拒非换行/制表控制字符并经 `redact_secrets` 脱敏，键存在时不可为 `null`），仅用于交互模式下经用户明确指示、由 `review_cycle.py set-note --note-stdin`（或 `--clear`）持外层目录锁原子更新本机工作流与主机偏好，由 `show-pending` 透传；正常读取有效状态时 `apply` 与 `commit-dreaming` 原样保留（遇损坏执行 `--reset-corrupt` 重建时会一并清空；凌晨无人值守 Dreaming 严禁改写或在 stdout 打印 `local_note`）。
2. **游标单调推进与 `seen_events` 重叠保护**：`cursors` 统一转 UTC 比较且仅对 `status == "ok"` 并完成全部触及批次 `verify` 的来源推进；下次 `prepare` 自动从 `cursor - 48h` 起扫以吸收跨时区/晚落盘记录。`seen_events` 保留 `45` 天、总上限 `20,000` 条，淘汰时优先裁剪 3 天保护窗之前的旧日期；若近 `3` 天重叠窗自身突破 `20,000` 条则抛 `SeenEventsOverflowError` 拒绝提交，宁可报错分拆窗口也不静默破坏 48h 去重。
3. **`watchlist` 无碰撞键、幂等计频与跨夜晋升**：键采用 `json.dumps([kind, canonical.lower(), wrong.lower()], ensure_ascii=False)` 的 SHA-1 前 12 位（`"{kind}:{12hex}"`，免疫词条自身含分隔符碰撞），以日期集合并集 `days`（保留最近 `12` 天）幂等计频；单日弱证据先沉淀在 `watchlist`，超过 `60` 天无新证据的普通弱项自动衰减，容量封顶 `400` 条且最高优先级保护活跃 `defer` 项；跨夜自动晋升（`promote_eligible_watchlist_entries`）**仅针对 `term` 与 `alias` 两类新增项**——在无任何历史 `revert_refs` 且满足 `can_repropose_deferred`（越过 `deferred_until` 冷却期并在 `deferred_at` 之后出现新一天独立证据）的前提下，`alias` 累积满 `2` 天或具备 `user_correction` 即晋升，`term` 累积满 `2` 天或具备 `user_correction` / 经核实的 `draft_final_diff` 即晋升入 `pending_proposal`。
4. **`pending_proposal` 多晚合并与四态裁决**：连续多晚运行无人值守 Dreaming 而白天未审阅时，保留原 `proposal_id` 与单调递增的 `next_item_seq`（已决断移除的 `pN` 绝不回填重用），自动与最新 `personal.txt` / `suppress.txt` 对账，同词互斥操作（如 `add_term` 与 `remove_term`、`pin` 与 `unpin`）并列保留并标注 `conflict: true` 交人工裁决，超出 `40` 条上限或单规范词 `5` 别名上限的溢出项回流 `watchlist`。人工审阅支持 `accept`（写 `personal.txt`）、`reject`（写 `suppress.txt`，既有词维护类操作除外）、`defer`（回流 `watchlist` 冷却 14 天）与 `undecided`（留存待审）四态。

---

## 五、并发锁序、原子写与半写崩溃恢复

### 5.1 零 `.lock` 文件与全局固定目录锁序

由于 `hotwords/` 常软链至受 Git 管理的 dotfiles 仓库，在目录内创建 `.lock` 哨兵文件会污染工作树状态。因此系统统一对目录文件描述符执行 `fcntl.flock(LOCK_EX)`，并强制执行全局唯一加锁顺序（[`review_state.py`](../.agents/skills/manage-hotwords/scripts/review_state.py)）：

1. 先锁外层 `realpath(<app_home>)` 目录 fd（保护 `hotwords-review.json`）；
2. 再锁内层 `realpath(hotwords/)` 目录 fd（与 CLI `hotwords add/remove` 的 `hotwords_edit_lock` 互斥）；若两者 `(st_dev, st_ino)` 相同则仅加锁一次避免自死锁；
3. **无锁计算、持锁微秒提交**：SSH 采集、语料分批、AI 推理及人工交互等待全程**不持锁**；仅在 `commit-dreaming` 或 `apply` 落盘阶段按上述双层锁序加锁（`set-note` 仅改写 `hotwords-review.json`，单独持外层 `<app_home>` 目录锁，不锁 `hotwords/`），锁内严禁重入公开 `add_hotwords` / `remove_hotwords`，统一调用 `replace_hotwords_file_if_unchanged(..., already_locked=True)`。

### 5.2 独立 `2 MiB` 持久原子写与三文件固定写序

- `hotwords-review.json` 不复用词表文件的 `256 KiB` 写原语，而是通过专用 `atomic_write_review_state`（上限 `2 MiB`）在同目录以 `O_CREAT | O_EXCL | O_NOFOLLOW` 创建 `0600` 临时文件，完成 `flush()` + `os.fsync(fd)` 后执行 `os.replace` 原子替换并 `_fsync_dir` 刷盘父目录。
- `apply` 同时涉及最多三个文件时，不引入复杂的跨文件预写日志（WAL），而是依赖**单文件原子替换 + 严格写入顺序 + 对账/目标哈希幂等重试**：
  1. **`personal.txt`**（最先落盘生效词表）
  2. **`suppress.txt`**（其次落盘拒收规则）
  3. **`hotwords-review.json`**（最后推进状态与清理已决提案）

**崩溃恢复与幂等保证**：
- 若进程在写完第 1 步或第 2 步后、写第 3 步前意外中断，下次运行 `show-pending` 时，`reconcile_proposal_item` 会在内存中只读对账（`show-pending` 自身不改写磁盘），自动跳过已在 `personal.txt` / `suppress.txt` 中生效的陈旧项，并由后续 `apply`（含全部条目均已跳过时对该 `proposal_id` 执行的空 `decisions: {}` `apply`）或下一轮 `commit-dreaming` 将 `hotwords-review.json` 落盘收敛；
- 若调用方携带 `apply --dry-run` 返回的 `expected_*_sha256` 与 `target_*_sha256` 重新执行同一份 `decisions.json`，`apply` 的前置 CAS 检查不仅接受未写入前的 `expected_*_sha256`，还能精确识别磁盘字节已等于 `target_*_sha256`（且与本次计算出的目标字节完全一致）的半写完成态，安全跳过已落盘文件并完成剩余文件与 `hotwords-review.json` 收敛；若是第三方终端并发插入了其他修改，则抛出 `HotwordsConcurrentEditError` 中止并提示重新对账。
- 若 `hotwords-review.json` 因外力发生 JSON 截断或字段损坏，读取侧默认 fail-closed 报错，要求先完成一轮完整 30 天无错冷扫（`prepare --reset-corrupt` → `verify` 产出 `reset_corrupt_cold_rescan = true`）后方可传 `--reset-corrupt` 重建落盘。

---

## 六、沉睡词治理与三道防误杀护栏

随着项目切换，早期录入的词条可能长期不再口述，白白占据窄配额渠道（如 `whisper` 35 词、`doubao` / `openai` / `openrouter` 50 词）或 Stage 2 Block 0（`350` 条 / `3,000` 字）预算。当候选投影后满足 Stage 2 条目/字符占用 `>= 85%`，或 `dashscope` / `doubao` 在 `general` / `agent+20dyn` 模式下出现新增被挤出的个人词时，`verify` 与 `show-pending` 会自动给出 `dormant_scan_recommended` 提示。

`review_cycle.py dormant-scan` 默认对近 `90` 天全来源去重语料做确定性逐字复扫（一个词条只要规范词或任一别名命中过 1 次即判活跃；双端执行 `--days 90` 时须单独导出远端 `--days 90` 采集包传入 `--merge-json`，避免复用 30 天增量包触发 `remote_window_too_short`），由 `dormant-scan` 执行完整跨源覆盖守卫与三道护栏分类，`verify` 则对携带 `budget_pressure_dormant` 的候选执行写前二次硬拦截：

1. **跨源完整性守卫（`dormant-scan` `coverage_insufficient`）**：当指定 `--expected-hosts` 缺少远端机器采集包、远端时间窗短于要求窗口、任一数据源报错或扫描语料为空时，`dormant-scan` 拒绝将零命中词标为可删除态，统一冻结为 `insufficient_coverage_hold`。
2. **护栏一：新词建档满 60 天保护（`new_term_age_protection`）**：依据 `hotwords-review.json` 中的 `term_first_known`，建档未满 `60` 天（`--min-age-days` 硬下限 `>= 30`）或尚无建档日期的词条在 `dormant-scan` 中归入 `protected_new`；`verify` 同步二次拦截携带 `budget_pressure_dormant` 的 `<60d` 新词 `remove_term` / `reposition`。
3. **护栏二：行内 `# keep` 永久豁免（`inline_keep`）**：用户在 `personal.txt` 词条同行末尾写有 `# keep` 注释（大小写不敏感）的词条在 `dormant-scan` 中归入 `protected_keep`；`verify` 同步二次拦截携带 `budget_pressure_dormant` 针对 `# keep` 词条的 `remove_term` / `reposition`。
4. **护栏三：`!` 置顶与人名/生活词仅确认（`confirm_only`）**：
   - 所有带 `!` 前缀的置顶词在 `dormant-scan` 中归入 `confirm_only_pinned`，且 `verify` 二次硬拦截携带 `budget_pressure_dormant` 的置顶词自动 `remove_term`；
   - 同行注释含人名/亲友/同事/生活标记，或符合 2–3 字常见中文姓氏特征（排除“器/机/端/库/表/码”等技术词尾）的词条由 `dormant-scan` 归入 `confirm_only_personal_life`，仅展示给用户人工判断是否保留（Agent 不为 `protected_*`、`confirm_only_*` 或 `insufficient_coverage_hold` 生成自动删除候选），防止因编码会话未提及亲友或行政用词而误删日常高频生活热词。
