# v2.15 子代理上下文隔离与外部记忆架构

> 状态：已实现（v2.15.0）
> 代码：`scripts/external_memory.py`、`scripts/context_brief.py`
> 集成：`scripts/claude_code_subagent_adapter.py`、`scripts/engineering/lifecycle.py`、`scripts/autonomous/handlers/dev_handler.py`
> 目标：解决长任务中"单会话背 700 条历史"与"旧 tool_result 全量塞进 messages 再由 proxy 截断"两类失控。

## 1. 问题与设计结论

| 问题 | 根因 | 本方案 |
|---|---|---|
| 大任务让单个 agent 背负全部历史，prompt 越来越长、信息被截断且不可控 | 父会话历史（messages/history/tool_results）原样 `json.dumps` 进入子代理 prompt | 子代理只接收 **任务简报（TaskBrief）**：目标 / 范围 / 验收标准 / 约束 / 工作集指针 |
| 多角色并行或迭代时上下文互相污染 | 各角色共享同一个会话上下文，缺少调用级隔离 | 每次子代理调用生成独立 `brief_id` 与独立目录 `agents/<brief_id>/`，只读取显式传入的简报与共享状态 |
| 已完成事项、文件结论、验证结果被反复粘贴或丢失 | 结果只存在于会话消息里，没有结构化落盘 | **外部记忆**：scratchpad（追加日志）+ artifacts（结构化结论）+ shared state（运行态），按需检索、按需读取 |
| 子代理不知道父代理已经做过什么 | 依赖模型 memory/recall 或全量历史 | 子代理启动时获得 **工作集（working set）**：只包含当前 task 的轻量指针与摘要；需要细节时用 CLI/工具读取 `memory_id` |
| 旧 `tool_result` 全塞 messages 再由 proxy 截断 | 上下文预算不可控、截断点随机 | 单字段超过阈值或命中历史字段名即转存外部记忆，仅在 prompt 中保留 `memory_id` 指针与字符数 |

核心原则：

1. **简报进、工件出（Brief In / Artifact Out）**：输入是窄上下文简报；输出写入外部记忆并返回 `memory_id`，父上下文只保留指针。
2. **当前任务工作集优先**：prompt 内只保留当前 task 的工作集；跨任务信息通过检索按需获取。
3. **共享状态文件是唯一跨代理事实源**：`state.json`、`scratchpad.jsonl`、`artifacts/*.json` 落盘，原子写入 + 文件锁保证并发安全。
4. **有界上下文**：历史字段永不内联；超长字段转存后只留指针；无持久化条件时也截断并显式标注省略字符数。
5. **诚实降级**：外部记忆不可写（无项目根目录/无显式状态目录）时不伪装已持久化，只在 prompt 中截断并标注"未落盘"。

## 2. 共享状态存储布局

默认根目录（优先级从高到低）：

1. `context["state_dir"]` / `context["memory_root"]`（显式指定，必须可写）
2. 环境变量 `MAT_CONTEXT_DIR`
3. `<project_root>/.gnhf/context/<run_id>/`（`run_id` 为空则 `<project_root>/.gnhf/context/`）

生命周期模式使用 `<run_dir>/context/`（位于 `.gnhf/runs/<run_id>/` 下，已被 `.gitignore` 覆盖，且被路径归属检查排除）。

```text
<state_root>/
├── .lock                      # O_CREAT|O_EXCL 短事务锁
├── state.json                 # 共享运行态（revision 单调递增）
├── index.json                 # 记忆索引（轻量指针，供检索/工作集）
├── scratchpad.jsonl           # 追加式事件/笔记日志（seq + fsync）
├── artifacts/
│   └── mem-<ts>-<uuid>.json   # 完整内容与元数据（原子写入）
└── agents/
    └── brief-<ts>-<uuid>/
        ├── brief.json         # 本次调用的独立任务简报
        ├── brief.md           # 可读版简报（与 prompt 中一致）
        └── result.json        # 子代理结果摘要与 memory_id 指针
```

### 2.1 记忆条目（artifact）Schema

```json
{
  "schema_version": 1,
  "memory_id": "mem-20261219120000-a1b2c3d4e5",
  "kind": "completion|file_conclusion|verification|agent_result|decision|fact|note|context_blob|handoff",
  "run_id": "r-xxxx",
  "task_id": "task-1",
  "title": "完成 task-1",
  "summary": "非空摘要（≤ 400 字符）",
  "content": "文本或 JSON 对象（完整内容）",
  "content_type": "text|json",
  "tags": ["completion", "solo-coder"],
  "refs": ["ev-000001", "src/app.py"],
  "chars": 1234,
  "original_chars": 1234,
  "truncated": false,
  "sha256": "...",
  "created_at": "2026-12-19T12:00:00+00:00",
  "metadata": {}
}
```

- `index.json` 只保存轻量指针（不含 `content`），`search` / `working_set` / `list` 不读取全量 artifact。
- `content` 超过存储上限（默认 200,000 字符）时截断并设置 `truncated=true` / `original_chars`，绝不伪装完整。
- 读取 API `get(memory_id, max_chars=...)` 默认按 `max_item_chars`（默认 2,000）截断返回，并附带 `full_chars` 与提示；`max_chars=0` 表示显式读取完整内容。
- 记忆正文/标题/摘要与 scratchpad 文本写入前脱敏（复用 `engineering.evidence.sanitize_text`，导入失败时保持原文本），避免凭据进入共享状态。

### 2.2 共享运行态（state.json）

```json
{
  "schema_version": 1,
  "run_id": "r-xxxx",
  "revision": 12,
  "created_at": "...",
  "updated_at": "...",
  "phase": "development",
  "current_task_id": "task-1",
  "current_agent": "solo-coder",
  "last_memory_id": "mem-...",
  "completed_tasks": ["task-1"],
  "blocked": [],
  "decisions": [],
  "last_agent": {"agent_type": "solo-coder", "success": true, "memory_id": "mem-..."}
}
```

更新采用"读-改-写 + 文件锁 + 临时文件 fsync + `os.replace`"，`revision` 每次写入递增。

### 2.3 并发与安全

- 短事务锁：`os.open(.lock, O_WRONLY|O_CREAT|O_EXCL)`，带超时与退避轮询；超时抛 `MemoryLockError`，不自动删除未知锁文件。
- 路径安全：`memory_id` 必须匹配 `^mem-[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`；`run_id` 禁止 `/`、`\`、`..`、NUL 与空串；所有读取都限制在 `artifacts/` 内。
- 追加 `scratchpad.jsonl` 在锁内完成"读取行数 → 追加一行 → fsync"，避免并发序号冲突。
- 读取损坏的 `index.json` / artifact 时抛出原始异常（`MemoryCorruptionError` / `JSONDecodeError`），不返回假数据。

## 3. 任务简报与独立上下文（context_brief.py）

### 3.1 简报结构（TaskBrief）

- `brief_id`：每次子代理调用唯一（`brief-<ts>-<uuid>`）
- `agent_type` / `task_id` / `run_id` / `stage` / `iteration`
- `objective`：任务目标（有界，默认 ≤ 2,000 字符）
- `scope`：允许/受保护路径、文档输入等
- `success_criteria`：验收标准列表
- `constraints`：禁止 commit/push、instructions 等
- `working_set`：当前任务外部记忆指针（≤ N 条）与共享状态快照
- `context_fields`：精简内联上下文（仅白名单小字段）
- `references` / `omitted_fields`：被转存外部记忆的字段及 `memory_id`

### 3.2 历史字段与超长字段处理

历史字段集合（命中即永不内联）：

```
messages, history, conversation, chat_history, transcript, tool_results,
tool_calls, events, previous_outputs, all_outputs, full_output, raw_context, outputs
```

其他字段序列化后超过 `max_field_chars`（默认 2,000）同样转存。规则：

1. 可持久化：写入 `kind="context_blob"` artifact，prompt 仅保留
   `[已转存外部记忆 mem-xxx，共 N 字符，按需读取]`。
2. 不可持久化（无 `project_root` / `state_dir`）：内联截断到上限并标注
   `[已截断，共 N 字符，未落盘]`，但用户/历史字段依然禁止内联（只标注字段名与字符数）。
3. 内部字段（以 `_` 开头，如 `_ponytail_engine`）不进入上下文；`ponytail_decision_ladder` 已单独注入，不重复序列化。

### 3.3 Prompt 中的呈现

子代理 prompt 保留 `## 上下文` 标题（向后兼容），内容结构：

```markdown
## 上下文

### 任务简报（Task Brief）
- brief_id: ...
- agent_type: ...
- task_id: ...
- run_id: ...
- stage: ...
- objective: ...
- scope: ...
- success_criteria: ...
- constraints: ...

### 共享状态与外部记忆
- state_dir: <共享状态目录>
- 工作集（仅当前任务）:
  - [mem-...] kind=verification title=... summary=...
- 已转存字段:
  - history -> mem-... (123456 字符)
- 按需读取（不要假设父会话历史可见）:
  - python3 scripts/external_memory.py --root "<state_dir>" get <memory_id>
  - python3 scripts/external_memory.py --root "<state_dir>" search "<关键词>"
  - python3 scripts/external_memory.py --root "<state_dir>" working-set --task-id <task_id>
- 写回约定:
  - 完成/结论/验证结果写入共享状态（external_memory.py put / scratchpad），并在最终输出中给出 memory_id 或文件路径

### 精简上下文
```json
{"task_id": "...", "project_root": "...", "acceptance_criteria": ["..."]}
```
```

无可用状态目录时不输出读取命令，改为说明"本次未启用外部记忆落盘"。

### 3.4 结果回写（Brief In / Artifact Out）

适配器调用完成后：

1. `external_memory.put(kind="agent_result", ...)` 保存完整输出、错误、耗时、平台、`brief_id`、`evidence_id` 等；
2. `append_scratchpad` 追加一行事件；
3. `update_state(last_agent=..., last_memory_id=...)`；
4. 在 `agents/<brief_id>/result.json` 写入结果摘要与指针；
5. 返回结果追加 `brief_id` / `memory_id` / `state_dir`（无存储时仅 `brief_id`）。

## 4. 集成点

| 位置 | 行为 |
|---|---|
| `ClaudeCodeSubAgentAdapter._build_agent_prompt` | 统一走 `prepare_agent_context` 生成简报化上下文；不再全量 `json.dumps(context)` |
| `ClaudeCodeSubAgentAdapter.invoke_agent` | 每次调用准备独立简报；调用后 `ingest_agent_result` 回写外部记忆并附加 `memory_id` |
| `host_llm_bridge` 请求 | 上下文使用简报化后的精简 context（不含历史字段），完整提示词仍写入 `.prompt` 文件 |
| `LifecycleStageExecutor` | 在 `<run_dir>/context` 创建共享状态；`_invoke_agent` 传入 `state_dir`、回写 `agent_result`、更新 `phase/current_agent` |
| 生命周期规划阶段 | 产出文档后记录 `file_conclusion`（路径、摘要、sha256、`evidence_id`） |
| 生命周期开发/验证阶段 | 任务完成后记录 `completion` 与文件结论；任务级验证记录 `verification`（状态、命令、`evidence_id`） |
| `DevHandler`（Autonomous） | 上下文携带 `state_dir=<run_dir>/context`，自动获得简报化与结果回写能力 |

## 5. CLI 工具

```bash
# 写入结构化记忆（内容可来自文件）
python3 scripts/external_memory.py --root .gnhf/context put \
  --kind file_conclusion --title "结论: app.py" --task-id task-1 \
  --content "greet 返回 hello 前缀" --tags file,conclusion --refs app.py

# 按需检索（只返回轻量指针）
python3 scripts/external_memory.py --root .gnhf/context search "greet" --limit 5

# 读取完整/截断内容
python3 scripts/external_memory.py --root .gnhf/context get mem-... --max-chars 2000

# 当前任务工作集
python3 scripts/external_memory.py --root .gnhf/context working-set --task-id task-1

# 追加 scratchpad / 读写共享状态
python3 scripts/external_memory.py --root .gnhf/context scratchpad "已定位根因" --task-id task-1
python3 scripts/external_memory.py --root .gnhf/context state --set phase=development --set current_task_id=task-1

# 独立的简报生成工具（宿主 LLM 手动派发子代理时使用）
python3 scripts/context_brief.py --root .gnhf/context --agent solo-coder --task "实现 greet" \
  --context-file context.json
```

所有子命令默认输出 Markdown（LLM 可直接阅读），加 `--json` 输出结构化 JSON；错误写入 stderr，退出码 `0` 成功 / `2` 参数或安全校验失败 / `1` 运行失败。

## 6. 绝对禁止与边界

- ❌ 把 `messages` / `history` / `tool_results` 等历史字段内联进子代理 prompt。
- ❌ 子代理依赖父会话记忆推断已完成事项；必须读取共享状态或工作集。
- ❌ 声称已写入外部记忆但未真正落盘/未返回 `memory_id`。
- ❌ 自动删除锁文件或覆盖损坏的索引/状态文件。
- ❌ 在外部记忆中保存明文凭据（写入前脱敏）。
- ✅ 外部记忆是上下文优化的辅助事实源；**证据链与门禁仍以 `engineering/evidence.py` 的 `EvidenceStore` 为唯一真源**，二者通过 `evidence_id` 关联。
