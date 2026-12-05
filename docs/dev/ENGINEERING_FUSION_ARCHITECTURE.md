# Engineering Fusion 架构设计：任务票据、证据、安全 Git 与双 Agent 复审

> 状态：可直接进入编码的架构设计（本次仅新增本文档，不修改代码）
> 基线：`HEAD=35c2c87`，工作区初始干净
> 适用运行时：Python 3.8+，仅标准库；本地验证环境 Python 3.9
> 核心约束：不更换技术栈、不引入第六套循环、不大规模重写；Goal 继续表达目标 DAG，`TaskItem` 是实现票据唯一真源，`RunState` 只记录运行尝试。
> Git 口径：禁止系统自行决定或隐式开启 `commit`；仅在用户显式 `auto_commit=true`/`--auto-commit` 且通过所有权、索引和审计门禁后，允许本地明确路径提交。任何情况下禁止自动 `push`、创建 PR；禁止自动 `stash`、全仓 `checkout -- .`、`git clean -fdx`；禁止删除 untracked 文件；禁止把 skipped/error/unverifiable 写成 passed。
> 对齐文档：`docs/dev/ENGINEERING_FUSION_PRD.md`（REQ-FUSION-001~019）与 `docs/dev/ENGINEERING_FUSION_TEST_PLAN.md`。若本文与旧代码测试预期冲突，以安全需求和新冻结码表为准，并按 §9.2 更新测试。

---

## 0. 架构结论（先给主代理的决策摘要）

1. **不新建循环框架**。普通 `--autonomous` 继续复用 `RalphLoopController`；`--project-full-lifecycle` 复用八阶段 `WorkflowLoopController`。两者是互斥入口，共享 Handler、任务票据、证据、Git 安全和 Review 服务，不互相嵌套。
2. **只新增一个高内聚工程包 `scripts/engineering/`**，初步仅四个实现模块：
   - `contracts.py`：`RunContext`、`EvidenceRecord`、`ReviewBundle`、`ReviewFinding`、`ReviewVerdict`、`AgentCallResult` 等纯数据契约；
   - `evidence.py`：原子 JSON、追加 JSONL、证据文件与运行目录管理；
   - `review.py`：review bundle 构建、Spec/Standards 两次独立 Agent 调用、结果校验与聚合；
   - `lifecycle.py`：八阶段真实 Agent stage executor、结构化 `needs_info` 解析。

   任务 DAG、claim/lease 和状态迁移直接扩展现有 `TaskListManager`；Git 安全直接扩展 `GitDriver`；命令 fail-closed 直接扩展 `SmartConfirmation`，不再增加平行“安全管理器”。
3. **`TaskItem` 增加实现范围、依赖、租约、尝试、证据和复审字段**；`TaskList` 增加 `schema_version=2`、`revision`、`goal_id`、`base_sha`。旧 v1 JSON 缺省字段可迁移；未知高版本拒绝加载，绝不静默覆盖。
4. **跨进程正确性由“O_CREAT|O_EXCL 锁文件 + revision CAS + lease fencing token”共同保证**。锁只串行化短事务；每次写任务前重读并比较 `revision`，每次完成/证据写入校验 `lease_token` 与有效期。陈旧锁默认阻止写入并报告锁路径，不做危险的自动删除。
5. **verify 失败后的同轮 fix 放在 `RalphLoopController` 的阶段执行策略中**：`verify → fix → reverify` 是一次外层迭代内的有界子流程，不新增循环，不增加 `iter_index`。以 `(task_id, attempt_id, failure_fingerprint)` 和 fix 次数限流；无 diff 变化或达到上限即停止，防止重复验证和无限递归。
6. **Git 最小安全策略选择“脏工作区默认停止 + 显式授权后路径归属”，不选择自动隔离提交**。新 run 启动时存在未授权变更即按预检错误退出 2（原因码 `dirty_worktree`）；用户显式 `--allow-dirty`/配置授权后，保存 HEAD、index、status 基线并登记自有路径，重叠或无法归因时进入 `waiting_for_user`。默认 `auto_commit=false`；只有显式 `--auto-commit` 或 `auto_commit=true` 才允许明确路径本地提交。快照不完整禁止 checkout；rollback 只处理已快照的明确 tracked 路径，永不删除 untracked。
7. **所有 Python 主动发起的测试、lint、安全扫描和文档检查，在 subprocess 之前执行命令授权**。明确安全白名单内的命令可直接执行；`ASK`、解析失败、含未授权 shell 串联/替换、黑名单一律进入等待或拒绝，不得在非交互环境自动放行。该保证只覆盖 Python 启动的命令；外部 gateway 若不能禁用危险工具或提供等价审批/隔离，“危险命令完整闭环”必须标记 BLOCKED，不得宣称已覆盖。
8. **run_id 必须由插件创建一次并显式下传**：进入 `IterationContext`、证据、Git、`LoopKernel`、`HandoffItem.metadata` 和 Agent bridge context。修复当前 Ralph 与 Loop Engineering 各自生成 run_id、以及 DevHandler 把 run_id 当 task_id 的混用。
9. **Review 分两层**：保留并逐项强化确定性 D1–D6，输出 `pass/fail/unverifiable`；新增一次 Spec Agent、一次 Standards Agent，两次调用使用独立上下文和同一 review bundle。正式 PRD 要求双轴均执行并通过，因此缺失 Spec/Standards 默认进入 `needs_info/waiting_for_user`（退出 4）或显式 `N/A` 批准，不能静默 skipped 后 overall 成功。Agent 输出无法校验、D1–D6 关键项不可验证时为 `unverifiable/error`，同样不得当作通过。
10. **CLI 采用 PRD 冻结的新码表**：`0=成功`、`1=执行/测试/评审/达到上限失败`、`2=参数/路径/配置/预检错误`、`4=waiting_for_user`、`130=中断`。Ralph 旧 `3=stop_when` 仅在 `--autonomous` 兼容模式保留；fatal 不再占用 2，统一为 1 并在 `error_code` 中区分。插件仍实现 `execute() -> bool`，通过 `PluginContext.extra["exit_code"]` 把精确退出码交给 facade，避免修改所有插件接口。

---

## 1. 现状事实与必须修复的断点

下表是本设计的直接依据；行号均基于基线 `35c2c87`。

| 主题 | 已核实事实 | 位置 |
|---|---|---|
| TaskItem | 已有状态、依赖、验收标准、输出等字段，但无 lease、attempt、证据、范围、fencing token | `scripts/task_list_manager.py:38-122` |
| 就绪判断 | 仅 `PENDING` 且 `depends_on` 全部 `COMPLETED`；缺失依赖被视为未就绪，没有环检测 | `scripts/task_list_manager.py:124-142` |
| 任务保存 | 直接 `open(path, "w")` 后 `json.dump`，非原子；异常只打印并返回 `False` | `scripts/task_list_manager.py:282-303` |
| 状态更新 | 任意状态可直接覆盖，无合法迁移、无 CAS、无租约校验；completed 工时可能重复累加 | `scripts/task_list_manager.py:402-440` |
| 任务领取 | `get_next_task()` 只读排序，不占位；两个进程会领到同一任务 | `scripts/task_list_manager.py:442-487` |
| RunState | 已有原子 temp + fsync + replace 和 backup；但 schema 固定为 1，加载要求精确版本，未知字段会使构造失败 | `scripts/autonomous/run_state.py:82-84`、`:125-155`、`:293-303` |
| run_id 来源 | Ralph 插件新建 `r-...` 并传给 RunState/GitDriver | `scripts/plugins/autonomous.py:236-283`、`:334-343` |
| 迭代上下文 | 已有 `run_id`，但没有 `task_id/attempt_id/lease_token/evidence_store` | `scripts/autonomous/loop_controller.py:73-103` |
| Ralph 主循环 | 成功后无条件 `git_driver.commit(...)`；失败后立即 `rollback()`，与“不自动 commit”和脏工作区安全冲突 | `scripts/autonomous/loop_controller.py:231-258` |
| verify/fix 断点 | 非 fatal 阶段失败会立即 return；默认顺序虽是 `plan,dev,verify,fix`，verify 失败后根本到不了 fix | `scripts/autonomous/loop_controller.py:346-385`、`scripts/plugins/autonomous.py:177-190` |
| Fix 次数 | 次数保存在 handler 实例字典且只按 `iter_index` 计数；进程重启丢失，也不区分 task/attempt | `scripts/autonomous/handlers/fix_handler.py:78-82`、`:131-138`、`:202` |
| verify 命令 | 直接 `subprocess.run(..., shell=True)`，调用前未经过 SmartConfirmation | `scripts/autonomous/handlers/verify_handler.py:91-104` |
| verify 判定 | 以 stdout 关键词统计 failed；测试进程非零但未识别出 `FAIL/ERROR` 时可能误判 | `scripts/autonomous/handlers/verify_handler.py:104-109`、`:184-220` |
| Dev run_id 混用 | Agent context 的 `task_id` 直接使用 `iter_ctx.run_id`，没有实现票据 ID；外部 context 也没有并入实际 bridge context | `scripts/autonomous/handlers/dev_handler.py:112-137`、`scripts/dispatch/legacy.py:155-174` |
| Git 提交 | `commit()` 先 `git add -A`，会包含用户和无关文件 | `scripts/autonomous/git_driver.py:161-163`、`:186-206` |
| Git 回滚 | 快照读取/复制失败只记录到 manifest 并 `continue`，随后仍执行 `git checkout -- .`；可能快照不完整仍覆盖工作区 | `scripts/autonomous/git_driver.py:259-306`、`:307-319` |
| untracked | 当前 rollback 不执行 clean，因而未主动删除 untracked，但恢复函数末尾又 `git add -A` | `scripts/autonomous/git_driver.py:317-319`、`:375-376` |
| SmartConfirmation | 默认 `auto_threshold=0`，风险分为 0 的非白名单命令也会 AUTO；白名单使用 `search` 且未限制 shell 串联 | `scripts/autonomous/smart_confirmation.py:226-242`、`:286-304` |
| Review 现状 | 无任何文档时返回 retriable；有文档时运行确定性 `DocCodeConsistencyChecker`，不是 Spec/Standards 两次独立 Agent 审查 | `scripts/autonomous/handlers/review_handler.py:64-85`、`:122-139` |
| 八阶段枚举 | 需求、架构、UI、测试设计、任务分解、开发、测试验证、文档代码审查 | `scripts/workflow_loop_controller.py:53-66` |
| 八阶段失败 | 非 Review 阶段失败即终止本轮；Review 通过与否从 `artifacts["overall_passed"]` 提取并决定回退 | `scripts/workflow_loop_controller.py:410-432`、`:474-518` |
| 八阶段假实现 | 默认执行器只检查文档是否存在；开发阶段直接返回“代码已就绪”成功 | `scripts/run_workflow_loop.py:125-184` |
| 生命周期 CLI | `--project-full-lifecycle` 仅在 parser 声明；没有对应插件匹配或执行分支 | `scripts/cli/parser.py:143-147`、`scripts/plugins/__init__.py:34-42` |
| facade 任务校验 | 豁免列表没有 `project_full_lifecycle`；即使插件存在，无 `--task` 时仍可能被通用校验拦截 | `scripts/facade.py:175-193` |
| 退出码损失 | 插件接口只返回 bool；facade 最终统一映射为 0/1，Ralph 的 2/3 无法精确到达进程 | `scripts/plugins/base.py:76-86`、`scripts/facade.py:202-223`、`scripts/dispatcher/goal_dispatcher.py:433-440` |
| Loop Engineering run_id | 插件生成 `le-...`，但 `LoopKernel` 构造时又生成自己的 12 位 ID，二者不一致 | `scripts/plugins/loop_engineering.py:105-121`、`:154-166`；`scripts/loop_engineering/kernel.py:47-56`、`:76` |
| Handoff 执行 | 自定义 executor 或 DispatcherAdapter 执行 item；item 元数据可携带 task/run，但当前未注入 | `scripts/loop_engineering/handoff_adapter.py:152-172`、`:200-246` |
| Handoff 测试 | 同样直接 `shell=True` 执行测试，未经过统一授权；`auto_commit` 只影响报告计数，并未真正提交 | `scripts/loop_engineering/handoff_adapter.py:248-294`、`:188-198` |
| Agent bridge | context 会写入请求 JSON，但当前 Ralph/Lifecycle 的 run_id、task_id 尚未完整传入；响应主要是 `success/output/error` | `scripts/claude_code_subagent_adapter.py:163-188`、`scripts/host_llm_bridge.py:123-155`、`:240-285` |
| Goal DAG | Goal 已有独立的 DAG 完整性、环检测、Kahn 拓扑与调度，不应被 TaskItem 替代 | `scripts/goal_orchestrator.py:330-342`、`:415-426`、`:442-520` |
| Worktree 风险 | 现有 WorktreeManager 的 remove/cleanup 会 `rmtree(..., ignore_errors=True)`，启动残留扫描也会强制删除目录，不能直接用于本任务的失败回滚 | `scripts/dynamic_workflow/worktree_manager.py:590-631`、`:685-712` |
| 运行目录忽略 | `.gnhf/` 与 `scripts/.gnhf/` 已在 `.gitignore`，适合存放 run 级任务、证据和锁 | `.gitignore:30-31` |

---

## 2. 模块边界与调用关系

### 2.1 依赖方向

依赖必须单向、轻量，避免把所有契约塞进 `IterationContext` 后形成循环：

```text
cli/parser.py
    │
    ▼
facade.py ──► plugins/__init__.py
                  ├─ plugins/autonomous.py ──► RalphLoopController
                  │                              ├─ Plan/Dev/Verify/Fix/ReviewHandler
                  │                              ├─ TaskListManager（票据/租约/DAG）
                  │                              ├─ RunState（尝试/run 游标）
                  │                              ├─ GitDriver
                  │                              └─ engineering/evidence.py
                  │
                  └─ plugins/project_lifecycle.py ──► WorkflowLoopController
                                                     ├─ engineering/lifecycle.py
                                                     ├─ 同一批 Handler / TaskListManager
                                                     ├─ ReviewHandler
                                                     └─ engineering/review.py

engineering/contracts.py  ← 被 evidence/review/lifecycle 和少量现有模块引用
engineering/evidence.py   → 仅依赖 contracts + 标准库
engineering/review.py     → contracts/evidence + Git 只读命令 + Agent gateway 协议
engineering/lifecycle.py  → contracts + Handler 协议；不得顶层 import workflow_loop_controller

loop_engineering/kernel.py、handoff_adapter.py
    → 只接收显式 run_id / metadata，不 import RalphLoopController，不创建第二套任务真相
```

关键边界规则：

- `engineering/contracts.py` **不得** import `autonomous.loop_controller`、`workflow_loop_controller`、`task_list_manager` 或任何插件，只使用字符串、数值、字典和标准库类型。
- `task_list_manager.py` 不 import `engineering.review/lifecycle`；它只负责任务 JSON、DAG、状态、锁和租约。
- `engineering/review.py` 不 import `ReviewHandler`；由 `ReviewHandler` 调用它，避免循环。
- `engineering/lifecycle.py` 不顶层 import `WorkflowStage`；需要阶段值时由调用方传入字符串，或在函数内部延迟 import。这样 `WorkflowLoopController` 可以只依赖通用结果字段。
- `plugins/project_lifecycle.py` 的重依赖全部放在 `execute()` 内延迟导入；`plugins/__init__.py` 只 import 轻量插件类，防止 facade 启动时被文档检查器、Git 或 Agent 模块拖慢及循环。
- `loop_engineering` 不依赖 `engineering.lifecycle`；只允许通过 `HandoffItem.metadata` 和 `config.extra` 接收 `run_id/task_id/evidence_dir`。

### 2.2 建议新增文件（实现阶段）

| 文件 | 职责 | 不允许做的事 |
|---|---|---|
| `scripts/engineering/__init__.py` | 导出少量公共类型 | 不放业务逻辑 |
| `scripts/engineering/contracts.py` | `RunContext`、`EvidenceRecord`、`ReviewBundle`、`ReviewFinding`、`ReviewVerdict`、`AgentCallResult`、错误码 | 不读写文件、不调用 Git/Agent |
| `scripts/engineering/evidence.py` | `EvidenceStore`、原子 JSON、JSONL 追加、输出文件 sha256、run 目录路径校验 | 不修改 TaskItem/RunState，不执行测试 |
| `scripts/engineering/review.py` | `ReviewBundleBuilder`、`ReviewService`、结果 schema 校验、finding 指纹与复审聚合 | 不提交、不 checkout、不调度新循环 |
| `scripts/engineering/lifecycle.py` | `AgentGateway` 协议、`ClaudeCodeGateway`、`LifecycleStageExecutor`、needs_info 解析 | 不创建 Ralph 循环，不直接改 Goal 状态 |

不新增 `engineering/loop.py`、`engineering/scheduler.py`、`engineering/git.py`、`engineering/task.py`，避免第六套循环和重复 Git/任务抽象。

### 2.3 运行对象组合

在插件入口只构造一次运行上下文：

```python
# engineering/contracts.py 中的建议形态（Python 3.8 兼容）
@dataclass
class RunContext:
    run_id: str
    run_dir: Path
    project_root: Path
    tasklist_id: str = ""
    base_sha: str = ""
    mode: str = "autonomous"       # autonomous / project-full-lifecycle / loop-engineering
    evidence_dir: Path = None      # __post_init__ 中补默认值

    def for_attempt(self, task_id: str, attempt_id: str, lease_token: str):
        return AttemptContext(
            run_id=self.run_id,
            run_dir=self.run_dir,
            project_root=self.project_root,
            tasklist_id=self.tasklist_id,
            base_sha=self.base_sha,
            task_id=task_id,
            attempt_id=attempt_id,
            lease_token=lease_token,
        )
```

`IterationContext` 末尾增加可选字段，全部有默认值，现有测试的位置参数和关键字构造不受影响：

```python
task_id: str = ""
attempt_id: str = ""
lease_token: str = ""
evidence_store: object = None
tasklist_manager: object = None
run_context: object = None
fix_attempts: Dict[str, int] = field(default_factory=dict)
verify_cache: Dict[str, dict] = field(default_factory=dict)
```

不要把 `TaskItem` 整个长期可变副本放进 `RunState`；只放 `current_task_id`、`attempt_id`、阶段游标和计数。

---

## 3. TaskItem / TaskList 数据契约、迁移、状态机、DAG 与 lease

### 3.1 字段设计

保留现有字段及含义，新增字段全部有默认值，避免破坏 `TaskItem(**data)` 的旧调用。

```python
class TaskStatus(Enum):
    PENDING = "pending"             # 尚未完成准入；依赖满足后的“ready”是 frontier 的派生结果
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    BLOCKED = "blocked"             # 依赖/外部阻塞，不是“依赖尚未完成”的常规等待
    CANCELLED = "cancelled"
    FAILED = "failed"               # 本次执行失败且未自动重排队；可显式 retry
    NEEDS_INFO = "needs_info"       # 缺少必要信息/规格冲突，等待回答
    WAITING_FOR_USER = "waiting_for_user"  # 等待风险批准或 HITL，区别于缺信息
```

“ready”不另存为第六种持久状态：`pending` 且满足依赖、需求信息齐全、attempts 未超限，即为 ready。这样不会出现 `ready` 与 `pending` 两套 frontier 真相；审计中可记录 `ready_at`。

`TaskItem` 建议新增：

| 字段 | 类型/默认 | 含义 |
|---|---|---|
| `schema_version` | `int=2`；旧 item 缺省为 1，加载时继承 list 版本 | 满足逐条迁移审计；item 显式版本若与 list 不一致则 fail closed |
| `run_id` | `str=""` | 创建/最近执行该票据的 run；每次派发同时写入 attempt evidence |
| `goal_id` | `str=""` | 可选关联 Goal；不表示 Goal 已完成 |
| `goal_iteration_no` | `Optional[int]=None` | 只用于追溯 Goal 的哪次迭代 |
| `requirement_ids` | `List[str]=[]` | 关联 PRD/AC/需求 ID；无法映射时不得自动宣称“需求完成” |
| `spec_refs` | `List[str]=[]` | 需求/SPEC 文档及版本/hash 引用 |
| `sequence` | `int=0` | 同优先级下保持任务分解顺序 |
| `allowed_paths` | `List[str]=[]` | 允许修改的仓库相对文件或目录前缀；空列表的兼容语义见 §6.2 |
| `changed_paths` | `List[str]=[]` | 本任务已登记的实际变更，用于 review 和 resume |
| `base_sha` | `str=""` | 领取任务时的 HEAD/基线；不替代整个 run 的 base |
| `head_sha` | `str=""` | 最近一次证据采集时的 HEAD |
| `revision` | `int=0` | 单任务修订号，每次任务事务 +1 |
| `claim_owner` | `str=""` | 当前/最后持有者，规范格式 `<run_id>:<worker_id>` |
| `claim_token` | `str=""` | 随机 fencing token（内部局部变量可称 `lease_token`）；完成/写证据时校验 |
| `leased_until` | `Optional[str]=None` | UTC ISO8601（内部可称 `lease_expires_at`）；过期只允许安全回收 |
| `owner_agent` | `str=""` | 执行角色 |
| `attempt_id` | `str=""` | 当前或最后一次尝试 ID |
| `attempts` | `int=0` | 已领取次数 |
| `max_attempts` | `int=3` | 票据级执行上限 |
| `fix_attempts` | `Dict[str,int]` | 按 `failure_fingerprint` 记录同轮/最近 fix 次数；键必须截断并 hash |
| `review_round` | `int=0` | 已执行的复审轮数 |
| `evidence_refs` | `List[str]=[]` | 只存证据 ID/相对路径，不把大输出塞回任务 JSON |
| `requirement_evidence` | `Dict[str,List[str]]` | `requirement_id/AC → evidence_refs`；N/A 必须附用户批准记录 |
| `last_failure_kind` | `str=""` | `test/security/review/agent/git/schema/...` |
| `last_error` | `str=""` | 截断到 1000 字以内，不保存密钥/完整环境 |
| `needs_info` | `List[Dict[str,Any]]` | 结构化问题：`question_id/question/context/blocking` |
| `completion_reason` | `str=""` | 完成依据；跳过/N-A 项必须明确列出 |
| `extra` | `Dict[str,Any]` | 保存旧数据或扩展的未知字段；见迁移规则 |
| `created_by_run_id` | `str=""` | 生命周期 stage 5 自动生成时追溯来源 |

`TaskList` 建议新增：

| 字段 | 默认 | 含义 |
|---|---|---|
| `schema_version` | `2` | v1 → v2 迁移；当前写 2 |
| `revision` | `0` | 整个清单的 CAS 版本；每次成功事务 +1 |
| `goal_id` | `""` | 可选，仅关联，不驱动 Goal DAG |
| `base_sha` | `""` | run/清单初始基线 |
| `run_id` | `""` | 创建它的 run；共享清单可为空 |
| `metadata` | `Dict[str,Any]` | 保存 `source_tasklist_file`、导入时间等少量扩展；未知字段迁移策略见下 |

依赖口径裁决：**`depends_on` 是规范 DAG 字段，`blocked_by` 是必须同步的兼容镜像/额外拒绝边**。读取时对二者取并集、去重，因此只写旧 `blocked_by` 的调用方不会被忽略；v2 首次写回时把两者规范化为同一有序列表，并记录 `dependency_fields_normalized`。若实现中发现两个列表不一致，不得任选其一静默丢弃；按并集处理并留下迁移证据。`blocked_by` 不另建第二套状态机。

### 3.2 schema 兼容与迁移

在 `task_list_manager.py` 增加：

```python
TASKLIST_SCHEMA_VERSION = 2

class TaskListSchemaError(Exception): ...
class TaskListConflictError(Exception): ...
class TaskListDependencyError(Exception): ...
class TaskLeaseError(Exception): ...
class TaskLeaseLostError(TaskLeaseError): ...
```

迁移规则：

1. 读取 JSON 时 list 与 item 的 `schema_version` 缺省均视为 1；只接受 `1`、`2`。v2 item 必须与 list 版本一致，混版需逐项可解释，否则报错。
2. v1 → v2 只做默认值补齐和规范化：
   - 新字段由 dataclass 默认值填充；
   - `depends_on/blocked_by/tags/outputs/...` 为 `None` 时转为 `[]`；
   - `status` 继续接受旧的五个值；新 `failed/needs_info/waiting_for_user` 仅出现在 v2；
   - `sequence` 按旧 `tasks` 数组下标填充，保证稳定顺序；
   - `revision=0`，不伪造历史租约；
   - 旧 `run_id/evidence_refs` 等缺失时保持空，绝不追认历史任务已具备本期证据。
3. `schema_version > 2`、非法状态/类型、重复 task_id、item/list 版本冲突时抛出 `TaskListSchemaError`，**不得**返回空清单并覆盖原文件；重复 ID 不得通过丢弃任务“修复”。
4. 未知字段不得删除：先放入对应 item 的 `extra["unknown_fields"]`（list 级未知字段放 `metadata["unknown_fields"]`），并在首次保存时原样写回；已知 `extra` 内的扩展保持不变。无法 JSON 序列化的值直接报 schema 错误。
5. 迁移后首次写入使用唯一临时文件 + `os.replace` 原子替换，并保留 `.v1.bak`；不要在 `from_dict()` 内隐式写盘。
6. `load_tasklist()` 旧接口仍返回 `Optional[TaskList]`，但必须记录/暴露具体错误；engineering 入口必须调用新的 `load_tasklist_checked()` 或捕获详细异常，不能把加载失败当成“没有任务”。
7. 写盘格式：`json.dump(..., ensure_ascii=False, indent=2, sort_keys=False)`，先写同目录唯一临时文件 `.<id>.<pid>.<uuid>.tmp`，`flush + fsync`，再 `os.replace`，最后 fsync 目录（若平台支持）。备份失败不应阻塞主写入，但要记录 warning；主写入失败必须让事务失败。

### 3.3 合法状态迁移

新严格 API 为 `transition_task(..., expected_revision=None, lease_token=None)`；旧 `update_task_status()` 保留给 `workflow_engine_v2.py:754-762` 等旧调用方，默认沿用“直接设置状态”的兼容行为，避免破坏 `test_task_list_manager.py` 中 pending 直接 completed 的旧测试。**所有 autonomous/lifecycle 新路径必须使用严格 API。**

```text
PENDING ──claim──► IN_PROGRESS
PENDING ──dependency failed/cancelled/missing──► BLOCKED
PENDING ──cancel──► CANCELLED

IN_PROGRESS ──all gates passed + valid evidence──► COMPLETED
IN_PROGRESS ──retryable failure / lease release──► PENDING
IN_PROGRESS ──execution failure──► FAILED
IN_PROGRESS ──attempt exhausted / review blocked / external blocker──► BLOCKED
IN_PROGRESS ──agent asks question / spec conflict──► NEEDS_INFO
IN_PROGRESS ──ASK/HITL approval required──► WAITING_FOR_USER
IN_PROGRESS ──cancel──► CANCELLED

FAILED ──explicit retry / lease reclaim──► PENDING
NEEDS_INFO ──answer supplied──► PENDING
WAITING_FOR_USER ──approved──► PENDING 或 IN_PROGRESS（保留原 attempt 时）
NEEDS_INFO / WAITING_FOR_USER ──cancel──► CANCELLED

BLOCKED ──explicit retry / dependency resolved / replan──► PENDING
BLOCKED ──cancel──► CANCELLED

COMPLETED / CANCELLED：终态。
```

补充规则：

- `NEEDS_INFO` 必须有至少一个非空问题；回答写入 `needs_info` 的 `answer` 字段和 `notes`，然后才允许回到 `PENDING`。
- `BLOCKED` 必须写 `last_failure_kind/last_error`；仅“依赖尚未完成”的常规等待仍保持 `PENDING`，但 `depends_on/blocked_by` 任一未完成都不能领取。
- `WAITING_FOR_USER` 必须保存待批准命令/风险或 HITL 问题；`NEEDS_INFO` 保存缺失信息或规格冲突。二者均不是失败，也不能被 frontier 领取。
- 依赖 `failed/cancelled` 时，相关任务转为 `BLOCKED`，原因分别为 `dependency_failed` / `dependency_cancelled`；缺失依赖在 DAG 导入阶段直接报 `TaskListDependencyError`，不要把“未知 ID”静默当成未完成。
- `COMPLETED` 的工程条件：required evidence 完整、测试命令真实启动且结果可证明通过（或已批准的 N/A）、无未处置 P0/P1 review finding、允许路径内的变更已登记、每个 `requirement_ids` 均有验证证据或用户批准的 N/A。文档阶段还必须有 gateway 校验和真实产物；开发任务可以没有代码 diff，但必须有“无需代码变更”的审查证据。不得仅因 Agent 返回 `success=True` 就完成。
- 只有前置任务 `COMPLETED` 且具备有效完成证据才能解锁后继；旧 v1 任务没有证据时标记 `evidence_unverified`，不得直接解锁本期下游，除非用户显式提供追认/批准记录。
- 不新增 `verifying/fixing/reviewing/ready` 状态。这些是 frontier 派生结果、`RunState.history` 和 Evidence 的 stage/attempt，不是票据真源状态，避免状态爆炸。
- 重复完成同一任务若 `revision/lease` 仍有效，应幂等返回当前任务；过期 token 或旧 revision 一律拒绝。

### 3.4 原子事务与 claim/lease

每个 tasklist 对应：

```text
<tasklists_dir>/<tasklist_id>.json
<tasklists_dir>/<tasklist_id>.lock
```

推荐事务流程：

```python
def transact(tasklist_id, mutator, expected_revision=None, timeout_sec=10.0):
    lock = acquire_lock(tasklist_id, timeout_sec)   # O_CREAT | O_EXCL
    try:
        current = load_tasklist_checked(tasklist_id)
        if expected_revision is not None and current.revision != expected_revision:
            raise TaskListConflictError(...)
        result = mutator(current)                  # 修改 current，不触碰其他进程对象
        current.revision += 1
        atomic_write(current)
        return result
    finally:
        release_lock_with_token(lock)
```

锁文件内容至少包含 `token/pid/run_id/created_at/hostname`。获取锁使用：

```python
fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
```

释放时必须读取锁文件并比较 token，禁止直接 `unlink()` 一个可能已被他人重建的锁。等待超时抛出 `TaskListConflictError`，由插件映射为进程码 1、`error_code=lock_timeout`；若属于运行前参数/存储不可用预检，则为码 2。陈旧锁处理采用保守策略：

- 锁中 PID 仍存在：不接管，持续等待或返回 `lock_held`（码 1/2 取决于是否已进入执行期）；
- PID 不存在且锁年龄超过 `lease + 60s`：可在日志和证据记录后，以“读取 token → rename 到唯一 quarantine 路径 → 再次确认”的方式回收；
- 无法判断 PID、JSON 损坏或跨主机：**不自动删除**，输出锁路径，要求人工确认。

`claim_next(tasklist_id, run_id, agent, lease_seconds)` 在一个事务内：

1. 重新加载任务并校验 DAG；
2. 找出 frontier：`status=PENDING`、`depends_on ∪ blocked_by` 中每个前置均为 `COMPLETED` 且有有效完成证据、需求信息齐全；任一前置 failed/cancelled 时按 §3.3 传播 BLOCKED；
3. 排除 `attempts >= max_attempts` 的任务，若有剩余可领取任务但都超限，转 `FAILED` 或 `BLOCKED`（有人工复核/外部阻塞时用 BLOCKED）；
4. 按 `(priority.value, sequence, created_at, task_id)` 排序；
5. 对选中任务生成 `attempt_id/lease_token`，设置 `IN_PROGRESS`、`owner_*`、`attempts += 1`、`lease_expires_at=now+lease_seconds`、`base_sha`；
6. 保存成功后返回 `(TaskItem 快照, attempt_id, lease_token, revision)`。

lease 心跳：

- `LeaseHeartbeat` 是进程内 daemon thread，间隔取 `max(5, min(60, lease_seconds / 3))`；
- 每次续约走独立 `transact`，校验 `task_id + attempt_id + lease_token + status=IN_PROGRESS`；
- 续约失败设置 `lease_lost=True`，Handler 在测试后、证据写入、任务完成前检查该标志；
- 心跳线程不能在解释器退出后残留，`finally` 必须 `stop()`；
- 旧 worker 的完成请求因 token 不匹配被拒绝，即使它仍在运行也不能覆盖新 holder。

过期 lease 的回收：只能由新的 `claim_next`/显式 `recover_expired_leases` 在事务中把 `IN_PROGRESS` 且 `lease_expires_at < now` 的任务改为 `PENDING`，并记录 `lease_expired` evidence；`attempt_id/token` 全部更换。旧 attempt 的证据文件仍保留，不能删除。

### 3.5 依赖环与 frontier

在三个时点校验：导入/新建依赖时、`claim_next` 前、生命周期 stage 6 结束时。

- 自依赖、重复 ID、缺失依赖：`TaskListDependencyError`；
- DFS 三色标记或 Kahn 算法输出明确环路径，例如 `A -> B -> C -> A`；
- Kahn 后处理节点数不等于总节点数即可判定有环；可参考 GoalGraph 的成熟思路 `scripts/goal_orchestrator.py:442-520`，但**不要调用 GoalRegistry/GoalGraph**，因为这里的节点是 TaskItem，不是 Goal；
- frontier 只返回待领取任务，不直接执行；
- 当 frontier 为空但仍有 `PENDING/IN_PROGRESS/NEEDS_INFO/BLOCKED` 时：
  - 有 `NEEDS_INFO/WAITING_FOR_USER`：持久化问题并退出 4；
  - 有 `IN_PROGRESS`：说明其他 worker 持有或本进程 lease 已丢失，当前进程等待或以 `lease_held/lease_lost` 返回 1，不能宣布完成；
  - 只有 `BLOCKED/FAILED` 或 attempts 耗尽：退出 1，附任务清单和原因；
  - 因依赖未完成而 pending 但无环：通常意味着上游 blocked/cancelled，传播 blocked 后按上述处理。

---

## 4. Evidence 数据模型、原子落盘与 run_id 全链路

### 4.1 数据模型

```json
{
  "schema_version": 1,
  "evidence_id": "ev-000001",
  "run_id": "r-abc123",
  "tasklist_id": "tl_...",
  "task_id": "task_...",
  "attempt_id": "att-...",
  "lease_token": "非敏感随机串",
  "iter_index": 1,
  "stage": "verify",
  "kind": "test",
  "status": "failed",
  "summary": "returncode=1, failed=2",
  "command": "python3 -m unittest discover -s tests",
  "returncode": 1,
  "started_at": "2026-12-04T10:00:00+00:00",
  "ended_at": "2026-12-04T10:00:03+00:00",
  "duration_sec": 3.2,
  "output_path": "evidence/task.../att.../000001-test.output.txt",
  "output_sha256": "...",
  "findings": [],
  "metadata": {"test_results": [10, 2, 1], "diff_hash": "..."}
}
```

约束：

- `status` 仅允许 `passed/failed/skipped/error/needs_info`。
- `skipped` 必须有 `skip_reason`；`error` 必须有 `error_type`；二者均不能计入 passed。
- `command` 不记录环境变量、token、密码；输出先脱敏，再限制单文件大小（建议 2 MiB），完整输出必要时截断并标记 `truncated=true`。
- `findings` 中的路径必须是仓库相对路径，禁止绝对路径和 `..`；行号必须为正整数或 `None`。
- `lease_token` 用于并发校验，不作为对外展示密钥；日志只显示前 8 位。

`EvidenceBundle` 是某任务/attempt 的证据索引：

```text
run_id/task_id/attempt_id/base_sha/head_sha/merge_base/diff_hash
records: [EvidenceRecord...]
changed_paths: [...]
review_bundle_ids: [...]
```

它是读模型，不替代逐条证据文件，也不复制到 RunState。

### 4.2 存储布局与原子写入

```text
<run_dir>/
  state.json                         # RunState，attempt/run 级游标
  evidence/
    events.jsonl                     # 只追加的轻量索引
    task_<id>/
      att_<id>/
        000001-test.json
        000001-test.output.txt
        000002-git-diff.json
        review-r1-spec.json
        review-r1-standards.json
        review-r1-verdict.json
    review/
      rv_<id>/
        bundle.json
        tracked.patch
        untracked/...
  tasklists/lists/<id>.json          # 若选择 run 内清单；共享清单可在 .gnhf/tasklists
```

实现要点：

- 单条证据 JSON：唯一临时文件 + `fsync` + `os.replace`，复用 RunState 的原子写思路 `scripts/autonomous/run_state.py:125-155`，但不要直接调用其私有方法。
- `events.jsonl`：每次写入一行紧凑 JSON；在 `<run_dir>/evidence/.lock` 的 O_EXCL 锁内完成 append、flush、fsync。读取时忽略最后一条不完整 JSON 并报告 corruption，不重写历史。
- 证据序号由锁内扫描 `events.jsonl` 或 `sequence` 文件得到；不能用进程内计数，否则多进程冲突。
- 输出文件先写临时文件并 rename，再计算 sha256，最后写 EvidenceRecord；顺序保证“记录存在时输出通常已完整”。若记录写失败，孤儿输出可保留供排查。
- 路径校验：`run_dir/project_root/task_id/attempt_id` 均不得包含 `/`、`..` 或 NUL；最终路径必须 `resolve()` 后仍位于预期目录。

### 4.3 RunState 扩展与迁移

`RunStateSchema` 增加可选字段：

```python
mode: str = ""
tasklist_id: str = ""
base_sha: str = ""
current_task_id: str = ""
current_attempt_id: str = ""
workflow_stage: str = ""
review_round: int = 0
requirement_spec_hash: str = ""
waiting_reason: str = ""
needs_info: List[Dict[str, Any]] = field(default_factory=list)
last_error_code: str = ""       # dirty_worktree / dag_cycle / lease_lost / review_schema...
exit_code: int = 0
```

- 运行状态规范为 `pending/preflight/running/waiting_for_user/completed/failed/cancelled`；旧 `aborted` 继续可读并按“已中止的失败态”兼容，新入口优先写 `cancelled`（用户取消）或 `failed`（执行失败）。新增 `mark_preflight()`、`mark_waiting_for_user()`、`mark_cancelled()`。
- `get_resume_context()` 的可恢复集合增加 `waiting_for_user`，并保留旧 `running/failed/aborted`；`completed/cancelled` 不可恢复。恢复 waiting 时必须先读取答案/批准文件，不能直接重放危险命令。
- `_SCHEMA_VERSION = 2`；`verify_integrity()` 接受 1/2；`_load_from_disk()` 将 v1 的 `state` 字典补默认值后构造。
- 不把完整 TaskItem、完整 Evidence 或 Agent 输出放入 `history`。`history` 继续最多 100 条（`run_state.py:186-199`），每条只存 `task_id/attempt_id/stage/result_kind/evidence_ids` 等摘要。
- `commits_made` 只统计由本系统显式提交 API 实际成功的提交；默认 no-commit 时为 0。不能把“Agent 自报已 commit”计入该字段。
- 关键审计（DENY、rollback、commit、授权、lease 冲突）写 Evidence 失败时，对应危险操作必须失败关闭；普通 notes 写入失败可 warning。`RunState`/审计损坏且 backup 不可用时 fail closed，不得重置 iter/task 状态后继续覆盖。

### 4.4 run_id 传递表

| 起点/终点 | 必传值 | 实施位置 |
|---|---|---|
| Ralph 插件 → RunState/GitDriver | 新建的 `run_state.state.run_id` | `plugins/autonomous.py:262-281`、`:337-343` 已基本具备 |
| Ralph 插件 → LoopConfig/Handlers | `run_dir/tasklist_id/base_sha/evidence_store` | 扩展 `_build_loop_config`、`_build_components`、`_build_stage_handlers` |
| Ralph 主循环 → IterationContext | `run_id` 已有；补 `task_id/attempt_id/lease_token` | `loop_controller.py:328-342` |
| IterationContext → Dev/Fix/Review/Verify | 从 context 读取并写入每条 Evidence | 各 Handler 的 `do_handle` 入口 |
| LoopEngineering 插件 → LoopKernel | 插件生成的 `le-...` 作为可选 `run_id` 构造参数 | `kernel.py:47-56`、`:76`；插件 `:106-121`、`:154-163` |
| LoopKernel → LoopEvent | 统一 `self._run_id`，事件已经携带 | `kernel.py:97-118` |
| LoopKernel → HandoffAdapter/HandoffItem | `run_id` 放入 `config.extra` 或 execute 参数；写入 `HandoffItem.metadata` | `handoff_adapter.py:73-104`、`:188-198` |
| HandoffAdapter → Dispatcher/executor | `extra_context={"run_id","task_id","attempt_id"}`；自定义 executor 从 `item.metadata` 读取 | `handoff_adapter.py:200-237` |
| Dev/Fix → legacy dispatch | 新增可选 `extra_context`，与现有 context 合并；`task_id` 用票据 ID，`run_id` 单独传 | `dev_handler.py:112-137`、`fix_handler.py:167-200`、`dispatch/legacy.py:127-174` |
| legacy dispatch → ClaudeCodeSubAgentAdapter | 合并后的 context 原样传入 `invoke_agent` | `dispatch/legacy.py:155-174`、`claude_code_subagent_adapter.py:66-86` |
| Adapter → HostLLMBridge | context 进入 request JSON；宿主响应可回传 `run_id/request_id/status` | `host_llm_bridge.py:123-155`、`:240-285` |
| 生命周期插件 → WorkflowLoopController | `exec_context["run_id"]`、`run_dir`、`tasklist_id`、`base_sha` | 扩展 `workflow_loop_controller.py:452-461` |
| 生命周期 → ReviewHandler | `IterationContext.run_id` 不再使用 `workflow-loop-<iter>` 临时值 | 修改 `run_workflow_loop.py:274-294` |

禁止使用全局变量或模块级“当前 run_id”。插件实例仍须保持无状态（`plugins/__init__.py:6-15`），每次执行的状态只放在本次 `ctx`、局部对象和持久化文件中。

---

## 5. CLI 参数接线、校验与退出码

### 5.1 新增/调整参数

所有新增参数在 `scripts/cli/parser.py` 中显式声明；内部构造的 `argparse.Namespace` 用 `getattr(args, name, default)` 读取，保证旧测试和第三方适配器缺少新属性时仍可运行。

| 参数 | 默认 | 消费方与语义 |
|---|---|---|
| `--tasklist-file PATH` | `None` | 导入既有 TaskList JSON；与 `--tasklist-id` 互斥。导入先校验 schema/DAG，再复制到当前 store，不修改源文件 |
| `--tasklist-id ID` | `None` | 配合 `--tasklist-store` 使用；resume 时若 RunState 已记录则无需传 |
| `--tasklist-store PATH` | `.gnhf/tasklists` | TaskListManager 根目录；相对路径基于 `project_root`，禁止 `..` 越出项目根（若允许外部清单，只能通过显式 `--tasklist-file`） |
| `--claim-lease-seconds N` | `1800` | 票据租约；范围 60–86400，心跳自动续约 |
| `--task-max-attempts N` | `3` | 单个 TaskItem 的领取/执行上限，1–20 |
| `--max-fix-attempts N` | `2` | 同一次 verify 失败后的同轮 fix/reverify 上限，0–5；0 表示禁用同轮 fix |
| `--max-review-rounds N` | `2` | 有代码变化时的最大复审轮数，1–5 |
| `--review-base REF` | `None` | review 的 base；None 使用 run 开始时记录的 `base_sha`。必须解析为有效 commit，参数放在 `git ... --` 之后防选项注入 |
| `--spec-doc PATH` | `None` | Spec 审查输入；None 时由 stage artifacts/显式 `verify_artifacts` 查找；找不到且无用户 N/A 批准则等待用户 |
| `--standards-doc PATH` | `None` | Standards 审查输入；None 时尝试 `docs/spec/CONSTITUTION.md`，不存在且无 N/A 批准则等待用户 |
| `--spec-na-reason TEXT` | `None` | 用户显式批准“本项目无 Spec/该轴不适用”的理由；写入审计。Agent 输出不能代替此用户参数，未提供时不得静默跳过 |
| `--standards-na-reason TEXT` | `None` | 同上，针对 Standards；空字符串等同于未批准 |
| `--approve-no-tests TEXT` | `None` | 仅用于无测试项目的用户显式 N/A 批准及理由；未提供时测试命令为空、0 测试或不可验证均失败/等待，不能按通过处理 |
| `--auto-review` | `False` | 允许 Ralph 在用户把 `review` 加入 `--auto-stage-order` 之外，显式启用每轮 review；默认阶段顺序仍保持兼容。启用后双轴策略与 lifecycle 相同 |
| `--lifecycle-max-iterations N` | `3` | 八阶段 WorkflowLoopController 的回退迭代上限，1–10；别名/映射 `--max-iterations` 时需避免与旧 loop 参数冲突 |
| `--allow-dirty` | `False` | 显式允许在已有改动的工作区继续；必须保存 HEAD/index/status 基线并登记路径，重叠或归属不明时 waiting，而非覆盖 |
| `--allow-non-git` | `False` | 显式允许无 Git 项目执行受限写入；未提供时在开发前以预检错误停止。允许后禁用所有 checkout/clean/add/commit/rollback |
| `--auto-commit` | `False` | 唯一正向本地提交开关；也可由显式 `auto_commit=true` 配置开启。必须通过路径所有权、用户暂存区保护、命令授权和审计门禁；永不 push |
| `--auto-no-commit` | `False` | 保留旧 flag；与 `--auto-commit` 同时出现时 no-commit 优先，并记录配置冲突，不报错也不提交 |
| `--auto-confirm-mode` | `smart` | 真正传入 `SmartConfirmation`/命令策略；`ASK` 进入 `waiting_for_user`，任何模式都不允许非交互自动批准 |
| `--project-full-lifecycle` | 已有 `False` | 路由到新 `project-full-lifecycle` 插件；与 `--autonomous` 同时出现时参数错误，避免两套循环嵌套 |

现有 `--auto-resume` / `--auto-resume-latest` 应改为 argparse 互斥组或在 facade 显式校验；当前插件只是优先处理 `--auto-resume`（`plugins/autonomous.py:236-260`），同时传入不会报错。建议同时校验：

- `--auto-stage-order` 只能包含 `plan/dev/verify/fix/review`；未知项返回退出码 1 并指出合法值，不再像 `plugins/autonomous.py:180-190` 那样静默跳过并使用 set 的不确定顺序。
- `--max-fix-attempts=0` 时保留“verify 失败直接返回”的旧行为。
- `--review-base` 只允许 commit-ish，不允许路径；解析失败退出 1。
- 所有相对文档路径必须位于 `project_root` 内，或由用户显式提供绝对路径并读取；不得把文档内容写入仓库外。
- `--project-full-lifecycle` 与 proposal/business-flow/browser-test 等特殊模式继续互斥， facade 现有检查需把 lifecycle 纳入 `autonomous_present` 一类的长任务标志（`facade.py:108-152`）。

### 5.2 退出码

冻结码表如下，与 `ENGINEERING_FUSION_PRD.md` §8.2 和测试计划 §1.3 对齐；具体原因写入 `RunState.last_error_code`，不再依赖扩张退出码表达所有异常：

| 码 | 含义 | 典型 `error_code` / RunState 状态 |
|---|---|---|
| 0 | 所有必需阶段、测试、D1–D6、Spec/Standards 与证据门禁完成；显式 N/A 必须有用户批准记录 | `completed` |
| 1 | 执行/测试/评审失败、fix/attempt/迭代上限、fatal、lease 丢失、DAG 失败、Evidence/Review 协议错误 | `failed`；`test_failed/review_blocked/attempt_exhausted/fatal/lease_lost/dag_cycle/review_schema` |
| 2 | CLI 参数、路径、task 文件、mutex、配置、TaskList schema、Git 预检、脏区未授权、非 Git 未授权 | 尚未进入主循环时可不建 run；已建则 `failed`，`dirty_worktree/non_git_not_allowed/tasklist_schema/invalid_argument` |
| 3 | **仅旧 `--autonomous` 兼容**：命中 `stop_when`；是否视为成功由旧模式决定，facade 原样返回。`--project-full-lifecycle` 不使用 3 | `completed` 或 `stopped`（旧状态兼容） |
| 4 | `needs_info`、`waiting_for_user`、ASK 未批准、缺少 Spec/Standards/测试 N/A 批准；可同 run resume | `waiting_for_user`，保存问题/命令/恢复点 |
| 130 | 用户中断/取消，不再启动新 Agent、测试、提交或回滚 | `cancelled` |

旧 Ralph `run()` 的 `2=fatal` 是控制器内部返回值，不直接等于新进程码：插件边界把 fatal 映射为进程码 1，并设置 `last_error_code=fatal`；连续失败 abort 同样为 1。`run_workflow_loop.py` 的项目根错误从 2 保持为 2，审查失败从 1 保持为 1，waiting 从当前普通失败改为 4。

精确退出码传递：

1. 插件内部定义 `EngineeringExit(code, error_code, message)` 异常或结果对象，但 `execute()` 最外层统一 `ctx.extra["exit_code"] = code` 并仅在 `code in (0, 3)` 时返回 True。
2. `facade._dispatch_through_v3()` 在 `result` 返回后：
   - dry-run/no-match 逻辑保持原样；
   - 插件匹配时读取 `ctx.extra.get("exit_code")`；
   - 没有该字段时仍按 `result.success` 返回 0/1，兼容旧插件和测试；
   - 项目根不存在、缺少 task、task 文件不存在、mutex 等 facade 预检从旧 1 改为 **2**，并同步 `test_v4_facade_coverage.py`。
3. `main_compat()` 已直接返回 `_dispatch_through_v3()` 的整数（`facade.py:43-50`）；实现时需确认最外层 CLI 使用 `sys.exit(main_compat())`，不能再把非零码压成 bool。
4. `run_workflow_loop.main()` 与主 CLI 共用同一退出码常量/映射；`WorkflowRunResult` 携带 `exit_code/waiting_reason`，不能只靠 `overall_success` 推断 4。

---

## 6. verify 同轮 fix、命令 fail-closed 与 Git 安全

### 6.1 同轮 verify → fix → reverify 控制流

当前 `RalphLoopController._run_one_iteration()` 在任一非 fatal 阶段失败后立即返回（`loop_controller.py:371-385`）。建议只在 `StageKind.VERIFY` 分支增加有界策略，不改变 Handler 基类和 `StageResult` 基本结构。

伪代码：

```python
for stage_kind in stage_kinds:
    if stage_kind == StageKind.FIX and iter_ctx.fix_already_handled:
        continue

    stage_result = handler.handle(iter_ctx)
    total_token += stage_tokens(stage_result)

    if stage_kind == StageKind.VERIFY:
        iter_ctx.verify_artifacts = stage_result.artifacts
        if _is_fixable_verify_failure(stage_result):
            stage_result, fix_tokens = self._fix_and_reverify_bounded(
                iter_ctx, stage_result
            )
            total_token += fix_tokens
            iter_ctx.fix_already_handled = True

    if stage_result.kind == "fatal":
        return fatal_iteration(...)
    if stage_result.kind in ("failed", "retriable"):
        return failed_iteration(...)
```

`_fix_and_reverify_bounded` 的规则：

1. 仅当 `FIX` handler 存在、`max_fix_attempts > 0`，且失败类型是测试失败/可修复验证失败时进入；安全问题、needs_info、Git 脏工作区、空 diff 等不自动 fix。
2. 以 `failure_fingerprint = sha256(test_command + returncode + 规范化失败摘要 + 关键 finding)` 标识同一失败；`fix_attempts` 存放在 `IterationContext`，并同步到 TaskItem，key 为 fingerprint 前 16 位。
3. 每次 fix 前检查：
   - 该 fingerprint 的 fix 次数 `< max_fix_attempts`；
   - TaskItem `attempts < max_attempts` 且 lease 仍有效；
   - 没有出现非本任务路径或安全红线。
4. 调用 FIX 后只有 `kind=success` 才重新 VERIFY；FIX 返回 retriable/fatal 时立即结束，不重复 verify。
5. reverify 前采集 `diff_hash`（tracked diff + 已登记 untracked 文件内容）。若 fix 成功但 `diff_hash` 与 fix 前完全相同，返回 `fix_no_effect`，不再运行同一测试；为兼容没有真实 Git 的 mock，`diff_hash=None` 时不启用该短路。
6. reverify 仍失败则更新 fingerprint：
   - 新失败可再次 fix，但总次数仍受 `max_fix_attempts` 限制；
   - 相同 fingerprint 且上次 fix 无效果，直接停止；
   - 达到上限返回最后一次 verify 结果，附 `fix_exhausted=true` 和所有 evidence ID。
7. 同轮所有 fix/reverify 共用 `iter_index`，但每次 `stage_call` 写独立 Evidence，`attempt` 序号递增。RunState 外层只记录一次迭代结果，避免 `consecutive_failures` 因内部重试连续增加。
8. 如果后续 stage 列表还包含 FIX，使用 `fix_already_handled` 跳过同一失败对应的重复 FIX；如果 verify 最终失败则已提前 return，不会执行第二次。
9. 跨外层迭代/进程 resume：从 TaskItem 的 `fix_attempts` 恢复计数；`verify_cache` 只在当前 context 生效，不跨进程复用测试结果。只有 `(task_id, attempt_id, diff_hash, test_command)` 完全相同的同轮重复调用才可复用，且必须记录 `reused=true`。

现有 `FixHandler` 内部的 `_fix_attempts_per_iter` 保留为直接调用时的最后防线，但新控制器应在调用前预算次数；达到上限时由控制器返回明确失败。这样 `test_phase18_handlers.py:423-441` 对 FixHandler 自身上限的测试无需删除。

### 6.2 脏工作区与非本任务修改

选择**默认停止，不自动隔离提交**。原因：当前没有可靠的文件归属追踪，WorktreeManager 又会强制清理目录（见 §1），自动隔离提交容易把用户改动一起提交或丢失 untracked。

具体策略：

1. **新 run 启动预检**：记录 `HEAD`、branch、staged/unstaged/untracked/renamed 清单和 index 基线。存在改动且未传 `--allow-dirty`/未显式配置允许时，返回进程码 **2**、`error_code=dirty_worktree`，打印每个路径和“请先提交、自行 stash，或使用 --allow-dirty 并确认路径归属；程序不会替你 checkout/clean”。不执行任何 Git 写操作。
2. **显式 `--allow-dirty`**：保存预检 status、index/tree hash 与路径 sha256，形成 `preflight_baseline`。已有用户修改占据的路径默认加入 `protected_paths`，Agent 不得写入；若 `allowed_paths` 与这些路径重叠、无法区分归属或出现未登记新路径，任务进入 `WAITING_FOR_USER`（进程码 4），不得先覆盖再补救。用户可在批准文件中逐项授权接管；授权后仍只允许精确路径，且保留原 index 状态。
3. **非 Git 目录**：默认在开发前以进程码 2、`non_git_not_allowed` 停止；只有显式 `--allow-non-git` 才继续，并在报告/Evidence 标注“无 Git 回滚能力”。此模式下 review bundle 只能包含文件快照和 `base/head=null`，所有 checkout/clean/add/commit/rollback 禁用；不得伪造 diff。
4. **resume**：读取 run 的 `preflight_baseline/owned_paths/changed_paths` 与 TaskItem 登记路径。当前 status 中只允许这些路径和 run 证据目录；出现其他路径按 `dirty_worktree` 返回 2，若发生在 Agent 执行后且归属冲突则进入 `waiting_for_user`/失败 1，不自动 rollback。没有归属清单的旧 run 一律 fail closed，提示人工确认后新建 run，而不是自动接管。
5. **attempt 前后**：
   - claim 时记录 `base_sha` 和当前 status；
   - Dev/Fix 后立即采集 changed paths，并与 `allowed_paths/protected_paths` 比较；
   - `allowed_paths` 非空时，出现范围外修改或修改 protected path → 停止后续动作，按冲突性质返回 4 或 1，不 rollback、不 commit；
   - `allowed_paths` 为空的旧任务，只有在“干净基线”或“allow-dirty 且所有变更均可明确归因”时，才能把本次 Agent 调用后首次观察到的变更登记为 attempt-owned；这不能发现 Agent 执行期间外部并发写入，日志必须明确该限制。高保障任务必须填写 `allowed_paths`。
6. **不允许自动 stash、reset、checkout 整个工作区、clean untracked**。用户若需保留现场，应自行处理后重新运行。

### 6.3 提交与 rollback 的最小安全 API

`GitDriver` 增加：

```python
def commit_paths(self, message: str, paths: List[str]) -> GitOpResult:
    """仅在显式 auto_commit 授权后，暂存并提交精确 paths。"""

def snapshot_paths(self, paths: List[str], snapshot_dir: Path) -> GitOpResult:
    """复制 tracked/untracked 内容、写 sha256 manifest，并 fsync。"""

def rollback_paths(self, paths: List[str], manifest_path: Path) -> GitOpResult:
    """仅在 snapshot 完整且 sha256 校验通过后，checkout 明确的 tracked paths。"""
```

规则：

- **默认 no-commit**。`LoopConfig.auto_commit` 与 `LoopEngineeringConfig.auto_commit` 的默认值改为 False；只有用户显式 `--auto-commit` 或项目配置 `auto_commit: true` 才允许提交。`--auto-no-commit` 与 `--auto-commit` 同时出现时 no-commit 优先。未开启时 `RalphLoopController` 成功分支只写 `commit_skipped` evidence 和变更摘要。
- `commit_paths` 不调用 `git add -A`；对每个路径做 `resolve().is_relative_to(repo_root)`（Python 3.8 无 `Path.is_relative_to`，用 `relative_to` + 捕获 `ValueError`），拒绝绝对路径、`..`、符号链接逃逸和 `.git` 内部路径。
- 提交前读取 `git diff --cached --name-only`：若已有 staged 内容，**默认停止**并提示用户先处理，避免把用户暂存区卷入；不得为提交而 reset 用户 index。确认 index 为空后才执行 `git add -- <paths>`，再核对 cached 集合与请求路径一致，最后 `git commit -m ...`。若需支持保留用户原有暂存状态的高级模式，必须使用临时 index/`git commit --only` 并单独验证，不在本期最小实现内。
- 旧 `commit(message)` 改为必须传 `paths` 的兼容包装或直接移除 `add_all` 调用。为了满足“提交仅允许明确路径”，**不允许 `paths=None` 表示全部**。现有直接 GitDriver 测试需同步改为显式路径。
- `snapshot_paths` 对每个文件读取、复制、计算 sha256；任一文件失败、大小变化、manifest 写失败或校验失败，返回失败且设置 `snapshot_complete=False`。调用方只有在 `success=True` 后才能 checkout。
- `rollback_paths` 使用 `git checkout -- <明确路径列表>`，禁止 `checkout -- .`；untracked 文件只复制到快照，**不删除**。因此回滚后 untracked 仍可能存在，下一次预检会提示脏工作区，这是有意的安全结果。
- `restore_uncommitted` 恢复后不再 `git add -A`（当前 `git_driver.py:375-376`）；只恢复 manifest 中通过 sha256 校验的明确路径。
- 遇到未授权脏区、路径越界、快照失败或 lease lost，控制器不得尝试 rollback，直接保留现场：预检错误为 2；执行期归属冲突需审批时为 4；其余执行失败为 1，具体原因写入 `last_error_code`。

### 6.4 SmartConfirmation 在命令执行前 fail-closed

扩展 `SmartConfirmation`，但不改变旧 `check()` 的测试语义：

```python
def authorize_execution(
    self,
    command: str,
    *,
    purpose: str,
    noninteractive: bool = True,
) -> ConfirmationResult:
    """供 Verify/Handoff/Workflow/Review 在 subprocess 前调用。"""
```

授权顺序：

1. 空命令、黑名单、`git push`（含普通 push）、`gh pr create`、`git commit` 等自动化禁止操作 → `DENY`。
2. 拒绝 shell 控制符和展开：`;`、`&&`、`||`、管道、反引号、`$()`、输入/输出重定向、后台 `&`。引号内的普通字符需用标准库 tokenizer 正确识别；无法可靠解析时按 `DENY/ASK` 处理。
3. 用 `shlex.split(command)` 得到 argv，以 `subprocess.run(argv, shell=False)` 执行。这样默认测试命令 `python3 -m unittest ...` 可直接运行，且避免 shell 注入。
4. 仅当 `check(argv/command).decision == AUTO` 且命令的可执行文件/首段属于显式允许的测试、lint、只读安全扫描范围时放行。命中白名单但包含危险参数/控制符、或无法静态确认参数安全时，不得 AUTO。
5. `ASK` 不转换为“永久 DENY”后继续跑：生成 `WAITING_FOR_USER` 审批请求（命令、cwd、风险、匹配规则），进程码 4；用户通过同一 run 的 `approvals.json` 显式批准后，以相同命令哈希恢复执行。`DENY` 是拒绝执行，任务 `FAILED`/fatal，进程码 1；若发生在运行前的配置预检则为 2。
6. `--auto-confirm-mode=whitelist-only` 时只接受白名单；`smart` 也必须满足上一条；`blacklist-only` 不得解释为“未知即可执行”，未知命令一律 ASK，未获批准前不执行。任何模式都不能让 Agent 的重试或“修复需要”覆盖 DENY。
7. `VerifyHandler`、`HandoffAdapter._run_test_command`、`run_workflow_loop.DefaultStageExecutor._execute_test_verification`、`DocCodeConsistencyChecker` 调用前的 `ReviewHandler` 都必须调用同一授权入口。对 Checker 内部的测试命令，在构造前预检完全相同的 `test_command`，避免漏口；GitDriver 的写操作使用独立的内部参数校验，不依赖 shell 白名单。
8. 授权/等待/批准/拒绝结果写 Evidence：命令、cwd、决策、matched pattern、risk score、purpose、命令哈希和批准人（本地用户标识）。关键审计写失败必须阻止执行。

注意：Agent 通过自身工具执行的 shell 不经过上述 Python 包装。生命周期 prompt 必须声明禁止 commit/push/PR 和越界修改，宿主 gateway/权限层仍需另行限制；本设计不宣称覆盖该路径。

### 6.5 测试结果判定修正

Verify 必须同时证明“命令真实启动、returncode=0、failed=0、执行测试数 >0”，关键词计数用于补充而不是替代退出码：

- `returncode == 0` 且 `failed == 0`：还必须从 unittest/pytest 报告或可靠输出中得到 `total/passed > 0`；`passed>0` 或 `total = passed+failed+skipped > 0` 均可，但 0 测试、仅 `echo PASS`、只打印“ok”不算通过；
- 输出解析与 returncode 冲突（例如 rc=0 但出现 failed>0，或 rc≠0 却统计为 0 failed）：按更保守的失败/不可验证处理，保留原始输出和 `inconsistent_test_output`；
- `returncode != 0`：无论是否解析到 `FAILED/ERROR`，均为失败，保存 returncode 和输出尾部；
- 命令不存在、超时、被信号终止、收集错误、报告缺失、输出无法解析：`error/unverifiable`，不得用初始化的 `(0,0,0)` 当通过；
- 未配置测试命令或确实无测试：`status=not_run/na_pending`，默认进入 `WAITING_FOR_USER`（进程码 4）；只有 `--approve-no-tests` 或同 run 的显式用户 N/A 批准才能记为 `not_applicable`，且任务/阶段报告必须显示该批准。旧 `test_phase18_handlers.py:299-307` 的“空命令 success”预期需按 §9.2 修改；
- 安全扫描不可用/工具缺失：`unverifiable`，若属于必需安全门禁则等待用户安装/选择其他扫描或显式批准 N/A；`bandit/semgrep` 未安装当前会跳过（`handoff_adapter.py:366-389`），不能声称安全扫描通过。

---

## 7. `--project-full-lifecycle` 插件、真实 Gateway、HITL 与八阶段关系

### 7.1 插件与门面接线

新增 `scripts/plugins/project_lifecycle.py`：

- `name = "project-full-lifecycle"`，与 parser flag 完全对应；
- `priority = 6`（autonomous=5、graph=10 之间，当前 priority 占用见 `plugins/__init__.py:34-42`）；
- `requires_task = False`，因为可以从 `--task-file`、已有 PRD 或 resume 获取输入；但新 run 最终没有 objective 时插件返回明确错误；
- `matches(args)`：仅 `getattr(args, "project_full_lifecycle", False)`；
- `mutex_with`：`goal-cancel/goal-graph/goal-resume/multi-goal/loop/loop-engineering/autonomous`。由于 GoalDispatcher 启动时校验 mutex 对称性（`goal_dispatcher.py:312-342`），必须同步在这些现有插件的 `mutex_with` 中加入 `project-full-lifecycle`，不能只改新插件；
- `execute()` 内延迟 import `WorkflowLoopController`、`LifecycleStageExecutor`、`ReviewHandler`、`TaskListManager`、`RunState`，并把精确退出码写入 `ctx.extra`；
- 在 `plugins/__init__.py` import、加入 `BUILTIN_PLUGINS` 和 `__all__`。

facade 修改：

1. 将 `project_full_lifecycle` 加入 `--task` 豁免/特殊模式判断（`facade.py:175-193`），但插件内部仍校验 objective/task-file。
2. proposal/business-flow/browser-test 与长任务模式的互斥检查（`facade.py:108-152`）纳入 lifecycle，避免这些提前 return 的提示词模式绕过插件互斥。
3. 不在 facade 直接写八阶段流程；facade 只负责项目根、ctx、mutex 和退出码。
4. `PluginContext.extra` 已存在（`plugin_context.py:28-37`），用于传递本次 `run_id/exit_code`，无需修改 dispatcher 的插件 bool 契约。

### 7.2 与 autonomous、loop-engineering 的关系

| 模式 | 控制器 | 任务粒度 | 关系 |
|---|---|---|---|
| `--autonomous` | `RalphLoopController` | 一个 objective 对应一个或多个 TaskItem；按 frontier 领取 | 四阶段小循环，可通过 `--auto-review` 增加 Review |
| `--project-full-lifecycle` | `WorkflowLoopController` | 八阶段；stage 5 生成 TaskItem，stage 6 按 frontier 执行全部可完成票据，stage 7 全量验证，stage 8 复审 | 八阶段大循环；复用 Dev/Fix/Verify/Review，但不实例化 RalphLoopController |
| `--loop-engineering` | `LoopKernel` | Discovery/HandoffItem | 保持现有五步闭环；只接收统一 run_id/evidence 约定，不把 HandoffItem 变成第二套实现票据 |

禁止 lifecycle stage 6 再启动 `RalphLoopController`，否则会出现“八阶段循环嵌套四阶段循环”和双重 commit/rollback/计数。stage 6 的“多个任务”只是一次阶段执行中的 frontier 排空，不是新增独立循环框架。

### 7.3 真实 Agent Gateway 注入

`LifecycleStageExecutor` 构造参数建议：

```python
class LifecycleStageExecutor:
    def __init__(
        self,
        gateway,                       # 必须实现 invoke(agent_type, task, context) -> AgentCallResult
        task_manager,
        evidence_store,
        command_authorizer,
        test_command,
        max_fix_attempts=2,
        max_review_rounds=2,
        doc_paths=None,
        log=None,
    ): ...
```

`ClaudeCodeGateway` 是生产实现：

- 内部使用现有 `ClaudeCodeSubAgentAdapter(project_root)`（`claude_code_subagent_adapter.py:24-41`），不更换技术栈；
- `invoke()` 传入 `agent_type/task/context`，context 包含 `run_id/task_id/attempt_id/stage/project_root/allowed_paths/acceptance_criteria`；
- 将 adapter 的 `success/output/error/request_id/timed_out` 规范化为 `AgentCallResult`；
- 每次调用写 Evidence，保存 request_id、output sha256 和脱敏摘要；
- 无可用 gateway、导入失败、超时或 `success=False` 时返回失败，**不能像 DefaultStageExecutor 的开发阶段那样直接成功**（对比 `run_workflow_loop.py:167-184`）。

各阶段行为：

1. **REQUIREMENTS / ARCHITECTURE / UI_DESIGN / TEST_DESIGN**：阶段 1–5 都必须经过 gateway。已有 `--prd-path` 等文档只能作为输入，对应角色仍须校验完整性、更新或明确确认适用，并留下真实输出和 artifact hash；仅 `Path.exists()` 不得成功。UI 若确不适用，必须给出需求/架构依据，且由用户显式 N/A 批准或在有审查证据时按 PRD 确认；不能静默跳过。关键目标、AC、测试命令或规格冲突缺失时进入 waiting。
2. **TASK_BREAKDOWN**：调用 architect/solo-coder，输出必须是可校验的 TaskList JSON（或 JSON code fence）。经 `TaskListManager.import_items()` 校验 ID、依赖、`requirement_ids`、路径和验收标准后写入；无法解析属于输出协议/执行失败，进程码 1（参数或 schema 预检错误才为 2），不得回退到随意解析 Markdown 表格。用户也可用 `--tasklist-file` 直接提供，但仍需 gateway 校验/确认。
3. **DEVELOPMENT**：循环调用 `claim_next()` 直到当前 frontier 排空。每个任务执行 DevHandler、VerifyHandler 和 §6 的同轮 fix；完成后 `transition_task(COMPLETED)`，再领取下游任务。这里的循环是任务队列 drain，不是新的阶段控制器。
4. **TEST_VERIFICATION**：在 `project_root`（或明确 worktree）以 `cwd=project_root` 对全部任务的累计变更执行最终测试/安全检查；可以复用 VerifyHandler，但 `task_id` 可为空、scope 为整个 run，并写 run-level evidence。需求—测试映射用于 D3/D4，未覆盖 AC 标为 `unverifiable`。
5. **DOC_CODE_REVIEW**：调用扩展后的 `ReviewHandler`，先构建一次 review bundle，再逐项执行 D1–D6 和 Spec/Standards 独立 Agent 审查。D1–D6 每项保存 `pass/fail/unverifiable`、需求/AC 关联和证据；关键项 `unverifiable` 不得通过。
6. **回退**：继续使用 `RollbackStrategy` 的 D1–D6 映射（`workflow_loop_controller.py:192-251`）。D1/D2/D4/D5/D6 默认回 DEVELOPMENT，D3 回 TEST_VERIFICATION；Review finding 必须转换为对应 `GapItem`，并关联 task_id/requirement。回退到 DEVELOPMENT 时只重开相关票据为 PENDING，并使受影响证据失效或重新验证；不得把全部已完成任务无差别重置。根因是 PRD/架构缺失或冲突时进入 NEEDS_INFO/WAITING_FOR_USER，不得让代码迎合未裁决规格。

`WorkflowLoopController` 只需小扩展：

- 构造增加可选 `run_id/run_state/tasklist_manager/evidence_store`，全部默认 None；
- `_execute_single_stage()` 的 context 增加这些键（现有自定义 executor 只读所需键，不受影响）；
- `StageExecutionResult.artifacts` 继续承载 `overall_passed/gap_list`，新增 `status/needs_info/review_status/evidence_ids`；
- `WorkflowRunResult` 增加 `final_status="failed"`、`exit_code=1`、`needs_info=None`，保持 `overall_success` 兼容；
- `run()` 在每次 stage 后持久化 `workflow_stage`；遇到 needs_info/waiting 立即停止，`exit_code=4`，不进入 review 回退，不执行 rollback；
- resume 时根据 RunState 的 `workflow_stage` 和 TaskItem 状态计算起始阶段。已完成且 artifact/spec hash 未变的文档、已完成任务不重复调用 Agent；若 spec/AC 已变化，相关证据失效并重跑受影响阶段。`IN_PROGRESS` 且 lease 过期的任务先安全回收；仍有效的其他 worker 任务按执行冲突返回 1，并在 `error_code=lease_held` 中说明，不冒充参数错误。

`run_workflow_loop.py` 独立 CLI 也应复用 `LifecycleStageExecutor`，或至少接入同一 gateway/command guard；不能继续保留“开发默认成功”的路径作为生产默认。原有仅检查文档的 `DefaultStageExecutor` 可保留为 `--legacy-doc-executor` 测试/兼容选项，但不得被 `--project-full-lifecycle` 使用。

### 7.4 HITL / needs_info 协议

Agent 可返回两种形式：

1. adapter/host response 的结构化字段：`status="needs_info"`、`questions=[...]`；
2. output 末尾 JSON code fence：

```json
{
  "status": "needs_info",
  "questions": [
    {
      "question_id": "q1",
      "question": "鉴权失败时应返回 401 还是跳转登录页？",
      "context": "验收标准 AC-003 未说明",
      "blocking": true
    }
  ]
}
```

解析规则：

- 只有明确结构才判定 needs_info；普通文本中的“我需要确认”不自动识别，避免误停；
- 解析成功后：缺信息/规格冲突走 `NEEDS_INFO`，风险命令/HITL 批准走 `WAITING_FOR_USER`；保存问题或待批准命令、命令哈希和 evidence，RunState 保存 `current_task_id/attempt_id/needs_info/waiting_reason`，进程退出 **4**；
- 不自动批准。`LoopKernel.request_human_checkpoint()` 当前默认自动批准（`kernel.py:367-387`），在 lifecycle/engineering 路径中必须注入非自动批准实现；无人应答时返回等待/暂停，而不是 `approved=True`；
- 为避免再设计交互式终端，最小实现复用 `--auto-resume <run_id>`，从 `<run_dir>/answers.json` 读取回答、从 `<run_dir>/approvals.json` 读取命令/风险批准。答案格式 `{"task_id":"...","answers":{"q1":"..."}}`，批准格式 `{"command_sha256":"...","decision":"approved","reason":"..."}`；启动时校验 run/task/attempt 与命令哈希，写回 TaskItem/审计后分别执行 `NEEDS_INFO → PENDING` 或恢复原等待命令。本期不新增交互式问答终端；
- HITL 暂停不执行 rollback，不释放为可被其他 worker 抢占的普通 PENDING，直到答案/批准被显式接收；
- 若宿主 bridge 只能传 `success/output`（`host_llm_bridge.py:240-285`），则解析 output JSON 是最小可用路径；后续可给 `write_response` 增加可选 `structured` 字段并保持旧参数兼容，但需要宿主执行端配合回传。

---

## 8. Review Bundle、Spec/Standards 独立调用、结果 schema 与复审

### 8.1 Bundle 内容

`ReviewBundleBuilder.build(run_context, task_ids, round_no)` 生成：

```json
{
  "schema_version": 1,
  "bundle_id": "rb-...",
  "run_id": "r-...",
  "task_ids": ["task_..."],
  "attempt_id": "att-... 或 null",
  "round": 1,
  "base": {"ref": "r-run-start", "sha": "<base_sha>"},
  "head": {"sha": "<HEAD>", "worktree_dirty": true},
  "merge_base": "<merge-base-sha>",
  "diff_hash": "sha256 of tracked patch + untracked contents",
  "tracked": {
    "patch_path": "tracked.patch",
    "files": [{"path": "src/a.py", "status": "M", "additions": 3, "deletions": 1}]
  },
  "untracked": [
    {"path": "src/new.py", "size": 120, "sha256": "...", "snapshot_path": "untracked/src/new.py"}
  ],
  "excluded": [{"path": "...", "reason": "ignored/out-of-scope"}],
  "created_at": "...",
  "warnings": []
}
```

构建算法：

1. `base_sha` 使用 RunState 在新 run 开始时记录的 HEAD；`--review-base` 显式指定时先解析为 commit。
2. `head_sha = git rev-parse HEAD`；`merge_base = git merge-base <base> HEAD`。若 base 是 run 开始 HEAD，通常 merge-base 就是 base。
3. 路径集合来自 TaskItem.changed_paths、attempt evidence 和当前 status 的并集；先执行 §6.2 的归属/越界检查。
4. tracked diff：

   ```bash
   git diff --binary --find-renames <merge_base> -- <明确路径...>
   ```

   该比较覆盖 base 到当前工作树，因此包含 run 内已提交和未提交的 tracked 变化。另存 `git status --porcelain=v1 --untracked-files=all` 和 `git diff --numstat` 作为索引证据。
5. untracked：逐个复制到 bundle 的 `untracked/`，计算 sha256；也可生成 `git diff --no-index -- /dev/null <file>` 补丁，但必须接受 `git diff --no-index` 的返回码 1 是“有差异”而不是执行错误。
6. 忽略 `.git`、已忽略文件、run 证据目录；二进制文件只记录 metadata 并加 `binary_not_text_reviewed` warning。若必需审查无法读取二进制内容，不得声称已审查。
7. 所有路径必须是仓库相对路径；拒绝符号链接逃逸和路径穿越。Bundle 写入 `<run_dir>/evidence/review/<bundle_id>/`，原子写 `bundle.json`。
8. 空 diff 且无 untracked：不调用 Agent 制造“已审查代码”结论；返回 `status=unverifiable, reason=empty_diff`。文档型任务可只审查显式文档 artifact；预期必须产生代码变更的任务无 diff 时不得完成，除非有“无需代码变更”的独立审查证据。

### 8.2 两次独立 Agent 调用

`ReviewService` 的输入：

- 同一个 `ReviewBundle`；
- Spec 审查：`spec_doc`、相关 TaskItem 验收标准、Objective；
- Standards 审查：`standards_doc`、项目约束、相关规则；
- 两次调用使用**不同的 prompt 和独立 `AgentCallResult`**，不得把 Spec 的结论或对话历史传给 Standards；
- 不允许一次调用同时要求“请分别做 Spec 和 Standards 审查”来替代两次调用；
- 每次调用设置独立 `review_id`、`review_type=spec|standards`，写独立 evidence；
- 可并行发起（若 gateway 支持），但为降低文件桥接 marker 竞争，默认串行。现有 HostLLMBridge 使用单一 `protocol.marker`（`host_llm_bridge.py:147-160`），并行请求可能互相覆盖，因此本期不要并行。

无输入或无法验证时，按正式 PRD 的“双轴均必须完成”处理，不允许静默跳过：

| 情况 | 行为 |
|---|---|
| Spec 路径不存在/为空，且无 `--spec-na-reason`/批准记录 | `spec.status=na_pending`，生成 `WAITING_FOR_USER`，进程码 4；不得进入“通过”聚合 |
| Standards 不存在/为空，且无 `--standards-na-reason`/批准记录 | `standards.status=na_pending`，同上；不能用 Spec 通过抵消 |
| 用户显式提供 N/A 理由并批准 | 对应轴 `status=not_applicable`，保存批准人/时间/理由/spec hash；这不是 `passed`，最终结论为 `passed_with_approved_na`，摘要逐项展示 |
| Agent 超时/不可用/返回非 JSON | `status=error/unverifiable`，允许一次有界协议重试；仍失败则 Review 不通过，进程码 1、`error_code=review_unverifiable`；若需要用户选择 reviewer/规格则可码 4 |
| 确定性 D1–D6 无文档/检查器无法判定 | 新 engineering 模式逐项标 `unverifiable`；关键项阻塞并进入 waiting 或失败，不伪造 pass。仅旧 `--legacy-doc-executor`/未接入工程合同的 Ralph 测试路径保留旧 `no_docs` retriable 行为 |

### 8.3 结果 schema

要求 Agent 只输出一个 JSON 对象（允许末尾 code fence）：

```json
{
  "schema_version": 1,
  "review_type": "spec",
  "bundle_id": "rb-...",
  "status": "completed",
  "summary": "发现 1 个 P1",
  "findings": [
    {
      "finding_id": "spec-001",
      "severity": "P1",
      "category": "missing_acceptance_criterion",
      "title": "错误路径未实现",
      "description": "AC-003 要求...",
      "file": "src/auth.py",
      "line_start": 42,
      "line_end": 57,
      "evidence_refs": ["ev-...", "rb-...:src/auth.py"],
      "task_id": "task_...",
      "acceptance_criterion": "AC-003",
      "suggested_fix": "补充 401 分支及测试",
      "confidence": "high"
    }
  ]
}
```

校验规则：

- `review_type` 必须与调用一致，`bundle_id` 必须匹配，防止旧结果套用到新 diff；
- `severity` 仅 `P0/P1/P2/P3`；`confidence` 仅 `high/medium/low`；
- P0/P1 必须有 `title/description/suggested_fix`，并至少有 `file` 或 `evidence_refs`；无法定位的问题降为 `P2` 或要求补充证据，不能作为 P0 阻断；
- `file` 必须存在于 bundle 的 tracked/untracked 文件清单，或明确属于文档 artifact；否则标记 `invalid_evidence`；
- 不允许 Agent 自行把 `status` 写成 `passed` 来替代 findings 校验；聚合器只根据 findings 和证据计算；
- 输出缺失、JSON 无法解析、schema 版本不支持：`error`，不是 `passed`。

严重级别与处置：

| 级别 | 含义 | 处置 |
|---|---|---|
| P0 | 安全、数据破坏、核心验收缺失、必然失败 | 阻断；任务 BLOCKED 或回退 DEV，需优先修复 |
| P1 | 明确功能/标准/验收偏差 | 阻断；生成修复票据或回填原 TaskItem |
| P2 | 可维护性、边界覆盖、文档不准确 | 不阻断，但写入任务备注/后续清单；摘要必须列出数量 |
| P3 | 建议/风格 | 不阻断，仅归档 |

聚合结果：

```text
axis_status = passed | failed | unverifiable | na_pending | not_applicable
blocking = count(P0 + P1) + count(D1-D6 fail) + count(关键 D1-D6 unverifiable)
ready_to_complete =
    测试证据有效或有用户批准的 not_applicable
    AND D1-D6 无 fail、关键项均可验证
    AND Spec/Standards 均 passed，或对应轴有用户批准的 not_applicable
    AND blocking == 0
    AND 所有 requirement/AC 有验证证据或批准的 N/A

overall_passed = ready_to_complete 且不存在 na_pending/error/failed
review_status = passed                    # 双轴和 D1-D6 均通过
                passed_with_approved_na   # 无阻断，但存在用户批准的 N/A
                waiting_for_user          # 缺 Spec/Standards/必要验证或审批
                failed                    # P0/P1、D1-D6 fail 或复审超限
                unverifiable              # Agent/证据协议失败，不得当通过
```

最终 CLI/RunState/报告必须逐项打印 `D1...D6=pass/fail/unverifiable`、`spec=...`、`standards=...`、`tests=...`、N/A 批准和证据 ID。`overall_passed` 不得由 ReviewHandler 自身是否执行成功决定，也不能把 `skipped` 计入通过。

### 8.4 复审与防重复

- 每轮 Review 使用相同 `base_sha`、新的 `head_sha/diff_hash/round`；bundle 不复用旧 diff。
- finding 指纹：`sha256(review_type + normalized(file) + category + normalized(title))`，可选关联 `acceptance_criterion`。同一指纹在后续轮次保留 `first_seen_round` 和 `status=open/fixed/accepted`。
- 只有代码或文档发生变化才允许新一轮 Agent 审查；`head_sha + diff_hash + spec/standards sha256` 完全相同时，直接复用上一 verdict，并标记 `reused=true`，避免重复调用。
- 修复后复审仍是两次独立调用；可以在 prompt 中提供上一轮 finding 清单和修复 evidence，但 Spec 与 Standards 仍不得共享彼此的原始结论。
- `review_round >= max_review_rounds` 后仍有 P0/P1：相关 TaskItem 转 BLOCKED/FAILED，Workflow 失败退出 1；不得无限回退。
- D5 只把本次 owned/changed 代码中未解决的占位/TODO 作为阻断，存量无关技术债单列；“已实现 TODO”的启发式结果必须带代码证据，无法判断时标 `unverifiable` 而不是直接放行。
- 复审通过后，将仍开放的 P2/P3 写入单独后续任务或 `TaskItem.notes`，不得静默丢弃。
- 若用户修改需求/AC 或批准新的 spec 版本，`spec_refs/hash` 变化，相关旧测试与 review evidence 标记 stale，必须重新验证；不能仅复用旧 verdict。

---

## 9. 测试策略与需要调整的现有测试

### 9.1 新增测试（实现阶段）

| 测试文件建议 | 覆盖点 |
|---|---|
| `scripts/tests/test_engineering_task_contract.py` | v1 JSON 迁移、未知高版本拒绝、默认字段、原子写失败不破坏原文件、非法状态迁移 |
| `scripts/tests/test_engineering_claim_lease.py` | 多进程 O_EXCL 竞争只领取一次；revision 冲突；过期 lease 回收；旧 token 不能完成；心跳续约；环路径、缺失依赖、frontier 顺序 |
| `scripts/tests/test_engineering_evidence.py` | 并发 JSONL 追加、JSON 原子性、损坏尾行、路径穿越拒绝、输出 sha256、run_id 全字段 |
| `scripts/tests/test_engineering_review_bundle.py` | base/head/merge-base、tracked/untracked、重命名、二进制 warning、路径越界、空 diff、bundle_id 防旧结果 |
| `scripts/tests/test_engineering_review_service.py` | 两次独立调用；缺 spec/standards 为 na_pending 并退出 4；显式 N/A 批准；非法 JSON unverifiable；D1–D6 逐项状态；P0/P1 阻断、P2/P3 不阻断；同 diff 不重复复审 |
| `scripts/tests/test_engineering_same_round_fix.py` | verify 失败后同轮 fix+reverify；达到上限；fix 失败不重复 verify；无 diff 短路；安全问题不自动 fix；iter_index 不增加 |
| `scripts/tests/test_engineering_git_safety.py` | 未授权脏工作区退出 2；allow-dirty 基线/protected paths；非 Git 默认停止；仅显式 auto-commit 且只提交指定路径；已有 staged 无关文件时停止；快照失败不 checkout；rollback 不删除 untracked；restore 不 add_all |
| `scripts/tests/test_engineering_command_policy.py` | `pytest/unittest` 放行；`pytest; rm -rf`、命令替换、未知命令在非交互下进入等待；批准哈希恢复；DENY 不可由 Agent 覆盖；push/PR 拒绝；显式授权的本地 commit 走 GitDriver 而非 shell |
| `scripts/tests/test_project_lifecycle_plugin.py` | 插件匹配/互斥对称性；facade task 豁免；真实 gateway 注入；stage 6 不启动 Ralph；needs_info/waiting 退出 4；resume 不重复已完成阶段；两 CLI 入口码表一致 |
| `scripts/tests/test_engineering_run_id_propagation.py` | Ralph、LoopKernel、HandoffItem、legacy context、bridge request、lifecycle exec_context 的 run_id/task_id 一致 |

多进程 lease 测试使用 `multiprocessing` 启动至少 4 个 worker 竞争同一任务，断言只有一个成功；不要只用线程 mock 文件锁。Git 测试继续使用真实临时仓库，与 `test_phase18_git_driver.py:19-55` 的做法一致。

### 9.2 必须修改的现有测试/脚本

| 现有文件 | 修改原因 |
|---|---|
| `scripts/tests/test_task_list_manager.py` | 旧 `update_task_status()` 若保留兼容模式，现有 pending→completed 测试可不动；新增严格迁移/状态机测试。若实现选择让旧 API 也强制状态机，则 `test_progress_calculation` 等直接 pending→completed 的用例必须先 IN_PROGRESS 再 COMPLETED（`:256-280`） |
| `scripts/tests/test_phase18_git_driver.py` | `commit()` 改为必须传明确路径后，`:176-218`、`:239-270`、`:379-385` 的调用需传 `["new.txt"]` 等；新增“不得 `add -A`”断言。rollback 测试需补充快照失败和 untracked 保留场景（`:274-350`） |
| `scripts/tests/test_phase18_integration.py` | `:145-146` 断言至少 1 次 commit。默认配置改为 no-commit 后应断言工作区变更/evidence 存在且 `commits_made == 0`；若测试目标是提交路径，则显式 `auto_commit=true` 并补齐 owned paths、空 index 和审计，不能靠默认开启 |
| `scripts/tests/scripts/run_phase18_e2e_basic.sh` | `:211` 附近要求至少 6 个 commit。默认 E2E 改为检查任务完成、证据和未提交变更；另设显式 auto-commit 的独立场景验证提交，不再验证“默认自动提交” |
| `scripts/tests/test_phase18_config.py` | `:38` 附近固定 `auto_commit` 默认 True，需改为 False；显式 YAML/CLI true 仍可开启，并验证 `--auto-no-commit` 优先级 |
| `scripts/tests/test_v4_facade_coverage.py` | 项目根不存在、缺 task、task 文件不存在、mutex 等预检旧断言为 1（如 `:85-155`），按冻结码表改为 2；插件成功/失败的 0/1 与新增 ctx.exit_code 映射分别测试 |
| `scripts/tests/test_phase18_run_state.py` | `:93` 断言 `schema_version == 1`，升级后改为接受/写入 2，并新增 v1 加载迁移；其他状态/history 测试保持 |
| `scripts/tests/test_phase18_loop_controller.py` | 默认 handler 都成功时无需改构造；新增 verify 失败/fix 成功用例。若调整成功分支，注意 `test_07/08` 对迭代次数和 completed 的既有预期（`:222-235`） |
| `scripts/tests/test_phase18_autonomous_plugin.py` | `_make_args()` 缺少新参数时通过 getattr 默认值可保持；`test_22_build_stage_handlers_has_4` 仍只检查四阶段存在，新增 REVIEW 不影响。若断言精确字典长度或 mutex 集合，需要同步；`:288-304` |
| `scripts/tests/test_phase18_autonomous_plugin.py` 及 `test_v3_plugins.py`、`test_v3_plugin_contract.py` | 新 lifecycle 插件加入 `BUILTIN_PLUGINS` 后，插件数量、priority 唯一性和 mutex 对称性断言需更新；Ralph 等插件 mutex 增加 lifecycle 后，相关集合断言同步 |
| `scripts/tests/test_phase18_cli.py` | 新增参数默认值/非法值/互斥测试；旧 `--auto-no-commit` 测试仍应通过（`:131-134`），但帮助语义改变 |
| `scripts/tests/test_phase18_handlers.py` | `test_14`（`:299-307`）把空测试命令视为 success，与“0 测试不可验证”冲突，应改为 na_pending/waiting，或注入显式 N/A 批准；`test_17` 的 `echo PASS` 不能作为有效测试通过证据，需改用真实临时 unittest。`test_21~23` 补充 run/task/AC context 到达 gateway 的断言 |
| `scripts/tests/test_review_handler.py` | 不注入 gateway 的 legacy 路径可保留 H1/H2 作为旧确定性检查测试；H4 的“无文档 retriable”不能作为新工程通过/跳过口径，需另测 na_pending、显式 N/A、unverifiable 和双轴独立调用。H3 的任意结果集合应收敛为确定异常映射 |
| `scripts/tests/test_workflow_loop_controller.py` | 新增可选构造参数不影响 W1–W8；若 `WorkflowRunResult` 新增必填字段必须给默认值。W2/W8 的回退起点和 accumulated artifacts 预期保持（`:105-163`、`:286-402`）。W9（`:404` 起）名称中的 E2E 仅覆盖真实 ReviewHandler，应改名或另补真实阶段 1–7 测试；新 lifecycle 验收使用受控 gateway 真实产文件、真实测试进程和双轴证据 |
| `scripts/tests/test_loop_engineering_kernel.py` | `LoopKernel` 新增可选 `run_id` 后旧构造不变；新增“插件 run_id 与 report/events 一致”测试。当前 kernel 自建 ID 的断言若存在需调整 |
| `scripts/tests/test_loop_engineering_handoff.py` | `:45`、`:183-204` 使用 `python3 -c "print('ok')"`，不属于安全白名单；接入命令授权后改为明确的 unittest/临时测试脚本命令，或在测试中显式注入已授权 runner。不得为通过测试而把 `python3 -c` 加入通用白名单 |
| `scripts/tests/test_v4_legacy_coverage.py`、`test_ponytail_regression_v4_legacy.py` | 仅在 `_dispatch_via_claude_code` 末尾增加可选 `extra_context`，旧签名/返回 bool 的测试应继续通过；若改为返回结构化结果，则相关 mock 断言需同步修改 |
| `README.md` / `README_EN.md` / `SKILL.md` | 实现完成后需另改文档：当前 README 第八阶段写“发布评审”，代码实际是“文档对照代码审查”（`README.md:1162-1165` 对比 `workflow_loop_controller.py:66`）；并删除“自动提交”宣传。本次架构任务不修改这些文件 |

### 9.3 推荐验证命令

从仓库根执行：

```bash
# 语法兼容（实现阶段至少用 python3.8 与本地 python3.9 各一次；若本机无 3.8，需明确记录未验证）
python3 -m compileall -q scripts

# 定向单元测试
cd scripts
python3 -m unittest discover -s tests -p 'test_task_list_manager.py'
python3 -m unittest discover -s tests -p 'test_phase18_*.py'
python3 -m unittest discover -s tests -p 'test_review_handler.py'
python3 -m unittest discover -s tests -p 'test_workflow_loop_controller.py'
python3 -m unittest discover -s tests -p 'test_loop_engineering_*.py'
python3 -m unittest discover -s tests -p 'test_v3_*.py'
python3 -m unittest discover -s tests -p 'test_v4_*.py'

# 全量测试（以仓库现有 runner 的实际参数为准）
python3 tests/run_tests.py
```

任何依赖真实宿主 LLM、Claude CLI、bandit/semgrep、caffeinate 的用例都要区分“未安装/未验证”和“通过”，不能用 skip 冒充成功。

### 9.4 可能的循环依赖与回归点

1. `plugins/__init__.py → project_lifecycle → workflow_loop_controller → doc_code_consistency_checker`：必须延迟 import，否则 facade 启动变重并可能形成插件循环。
2. `ReviewHandler → engineering.review`，而 `engineering.review` 若 import `IterationContext` 或 `ReviewHandler` 会成环；契约只用 dict/primitives。
3. `WorkflowLoopController.to_stage_kind()` 已在方法内延迟 import `StageKind`（`workflow_loop_controller.py:110-135`），不要改成顶层 import。
4. `DevHandler/FixHandler → dispatch.legacy` 已在方法内延迟 import（`dev_handler.py:99-101`、`fix_handler.py:155-157`）；新增 gateway 时保持这一模式，避免 `dispatch → facade → plugins → handlers` 成环。
5. `task_list_manager` 被 `workflow_engine_v2` 使用；不要让它反向依赖 `workflow_engine_v2` 或 GoalOrchestrator。
6. `LoopEngineeringPlugin → HandoffAdapter → DispatcherAdapter → facade → plugins` 已通过关闭 autonomous/loop-engineering flag 防递归（`loop_engineering/dispatch_adapter.py:121-195`）。新增 context 字段时必须继续保持这些 flag 关闭，不能把 `project_full_lifecycle=True` 透传进子 Agent args。
7. HostLLMBridge 的单 marker 不适合并发 Review；不要因“两次独立调用”而并行写入同一 bridge。

---

## 10. 分文件实施顺序与风险清单

### 10.1 推荐实施顺序

每一步都应保持可独立测试，不要求一次性切换所有入口。

1. **统一契约与退出码（先行）**
   新增 `scripts/engineering/contracts.py`：RunContext、Evidence、Review、AgentCallResult、冻结退出码/错误码；确定 `requirement_ids/spec_refs/evidence_refs` 和 gateway 请求 schema。
   验证：数据类 Python 3.8 兼容性、序列化和 schema 校验单测。

2. **任务契约层**
   修改 `scripts/task_list_manager.py`：schema v2（list/item）、未知字段保留、原子写、严格迁移、完整状态机、depends_on∪blocked_by、DAG、事务、claim/lease、完成证据校验。先保持旧 `update_task_status/get_next_task` 包装可用。
   验证：旧 TaskList 测试 + 新多进程 lease 测试。

3. **RunState 迁移**
   修改 `scripts/autonomous/run_state.py`：schema v2、preflight/waiting/cancelled 状态、需求 spec hash、新游标字段、v1 迁移、接受 1/2 的完整性检查。
   验证：state 持久化/备份/resume 测试。

4. **Evidence 基础**
   新增 `scripts/engineering/__init__.py/evidence.py`；只实现原子 JSON、JSONL、路径校验、脱敏、输出 hash 和 run_id 上下文。关键审计写失败必须能阻止危险操作。
   验证：并发追加和损坏恢复测试。

5. **Git 与命令安全**
   修改 `scripts/autonomous/git_driver.py`、`scripts/autonomous/smart_confirmation.py`：preflight baseline、allow-dirty/non-git、protected/owned paths、显式 auto-commit、精确路径提交/快照/回滚、命令授权与 approvals。
   验证：真实临时 Git 仓库、用户 index 保护和命令解析测试。

6. **Ralph 主循环与 Handler 接线**
   修改 `scripts/autonomous/loop_controller.py`、`handlers/base.py`（如需）、`dev_handler.py`、`fix_handler.py`、`verify_handler.py`、`plugins/autonomous.py`、`dispatch/legacy.py`。
   完成：run/task/attempt/requirement/AC 下传、evidence、同轮 fix、默认 no-commit、真实测试总数/returncode 判定、进程退出码映射。
   验证：phase18 handler/loop/plugin/integration 测试。

7. **Review bundle 与双 Agent**
   新增 `scripts/engineering/review.py`，扩展 `scripts/autonomous/handlers/review_handler.py` 和 `plugins/autonomous.py` 的 REVIEW 装配。保留无 gateway 的 legacy 分支，但新工程路径执行 D1–D6 逐项状态、双轴、N/A 批准和 unverifiable 门禁。
   验证：bundle、schema 校验、两次独立调用、na_pending/N-A/error、复审去重。

8. **CLI、facade 与 lifecycle 插件注册**
   修改 `scripts/cli/parser.py`、`scripts/facade.py`、`scripts/plugins/__init__.py`、现有插件 mutex 声明，新增 `scripts/plugins/project_lifecycle.py`。
   完成参数校验、冻结退出码透传、task 豁免和互斥对称。
   验证：CLI/facade/v3 plugin 测试。

9. **八阶段执行器与 resume/HITL**
   新增 `scripts/engineering/lifecycle.py`，修改 `scripts/workflow_loop_controller.py`、`scripts/run_workflow_loop.py`、`scripts/plugins/project_lifecycle.py`。
   接入真实 gateway、TaskItem stage 5/6、最终 verify/review、needs_info/approvals 和同 run resume。
   验证：Workflow W1–W8 兼容测试 + lifecycle 新 E2E；W9 按实际范围调整。

10. **Loop Engineering 统一 run_id（小步修改）**
    修改 `scripts/loop_engineering/kernel.py`、`handoff_adapter.py`、`scripts/plugins/loop_engineering.py`，必要时修改 `scripts/loop_engineering/dispatch_adapter.py`。
    只传 run_id/metadata/evidence，不合并循环、不改 HandoffItem 为 TaskItem；`auto_commit` 默认 False，客观测试同样接入授权与有效测试判定。
    验证：loop_engineering kernel/handoff/plugin/dispatch adapter 测试。

11. **全量回归与文档口径核对**
    运行 §9.3；更新 README/SKILL 中提交默认值和第八阶段描述；核对没有新增第六套循环、没有隐式 `git add -A`、没有全仓 `checkout -- .`、没有删除 untracked，并确认外部 gateway 强制边界未被夸大。

### 10.2 风险与缓解

| 级别 | 风险 | 缓解/边界 |
|---|---|---|
| P0 | 自动 commit 是现有 Ralph 的成功路径，直接关闭会导致依赖 commit 后 diff/reset 的测试和 E2E 失败 | 明确新约束优先；主代理需确认修改集成测试与 shell E2E。保留工作区 diff，不依赖 commit |
| P0 | 脏工作区停止会让 resume 和用户已有修改更频繁退出 | 新 run 干净基线；resume 读取 owned paths；错误信息列出文件和人工处理建议。不提供“一键清场”危险开关 |
| P0 | Agent 在 Python 外执行任意 git/shell，绕过 SmartConfirmation | 明确不是沙箱；prompt + 宿主权限 + 路径检查 + 事后 status 校验。高安全场景需宿主机权限策略，不能宣称完全阻断 |
| P0 | 归属判断无法发现 Agent 执行期间的外部并发修改 | 干净基线、allowed_paths、阶段后快照；高保障任务必须配置 allowed_paths，必要时后续再接入真正隔离 worktree |
| P1 | TaskList 多进程锁遗留或时钟/ PID 误判 | 默认不自动破坏锁；fencing token + revision CAS 防止旧 worker 写入；人工清理提示 |
| P1 | lease 心跳失败后 Agent 仍在修改文件，Python 只能阻止状态提交，不能强杀子进程 | lease lost 后停止后续验证/提交并提示现场；不自动 rollback；由人工或宿主终止旧任务 |
| P1 | RunState/TaskList 迁移损坏导致空清单覆盖 | 高版本/损坏 fail closed；原子写 + `.bak`；engineering 入口不把加载失败当空列表 |
| P1 | Review Agent 输出不稳定或编造行号 | 严格 JSON schema、bundle_id、文件/证据校验、一次协议重试；error 不放行 |
| P1 | HostLLMBridge 单 marker 和 response 结构有限 | Review 串行；needs_info 从 output JSON 解析；结构化 response 作为后续兼容扩展 |
| P1 | 八阶段 stage 5 自动生成可靠 TaskList 难度高 | 支持显式 `--tasklist-file`；无法解析就失败/needs_info，不把 Markdown 猜测当成可执行票据 |
| P1 | 关闭 shell 管道后，用户现有测试命令（含 `||`、环境变量）失效 | 明确错误并给出 `shlex`/单命令替代；可配置一条无 shell 操作符的测试命令，不静默放开 |
| P2 | `RunState.schema_version=2` 影响旧测试和旧读取方 | 新代码接受 1/2；更新版本断言；旧版本程序不保证读取 v2，发布说明需提示 |
| P2 | 新增 lifecycle 插件导致 mutex 启动校验失败 | 同步修改所有相关插件的对称 `mutex_with`，并用 dispatcher 启动测试覆盖 |
| P2 | 现有 WorktreeManager 的强制清理误删未提交工作 | 本期不用于 rollback；若未来启用，必须先禁用残留 `rmtree`、要求干净/快照并处理 untracked |
| P2 | 证据输出包含密钥或敏感信息 | 脱敏、路径不记录环境变量、限制大小、`.gnhf` 已忽略；仍需避免把生产秘密写入命令行 |
| P3 | `stop_when` 目前只是最近 5 次 summary 的关键词匹配（`loop_controller.py:440-458`） | 本期不扩展为 LLM 判定；只保证退出码 3 精确传递，避免误把它当客观完成条件 |

---

## 11. 编码验收清单（Definition of Done）

- [ ] v1 list/item 可加载并迁移，未知字段保留；v2 写入原子；高版本/损坏/重复 ID 不会被静默覆盖或丢任务。
- [ ] 多进程同时 claim 同一任务只有一个成功；旧 lease worker 无法完成或追加“有效”证据；心跳与过期回收可恢复。
- [ ] `depends_on ∪ blocked_by`、依赖环和缺失依赖均有明确 ID/路径；frontier 顺序稳定，只有带有效完成证据的前置才解锁。
- [ ] 每条测试、Git、Agent、Review、needs_info/approval 都有 run_id/task_id/attempt_id/requirement 关联和 Evidence；关键审计失败会阻止对应危险操作。
- [ ] `RunState` 只存尝试摘要、等待问题与 run 游标，TaskItem 是唯一实现状态真源，Goal DAG 未被替换。
- [ ] verify 失败可在同一外层迭代 fix 并 reverify；次数、无变化和重复验证均有硬上限。
- [ ] 测试命令在 subprocess 前经过授权；ASK 持久化为 waiting（码 4），批准哈希匹配后才执行；DENY 不可被 Agent 覆盖。
- [ ] 未授权脏工作区/非 Git 在开发前退出 2；allow-dirty/allow-non-git 有基线与路径保护；没有自动 stash/reset/全仓 checkout/clean；快照失败绝不 checkout；rollback 不删 untracked。
- [ ] 默认 no-commit；只有显式 auto-commit 才可能提交精确自有路径，且不卷入用户已有 index；任何路径都不自动 push/PR，恢复路径不 `add_all`。
- [ ] 测试必须有真实启动、rc=0、failed=0、测试数>0；0 测试/不可解析/超时/命令不存在不会被当成通过，N/A 有用户批准。
- [ ] `--project-full-lifecycle` 能被插件匹配，facade 不误报缺少 task；阶段 1–6 调用真实 gateway 并校验产物，开发阶段不再无条件成功，stage 6 不嵌套 Ralph。
- [ ] needs_info/waiting_for_user 持久化并退出 4；答案/批准 resume 后回到正确状态；HITL 不会默认自动批准；spec/AC 变化会使旧证据失效。
- [ ] D1–D6 逐项 pass/fail/unverifiable；Spec 与 Standards 是两次独立 Agent 调用；缺输入为 na_pending，显式 N/A 有批准；非法输出 unverifiable；P0/P1 阻断且复审轮数有限。
- [ ] 所有新增 CLI 参数有默认值、校验和冻结退出码；旧 Namespace 缺少新字段时仍兼容；主 CLI 与 `run_workflow_loop.py` 码表一致。
- [ ] 现有测试按 §9.2 更新，全量结果如实记录；未运行的 Python 3.8、真实宿主 gateway 或外部工具不得标记为通过；外部 shell 强制边界若不可证明则明确 BLOCKED。

---

## 12. 需主代理协调的冲突与产品口径

1. **自动提交口径已按 PRD 收敛，但需协调旧测试**：用户给架构师的硬约束是“不自动 commit/push/PR”，PRD 进一步明确为“默认 no-commit，显式 `auto_commit=true` 可本地提交”。本文采用后者：系统不得自行开启提交，显式授权后才允许精确路径 commit；永不 push/PR。现有代码和 E2E 依赖默认 commit（`loop_controller.py:233-246`、`test_phase18_integration.py:145-146`、`run_phase18_e2e_basic.sh:211`），主代理需协调测试负责人同步修改默认断言、配置默认值和使用文档。若主代理最终解释为“任何情况下都禁止 commit”，只需删除 §6.3 的显式提交分支与 `--auto-commit`，其余设计不受影响。
2. **第八阶段定义**：parser/代码是“文档对照代码审查”，README 却写“发布评审”。本设计以代码的 D1–D6 + Spec/Standards 双轴复审为准；发布/部署不在本期自动执行，尤其不能自动 push/PR。
3. **`--project-full-lifecycle` 与 `--autonomous` 的组合**：本设计选择参数错误而不是嵌套两套循环；stage 6 直接复用 Handler 和任务队列。若主代理/产品坚持“生命周期内部运行 Ralph”，需要另行评审嵌套预算、lease、回退、run_id 和退出码，不能直接在 stage 6 实例化 Ralph。
4. **旧 `DefaultStageExecutor` 的去留**：它当前会把开发标记成功，不能作为生产实现。本设计保留为显式 legacy 测试选项；若主代理要求彻底删除，需要同步外部脚本兼容说明和 W9 等测试。
5. **Spec/Standards 缺失口径已按 PRD 冻结**：默认 `na_pending` + 退出 4，只有用户显式 N/A 批准才能 `passed_with_approved_na`。若产品希望“无 Spec 直接失败而非等待”，只需把缺输入的默认从 waiting 改为 failed/1，不影响 bundle/双调用/schema。
6. **Goal 与 TaskItem 的关联深度**：本设计只保存 `goal_id/goal_iteration_no`，不自动根据 TaskItem 完成改变 Goal 状态。若要求 Goal 自动达成，需要扩展 GoalVerifier 的证据读取契约，属于另一项变更，不能暗中把 Goal DAG 与任务 DAG 合并。
7. **宿主 gateway/HITL/命令强制能力**：Python 文件桥接当前只有 success/output，宿主能否回传结构化 questions、request_id、run_id，以及能否禁用 Agent 自由 shell，需要主代理与宿主集成方确认。在此之前使用 output JSON 协议和本进程命令门禁；外部 gateway 工具强制无法证明时，相关安全 AC 必须标记 BLOCKED，不能宣称无人值守安全闭环完成。
8. **并行文档产物**：工作区出现了其他代理新增的 `ENGINEERING_FUSION_PRD.md` 与 `ENGINEERING_FUSION_TEST_PLAN.md`。本文只读取并对齐其 REQ/码表，没有修改这两个文件；若它们后续调整退出码或 auto-commit 口径，主代理需重新核对本文 §5.2、§6.3、§8.2。
