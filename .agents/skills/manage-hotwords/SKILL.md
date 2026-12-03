---
name: manage-hotwords
description: 冷启动建表、AI 驱动增量复盘、审阅昨夜待审热词提案（pending_proposal）、排查误听别名或清理沉睡词时加载；日常仅增删一两个词条或常规语音链路开发与诊断不加载。
---

# 个人热词 AI 增量复盘与维护（manage-hotwords）

面向 macOS、WSL2 与 Linux 环境，围绕 `~/.agent-voice-input/`（受 `AGENT_VOICE_INPUT_HOME` 覆盖）下的生效词表 `hotwords/personal.txt`、屏蔽表 `hotwords/suppress.txt` 与纯本机复盘状态 `hotwords-review.json`，完成待审提案裁决、AI 驱动增量复盘、无人值守定时 Dreaming、沉睡词治理与冷启动建表。既支持 `/manage-hotwords` 显式调用，也支持用户语音口述触发（如审阅昨夜待审热词提案、复盘近期热词、排查误听别名或清理沉睡词）。日常仅增删一两个词条直接运行 `agent-voice-input hotwords add/remove`，无需走本流程。底层去重、状态 Schema 与锁恢复机制详见 `docs/hotwords-ai-driven-review.md`（日常调用无需预读）。

## 安全、隐私与模型红线

- 红线（只读抽取、零正文外泄、仓外独占隔离）：语料抽取与 `prepare` 对所有用户数据源严格只读；中间切片、候选 JSON 与跨端采集包必须落入仓库及数据目录外的新建独占 `0700` 目录与 `0600` 文件（拒绝仓内路径、符号链接与既有非空目录），流程结束后立即删除新建临时目录与双端 `--collect-local` 导出包。严禁将口述原文、`draft`/`final` 或私密专名打印到无人值守 stdout、写入代码仓库或记入公共日志。
- 红线（白名单 `reason_codes`，禁自由文本理由）：候选 JSON 与 `hotwords-review.json` 的 `watchlist`/`pending_proposal` 条目严禁包含 `reason`、`reason_text`、`explanation`、`note`、`notes`、`local_note`、`snippet`、`excerpt`、`quote`、`raw_text` 等任何 AI 自由文本字段（`verify` 与状态校验器直接拦截），一律只用白名单 `reason_codes` 枚举与事件 ID；仅状态根对象允许可选 `local_note`（用户明确批准的简短本机偏好，上限 500 字符、拒非换行/制表控制字符、自动脱敏），严禁写入语音原文、词条正文或凭据。
- 红线（先拍板后改词表，Dreaming 绝不触碰词表）：**未获用户明确确认前**，严禁修改 `personal.txt` 或 `suppress.txt`。凌晨无人值守 `commit-dreaming` 仅允许原子更新本机 `hotwords-review.json`（推进游标、合并 `watchlist` 与 `pending_proposal`，正常读取有效状态时原样保留 `local_note`），绝不写入 `personal.txt` 或 `suppress.txt`，严禁改写 `local_note`，且 stdout 仅输出纯计数摘要、绝不打印任何词条或 `local_note`。
- 红线（落盘前硬校验与严格屏蔽门禁）：增量复盘流必须经 `review_cycle.py verify`（及 `apply`）完成原文逐字与纠错链硬校验、写侧零告警校验（0 解析告警、0 条 2 字符别名告警、`<=5` 别名、零碰撞）及 `suppress.txt` 严格门禁；冷启动建表流基于 `extract_corpus.py` 聚类实证筛词，并通过 `validate_hotwords.py` 完成写侧零告警、6 渠道投影与已存在 `suppress.txt` 的严格非零冲突检查。`hotwords-review.json` 遇高版本、软链或 JSON 损坏默认 fail-closed 停机报错，未获用户确认放弃未审状态与 `local_note` 前不得传 `--reset-corrupt`。
- 模型档位：逐批语义阅读 B1 切片统一使用**常规档**模型，不用轻量档凑数，也无需无故升最强档。

## 前置检查：优先审阅待审提案（`show-pending`）

每次交互进入本 Skill（无论用户口述复盘热词还是点名审阅提案），第一步先检查是否存在未决的 `pending_proposal`（例如昨夜定时 Dreaming 产出或上次留存 `undecided` 的条目）：

```bash
python3 .agents/skills/manage-hotwords/scripts/review_cycle.py show-pending --json
# 人类可读视图直接运行不带 --json 的 show-pending
```

`show-pending` 仅在内存中只读对账，不改写磁盘：
- 若返回的 `local_note` 非空，按其中的本机偏好执行后续流程（例如本端 `host-label`、默认拉取的远端 SSH 别名与标签等）。仅在交互模式下获用户明确指示记住、更新或清除本机偏好时，先将偏好文本用文件写入工具落入仓外独占 `0700` 目录下的 `0600` 临时文件（不经外层 shell 命令行传正文），再经 `--note-stdin` 重定向持锁原子更新并在退出时（无论成败）立即删除临时目录（清除传 `--clear`），严禁手工直接编辑 `hotwords-review.json`：
  ```bash
  # 先以文件写入工具创建 $WORK_DIR/note.txt（chmod 600），再重定向输入（无论成败均清理并保留退出码）
  (trap 'rm -rf "$WORK_DIR"' EXIT; python3 .agents/skills/manage-hotwords/scripts/review_cycle.py \
    set-note --note-stdin < "$WORK_DIR/note.txt")
  ```
- 若 `has_pending == false` 但 `proposal_id != null`（盘上旧提案的所有条目均已由外部手工处理、归入 `reconciled_skipped`），**先**对该 `proposal_id` 执行一次不带 `--verified` 的空裁决 `apply` 将盘上陈旧提案落盘清空，再进入后续新一轮 `prepare -> verify -> apply --verified`（否则残留的非空盘上提案会阻断 `apply --verified`）：
  ```bash
  printf '{"proposal_id":"%s","decisions":{}}\n' "<proposal_id>" | \
    python3 .agents/skills/manage-hotwords/scripts/review_cycle.py apply --decisions -
  ```
- 若 `has_pending == true`，**先**按以下步骤完成现存提案裁决（盘上存在未审 `pending_proposal` 时，`apply --verified` 拒绝跨目标合入新批次）：

1. 向用户清晰展示实时对账后的待审项（含编号 `p1..pN`、操作类型、确定性中文依据摘要、是否存在 `[CONFLICT]` 互斥冲突）以及 6 渠道双模式（`general` + `agent+20dyn`）与 Stage 2（`350` 条 / `3,000` 字）投影 diff；若提示 `dormant_scan_recommended`，一并告知高水位原因。
2. 请用户按四态裁决每条提案：
   - `accept`：采纳写入 `personal.txt`（互斥冲突项不可同时 `accept`）；
   - `reject`：永久拒收，`add_term` / `add_alias` 自动追加至 `hotwords/suppress.txt`（既有词的 `pin`/`unpin`/`reposition`/`remove_*` 拒绝不会误屏蔽整词）；
   - `defer`：暂缓退回 `watchlist` 并记录 14 天冷却（到期且在 `deferred_at` 之后出现新一天独立证据才重提）；
   - `undecided`：保留在 `pending_proposal` 供下次继续审阅。
   - 交互式多选引导：仅限交互模式。当待审项较多且当前宿主支持多选提问工具（如 `ask_question`）时，先说明投影变化与关键取舍，再按操作类型或主题拆成若干紧凑多选组让用户勾选 `accept`，并附一题单选定未勾选项的默认去向（推荐默认 `defer`，保留再单挑永久 `reject` 的入口）；若存在 `[CONFLICT]` 互斥冲突则在选项文案中标明。不支持多选 UI 时退回编号表与简写回复。
3. 当用户仅部分勾选或调整选择时，先用 `apply --dry-run` 重算所选子集的精确 6 渠道投影 diff 供确认；若跑了 `--dry-run`，将其返回的 `target_personal_sha256` 与 `target_suppress_sha256` 合回 `decisions.json`（保障半写中断后的幂等重试）再执行正式 `apply`：

```bash
WORK_DIR="$(mktemp -d /tmp/avi-hw-apply.XXXXXX)" && chmod 700 "$WORK_DIR"
# expected_suppress_sha256 填入 show-pending --json 的 suppress_sha256 字符串；suppress.txt 不存在时填字面 null
cat > "$WORK_DIR/decisions.json" <<'EOF'
{
  "proposal_id": "<show-pending --json 的 proposal_id>",
  "expected_personal_sha256": "<show-pending --json 的 personal_sha256>",
  "expected_suppress_sha256": "<show-pending --json 的 suppress_sha256，不存在时为 null>",
  "decisions": {
    "p1": "accept",
    "p2": "reject",
    "p3": "defer",
    "p4": "undecided"
  }
}
EOF
chmod 600 "$WORK_DIR/decisions.json"

# 部分勾选先预览子集 6 渠道 diff（不写盘），并将输出的 target_personal_sha256 / target_suppress_sha256 合回 decisions.json
python3 .agents/skills/manage-hotwords/scripts/review_cycle.py apply \
  --decisions "$WORK_DIR/decisions.json" --dry-run

# 用户确认后按固定锁序与写序原子落盘，成功后清理临时目录
python3 .agents/skills/manage-hotwords/scripts/review_cycle.py apply \
  --decisions "$WORK_DIR/decisions.json" && rm -rf "$WORK_DIR"
```

## 流程一：手动交互式增量复盘（单机或双端）

确认盘上已无待审或待清的 `pending_proposal`（`proposal_id == null`）且需扫描新增语料时，按「确定性 `prepare` → 常规档模型读 B1 切片 → 确定性 `verify` → 用户四态拍板 → `apply`」执行：

1. 双端可选预拉取（如主端 macOS 合并远端 WSL2）：先在远端仓外独占 `0700` 目录运行只读 `--collect-local` 导出 `0600` 采集包（窗口须覆盖远端上次游标减 48h，首次默认 `--days 30`），安全传回主端仓外独占 `0700` 目录：

```bash
# 远端机器执行（stdout 仅打印路径与计数，零正文）
REMOTE_DIR="$(mktemp -d /tmp/avi-hw-remote.XXXXXX)" && chmod 700 "$REMOTE_DIR"
python3 .agents/skills/manage-hotwords/scripts/extract_corpus.py \
  --days 30 --host-label wsl2 \
  --collect-local --out-file "$REMOTE_DIR/avi-remote-wsl2.json"
```

2. 无锁增量准备与 B1 切片（自动按游标回看 48h 重叠窗去重，缺状态文件退回近 30 天）：

```bash
WORK_DIR="$(mktemp -d /tmp/avi-hw-prep.XXXXXX)" && chmod 700 "$WORK_DIR"
# 单机去掉 --merge-json 即可；双端将远端包放入另一个独占 0700 目录传入 --merge-json
python3 .agents/skills/manage-hotwords/scripts/review_cycle.py prepare \
  --host-label mac \
  --work-dir "$WORK_DIR/run" \
  --merge-json "$MERGE_DIR/avi-remote-wsl2.json"
```

3. 常规档模型逐批阅读 `<work_dir>/batch_*.txt`（每批 `25K–35K` 字符，去噪纯用户发言为主，含纠错/回退/新异动信号处已自动附带 `turn_id` 去重后的末条实质助手回复 `ASST(last)`）。若某轮需补查未自动展开的末条实质助手回复，按需调用并核对返回 JSON 中的 `missing` 列表为空：

```bash
python3 .agents/skills/manage-hotwords/scripts/review_cycle.py expand-turns \
  --work-dir "$WORK_DIR/run" --turn-id "<batch 标头 turn= 后的完整值，如 codex:...#t7>"
```

阅读时遵守《误听别名与筛词准则》，将结构化候选写入 `<work_dir>/candidates.json`（`0600`）。所有已读完的 `batch_id`（**含零候选批次**）均须写入顶层 `"batches_completed"`，否则 `verify` 会判定存在 `unverified_batches` 拒绝推进游标：

```json
{
  "batches_completed": ["batch_001", "batch_002"],
  "candidates": [
    {
      "op": "add_term",
      "canonical": "Ghostty",
      "wrong": "",
      "tier_hint": "plain",
      "reason_codes": ["draft_final_diff"],
      "cited_event_ids": ["E0003", "E0019"]
    },
    {
      "op": "add_alias",
      "canonical": "Worktree",
      "wrong": "沃克吹",
      "tier_hint": "aliased",
      "reason_codes": ["draft_final_diff", "multi_day"],
      "cited_event_ids": ["E0008", "E0024"]
    }
  ]
}
```

合法枚举值：
- `op`：`add_term` | `add_alias` | `remove_term` | `remove_alias` | `pin` | `unpin` | `reposition`
- `tier_hint`：`pinned` | `aliased` | `plain` | `""`
- `reason_codes`（非空数组，严禁自由文本字段）：`draft_final_diff`、`user_correction`、`assistant_echo`、`user_revert`、`semantic_domain_term`、`multi_day`、`cross_host`、`budget_pressure_dormant`、`conflict_with_suppress`

4. 运行确定性原文硬校验与 6 渠道投影 diff 门禁（拦截幻觉词、仅出现在助手回复中的溢出词、未落同一纠错链的别名、`<=2` 字符别名与碰撞，将单日弱证据分流至 `watchlist_updates`）：

```bash
python3 .agents/skills/manage-hotwords/scripts/review_cycle.py verify \
  --manifest "$WORK_DIR/run/manifest.json" \
  --candidates "$WORK_DIR/run/candidates.json"
```

5. 按前置检查的提案展示与交互式多选引导规则，向用户呈现通过校验的提案项、6 渠道与 Stage 2 投影 diff（若先跑了 `apply --verified "$WORK_DIR/run/verified_delta.json" --decisions ... --dry-run` 预览子集，同样将返回的 `target_*_sha256` 合回 `decisions.json`）；获用户四态确认后执行 `apply --verified "$WORK_DIR/run/verified_delta.json" --decisions "$WORK_DIR/run/decisions.json" && rm -rf "$WORK_DIR"`（一次性推进游标、按序落盘并在成功后清理临时目录，同步删除远端临时包），最后核对 `agent-voice-input hotwords list --json` 中 `diagnostics.warnings_count == 0`。

## 流程二：凌晨无人值守定时 Dreaming 模式

无人值守任务只做「增量挖掘 + 硬校验 + 写入 `hotwords-review.json` 待审队列」，把最终修改权留给白天人工 `show-pending`：

1. 执行链：`prepare`（双端可先经非交互只读 SSH 拉回远端 `--collect-local` 包）→ **常规档**模型读 `batch_*.txt` 生成 `candidates.json` → `verify` → `commit-dreaming`（成功后紧接 `&& rm -rf` 清理临时目录）：

```bash
python3 .agents/skills/manage-hotwords/scripts/review_cycle.py commit-dreaming \
  --verified "$WORK_DIR/run/verified_delta.json" && rm -rf "$WORK_DIR"
```

2. 无人值守硬约束：`commit-dreaming` **绝不修改 `personal.txt` 或 `suppress.txt`**（多晚未审时自动保留原 `proposal_id`、单调递增 `pN`、并列标记互斥冲突，超 40 条上限的弱项回流 `watchlist`）；`commit-dreaming` 自身 stdout 仅输出计数摘要，外层无人值守 Agent 整场调度须丢弃输出（勿重定向至公共 `/tmp` 日志文件防泄漏阅读过程或暴露给其他 UID）。
3. 本机定时调度示例（macOS `crontab` 或 `launchd` 每日 04:00，显式切换至仓库工作目录调用本地 CLI 的常规档模型执行无人值守复盘）：

```cron
0 4 * * * cd /path/to/agent-voice-input && /usr/local/bin/codex exec --full-auto "加载 .agents/skills/manage-hotwords/SKILL.md，按「流程二：凌晨无人值守定时 Dreaming 模式」执行单机增量复盘（prepare -> 常规档读切片 -> verify -> commit-dreaming && 清理仓外临时目录）；严禁修改 personal.txt 或 suppress.txt，stdout 仅输出最终计数摘要。" >/dev/null 2>&1
```

## 高水位沉睡词清理（`dormant-scan`）与冷启动建表

### 1. 高水位沉睡词扫描与三道防误杀护栏

当 Stage 2 占用 `>= 85%`（条目或字符）或主力 Stage 1（`dashscope` / `doubao`）出现新增个人词截断，`verify` / `show-pending` 会标记 `dormant_scan_recommended = true`。此时运行 60–90 天全来源确定性扫描（双端执行 `--days 90` 时，远端须单独导出 `--days 90` 的 `--collect-local` 采集包传入 `--merge-json` 并配齐 `--expected-hosts`，**勿直接复用**增量复盘的 30 天远端包，否则会因 `remote_window_too_short` 触发 `coverage_insufficient` 冻结删除建议）：

```bash
python3 .agents/skills/manage-hotwords/scripts/review_cycle.py dormant-scan \
  --days 90 --min-age-days 60 --host-label mac \
  --merge-json "$MERGE_DIR/avi-remote-wsl2-90d.json" --expected-hosts mac,wsl2
```

两阶段防误杀职责边界（Agent **绝不**为 `protected_*`、`confirm_only_*` 或 `insufficient_coverage_hold` 条目自动生成删除候选）：
1. 新词建档保护期：`dormant-scan` 将 `term_first_known` 建档未满 `60` 天（或缺失记录）的词归入 `protected_new`；`verify` 对携带 `budget_pressure_dormant` 的 `remove_term` / `reposition` 二次硬拦截 `<60d` 新词。
2. `# keep` 行内注释永久豁免：`dormant-scan` 将 `personal.txt` 同行带 `# keep`（大小写不敏感）的词归入 `protected_keep`；`verify` 二次硬拦截针对 `# keep` 词条的 `remove_term` / `reposition`。
3. `!` 置顶与人名/生活词仅确认：`dormant-scan` 将 `!` 置顶词归入 `confirm_only_pinned`（`verify` 亦硬拦截带 `budget_pressure_dormant` 的置顶词 `remove_term`），并将带生活类注释或疑似中文姓氏人名的词条归入 `confirm_only_personal_life`，仅展示供人工复核确认。

### 2. 冷启动全量建表与手工大修路径

首次建表、`personal.txt` 为空或长期切换技术栈需全量重排时，运行 `extract_corpus.py` 抽取近 30–90 天三源统计报告（归档转录 `1.3` > `--include-eval-runs` 回放 `1.2` > 近 30 天主会话 `1.0` > 历史会话 `0.6`，支持 `--archive-project` 与 `--exclude-project`）：

```bash
python3 .agents/skills/manage-hotwords/scripts/extract_corpus.py --days 30 --host-label mac
```

按三层所见即所得结构起草候选文件（`!` 置顶核心层 → 安全 `<-` 别名层 → `# === 分组名 ===` 普通词层；先运行 `agent-voice-input hotwords path --json` 解析实际目录以兼容 `AGENT_VOICE_INPUT_HOME`，核对 `hotwords/` 是否软链至受 Git 管理的 dotfiles 仓库并提醒私密词入库边界），仅当 `personal.txt` / `suppress.txt` 已存在时分别附加 `--baseline` / `--suppress` 在仓外 `0600` 草稿上运行严格校验门禁：

```bash
HW_DIR="$(agent-voice-input hotwords path --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["dir"])')"
VAL_ARGS=()
[ -f "$HW_DIR/personal.txt" ] && VAL_ARGS+=(--baseline "$HW_DIR/personal.txt")
[ -f "$HW_DIR/suppress.txt" ] && VAL_ARGS+=(--suppress "$HW_DIR/suppress.txt")
python3 .agents/skills/manage-hotwords/scripts/validate_hotwords.py \
  ${VAL_ARGS[@]+"${VAL_ARGS[@]}"} "$WORK_DIR/personal_candidate.txt"
```

退出码为 `0` 后向用户呈现 6 渠道双模式投影（含相对既有 `personal.txt` 的 diff）与全部 `<-` 别名实证（提醒补充编码会话未覆盖的人名、部门与新立项代号）；获用户确认后通过仓库 `agent_voice_input.hotwords_edit.replace_hotwords_file_if_unchanged`（目录 fd 锁 + CAS 防并发覆盖 + `0600` `fsync` 原子替换）落盘，复核 `agent-voice-input hotwords list --json` 的 `diagnostics.warnings_count == 0` 并在成功后清理仓外临时目录。

## 误听别名（`<-`）与筛词准则

- 证据闭合：`add_term` 的规范词须逐字出自纯用户文本（拒绝仅由助手提到的溢出词）；`add_alias` 须逐字闭合三条纠错链之一（转录 `draft -> final` 同跨度替换、用户同轮或紧邻轮自纠、或用户误听加助手末条实质回显确认规范形），既有别名触发的改写不算新证据；若全量事件中存在针对该词对的用户粘贴后改回反证（`user_revert`），对应 `add_alias` 会被记入 `revert_refs` 并降回 `watchlist` 不得提议。
- 红线（字面零碰撞与隔离）：绝不用常见中英文词、日常动词/形容词或真实竞品/平行工具名（如 `Timeless`、`户口`、`你的`、`Llama`、`ToDesk`）作别名；常被听成普通词的高频专名改用 `!` 置顶靠声学偏置压制。
- 红线（原语保真与形态限制）：中英文独立称呼各自单列（如 `Qwen` 与 `千问`、`Antigravity` 与 `反重力`），除非用户明确要求否则不互配别名防 Stage 2 强行翻译；单条最多 `5` 个别名、单别名 `3–24` 字符（严禁 `<=2` 字符短别名、自指别名及跨词双向冲突）。
