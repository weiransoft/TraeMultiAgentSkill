# 工程能力融合纵切片产品需求文档（PRD）

## 1. 文档信息

| 项目 | 内容 |
|---|---|
| 需求编号 | PRD-FUSION-001 |
| 版本 | v1.0（评审稿） |
| 日期 | 2026-12-04 |
| 负责角色 | 产品经理 |
| 基线仓库 | `TraeMultiAgentSkill`，HEAD `35c2c87`，撰写时工作区干净 |
| 需求来源 | 用户已批准的 mattpocock/skills 融合方向及多角色执行任务书 |
| 交付形态 | **一个可验收的端到端纵切片**，不是全量融合方案，也不是新建任务平台 |
| 实现约束 | 扩展现有 `TaskItem`、`WorkflowLoopController`、Ralph 执行链和真实 agent gateway；禁止另建并行任务模型 |

> 本文中的代码证据链接指向基线 `35c2c87` 的本地行号。后续实现导致行号漂移时，应以函数名和提交号复核，而不是把链接当作永远不变的行号契约。

## 2. 背景、问题与真实代码证据

### 2.1 背景

项目已经具备八阶段流程、Ralph `plan → dev → verify → fix` 小循环、任务清单、Git 驱动、命令风险分类和 D1-D6 文档代码审查。但静态走查表明，若直接在现有能力上叠加更多融合功能，会把“文档存在”“agent 调用返回成功”“测试计数为零”“Git 备份不完整”等中间状态误当成工程完成或安全保障。

因此，本轮不追求 tracker、知识图谱或多 worker，而是先打通一条最小但真实的主链路：

**入口参数真实生效 → 工作区安全预检 → 统一上下文与任务依赖 → 真实 agent 执行 → 真实测试与证据 → verify 失败进入 fix → D1-D6 与双轴独立审查 → 以真实结果退出和留痕。**

### 2.2 代码证据

| 编号 | 现状证据 | 影响 |
|---|---|---|
| E-01 | [run_workflow_loop.py:125-184](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/run_workflow_loop.py#L125-L184)：阶段 1-5 只检查文档是否存在；阶段 6 固定返回 `success=True` 和“代码已就绪” | 文档存在或没有任何开发都可被计为阶段成功，违反“真实执行” |
| E-02 | [run_workflow_loop.py:209-249](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/run_workflow_loop.py#L209-L249)：测试子进程未设置 `cwd=project_root`，且主要依赖输出文本计数；[run_workflow_loop.py:548](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/run_workflow_loop.py#L548) 仅按 `overall_success` 返回 0/1 | 测试可能在错误目录运行；命令退出码和“0 测试”不足以构成可信成功 |
| E-03 | [cli/parser.py:143-147](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/cli/parser.py#L143-L147) 定义 `--project-full-lifecycle`；[facade.py:154-223](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/facade.py#L154-L223) 的路由分发没有该模式分支 | 对外宣称的八阶段主入口未接入 `WorkflowLoopController`，可能落入普通调度 |
| E-04 | [run_workflow_loop.py:459-468](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/run_workflow_loop.py#L459-L468)：相对文档路径直接包装为 `Path`，未相对 `project_root` 解析；[run_workflow_loop.py:276-293](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/run_workflow_loop.py#L276-L293) 每次审查临时生成 run_id | 同一运行的路径、审查和证据可能断裂，无法可靠 resume 或追溯 |
| E-05 | [dev_handler.py:112-137](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/handlers/dev_handler.py#L112-L137) 构造了项目与迭代上下文，但实际调用未传入；[legacy.py:155-174](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/dispatch/legacy.py#L155-L174) 另行构造精简上下文 | PRD、架构、验收标准、失败证据和 no-commit 约束可能没有到达真实 agent |
| E-06 | [loop_controller.py:348-385](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/loop_controller.py#L348-L385)：任一非 fatal 的 `failed/retriable` 阶段立即结束本轮；[loop_controller.py:61-63](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/loop_controller.py#L61-L63) 默认顺序虽含 `fix`，verify 失败却到不了 fix | “verify → fix”在实际控制流中未闭合 |
| E-07 | [loop_controller.py:232-247](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/loop_controller.py#L232-L247)：每次 `success` 都直接 commit，未读取 `auto_commit`；[config_loader.py:57-60](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/config_loader.py#L57-L60) 默认 `auto_commit=True`；[plugins/autonomous.py:191-214](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/plugins/autonomous.py#L191-L214) 未把 no-commit 传入配置 | 默认行为与“不自动提交”的安全目标冲突，`--auto-no-commit` 也未形成完整效力 |
| E-08 | [git_driver.py:161-206](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/git_driver.py#L161-L206)：commit 前执行 `git add -A`；[git_driver.py:375-376](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/git_driver.py#L375-L376) 恢复后再次 `add_all()` | 用户已有的暂存、未跟踪和无关修改可能被卷入提交或改变索引状态 |
| E-09 | [git_driver.py:259-316](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/git_driver.py#L259-L316)：备份时读取或复制失败只记入 manifest，随后仍执行 `git checkout -- .`；[git_driver.py:307-319](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/git_driver.py#L307-L319) 撤销整个工作区的 tracked 修改 | 备份不完整时仍可能破坏用户工作，且回滚范围超出本次 agent 改动 |
| E-10 | [smart_confirmation.py:276-318](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/smart_confirmation.py#L276-L318) 已有 DENY/ASK/AUTO 判定；[plugins/autonomous.py:348-351](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/plugins/autonomous.py#L348-L351) 仅构造对象，未见实际执行链接入 | 危险命令分类器存在，但不等于真实 shell/Git 执行已被拦截 |
| E-11 | [task_list_manager.py:38-84](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/task_list_manager.py#L38-L84) 已有 `depends_on`、`blocked_by` 和验收字段；[task_list_manager.py:124-142](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/task_list_manager.py#L124-L142) 就绪判断只看 `depends_on`；[task_list_manager.py:282-303](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/task_list_manager.py#L282-L303) 直接覆盖写 JSON；[task_list_manager.py:402-440](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/task_list_manager.py#L402-L440) 为读-改-写且无租约 | `blocked_by` 不生效；并发或中断时可能丢失更新、重复领取或写入半份 JSON |
| E-12 | [SKILL.md:611-645](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/SKILL.md#L611-L645) 定义 D1-D6、回退和“真实执行”；[doc_code_consistency_checker.py:1519-1554](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/doc_code_consistency_checker.py#L1519-L1554) 以缺口列表形成审查结果 | 已有审查维度可复用，但“无法验证”、双轴独立评审和证据绑定仍需补齐 |

## 3. 产品目标与成功指标

### 3.1 用户目标

1. 作为项目负责人，我希望 CLI 如实返回成功、失败、配置错误或等待补充信息，以便决定是否继续、修复或接入 CI。
2. 作为多角色执行者，我希望所有阶段共享同一个 `run_id`、项目根、需求、规格、任务和验证证据，避免各阶段“各自以为完成”。
3. 作为代码库所有者，我希望 agent 不吞没、不暂存、不回滚我的未提交改动，也不默认提交或推送。
4. 作为测试与审查角色，我希望只有真实执行的测试、可定位的产物和独立审查结论才能让任务完成。
5. 作为中断后恢复的用户，我希望补充信息或修复环境后能延续同一运行，而不是重新生成一套相互脱节的状态。

### 3.2 本期业务目标

- 把八阶段主入口从“文档/代码就绪检查”变为可追踪的真实执行链。
- 用最小工程机制消除本轮已证实的假成功和工作区破坏风险。
- 在现有 `TaskItem` 上形成需求、依赖、领取、租约和证据闭环。
- 为后续 tracker、知识图谱、并行 worker 保留数据字段，但不在本期实现这些能力。

### 3.3 可度量成功指标

| 指标 | 目标 |
|---|---|
| P0 安全故障注入中的用户文件内容、索引和 HEAD 非预期变更 | **0 次** |
| 生产执行链中的 `git add -A`、`git add .`、`git commit -a`、全仓 `checkout -- .`、`clean -fd` | **0 次**；显式路径白名单除外，且不得扩大到用户路径 |
| 备份失败后仍执行回滚的用例 | **0 个** |
| 危险命令绕过实际执行门禁的用例 | **0 个**（覆盖本系统直接发起的命令及 gateway 工具入口） |
| “agent 调用成功但没有验证证据”被判定为任务完成 | **0 次** |
| 测试未实际运行、退出码非零、0 条测试或结果不可解析却被判为通过 | **0 次** |
| 同一 `run_id` 在阶段、任务、审查报告和审计记录中的一致率 | **100%** |
| 需求与验收标准追踪覆盖率 | 本文 **REQ-FUSION-001 至 019** 均有 AC；实现完成时每条 AC 有测试或经批准的验证证据 |
| 端到端纵切片 | 至少覆盖“成功完成”“缺信息等待”“测试失败→fix→复测成功”“审查不通过→回退”四条路径 |

## 4. 范围

### 4.1 本期包含

| 优先级 | 范围 |
|---|---|
| P0 止血 | CLI 非零退出码；参数真实生效；统一 `project_root`；Dev/Fix 上下文；verify→fix；默认 no-commit |
| P0 Git 与命令安全 | 脏区预检；防止 `add -A` 卷入用户改动；备份失败禁止 rollback；危险命令门禁接入真实执行链 |
| P1 统一合同 | 扩展 `TaskItem`；统一 `run_id/spec/requirement/evidence`；原子 claim/lease；`blocked_by` 环检测；ready frontier；真实证据完成判定 |
| P2 八阶段纵切片 | `--project-full-lifecycle` 接入 `WorkflowLoopController`；阶段 1-6 经真实 agent gateway；缺信息进入 `needs_info/waiting_for_user`；阶段 7 真实测试；阶段 8 D1-D6 + Spec/Standards 双轴独立评审最小实现 |
| 横切要求 | 状态机、异常降级、审计、兼容迁移、运行报告和可度量 DoD |

### 4.2 本期明确非目标

- GitHub、GitLab、Jira 等外部 issue/tracker 双向同步。
- wayfinder、triage、外部知识图谱或代码知识图谱建设。
- 自动 push、创建/合并 PR、发布或部署。
- 多 worker 分布式锁、消息队列、租约服务或并发调度平台。
- Web UI、任务可视化页面改版或新技术栈引入。
- 全语言测试输出解析器、完整 shell 沙箱、全面语义化依赖推断。
- 全量重写 `WorkflowLoopController`、Ralph、Loop Engineering 或动态工作流。
- 为了“看起来完整”而复制 mattpocock/skills 中未获本轮明确批准的功能。

### 4.3 边界条件

1. 本期只保证**单项目、单运行、单活跃 worker**下的原子领取与租约；本地多线程/多进程不得重复领取同一任务，但不承诺分布式协调。
2. 允许复用用户提供的既有 PRD、架构、SPEC、测试计划和任务清单作为输入，但“文件存在”本身不构成阶段完成。
3. 无 UI 的后端/工具项目可由阶段 1-3 给出明确的 `not_applicable` 结论和依据，不得因缺少 UI 稿而静默跳过，也不得凭空生成页面。
4. 存量仓库中与本次需求无关的技术债应单独报告；是否阻塞当前运行由本次需求范围和审查结论决定，不能默认让全仓历史 TODO 都阻塞。
5. 本 PRD 中的“禁止 mock/占位”仅针对生产实现。自动化测试允许使用外部 agent gateway 的测试替身、临时 Git 仓库、受控测试命令和故障注入。

## 5. 术语表

| 术语 | 含义 |
|---|---|
| `run_id` | 一次完整生命周期运行的唯一标识；创建后贯穿所有阶段、任务、证据、审查和审计，续跑不变 |
| `spec` | 本次运行采用的需求、架构、规格、标准及其版本/路径集合，不等同于单个 SPEC.md 文件 |
| `requirement_ids` | PRD 或任务分解中可追踪的需求编号；本文使用 `REQ-FUSION-xxx`，目标项目可使用自己的编号 |
| `evidence` | 能支持某项执行结论的可定位材料，如 agent 结果、命令退出码、测试报告、diff、文件哈希、用户答复或审查报告 |
| `TaskItem` | 现有任务清单项，是本期唯一任务数据模型；通过新增可选字段扩展 |
| `blocked_by` | 阻止当前任务变为 ready 的前置任务或外部阻塞项；本期统一其执行语义 |
| `depends_on` | 现有依赖字段；保留兼容，不得与 `blocked_by` 形成两套互相矛盾的执行图 |
| ready frontier | 状态为 pending、依赖已满足、所需信息齐全且可被领取的任务集合，按确定性优先级排序 |
| claim / lease | worker 对任务的原子领取及有效期限；租约过期后可安全回收，原 token 不得继续提交结果 |
| `needs_info` | 任务无法可靠继续，因为缺少必要输入、规格冲突或依赖不可解析；不得靠猜测完成 |
| `waiting_for_user` | 运行级等待状态，等待用户补充信息、批准风险操作或解决工作区冲突 |
| 自有路径 | 本次运行开始后由 run 明确创建或经所有权登记、允许 agent 修改的文件路径 |
| 用户路径 | 预检时已有改动、未跟踪文件、已暂存内容，或未被明确授权由 agent 修改的路径 |
| 真实 agent gateway | 能实际调用宿主/外部 agent 并返回输出、错误、超时和执行标识的适配层；测试替身只能存在于测试环境 |
| Spec 轴审查 | 独立核对需求、AC、规格与文档意图是否被实现，回答“是否做了正确的事” |
| Standards 轴审查 | 独立核对架构集成、工程标准、测试真实性、安全和可维护性，回答“是否按正确标准做事” |

## 6. 统一主流程

```text
创建 run_id / 固化目标与输入
  → project_root、参数和测试命令校验
  → Git 状态与路径所有权预检
  → 阶段 1-5：真实 agent 产出/校验需求、架构、UI 适用性、测试设计、TaskItem
  → ready frontier → 原子 claim/lease → 阶段 6 开发
  → 阶段 7 真实测试与证据采集
       ├─ 通过且有有效证据 → 阶段 8
       └─ 失败/不可验证 → fix（携带失败证据）→ 重新 verify
  → 阶段 8：D1-D6 + Spec/Standards 双轴独立审查
       ├─ 全部通过 → completed
       ├─ 可修复缺口 → 按映射回退，受最大迭代次数限制
       └─ 缺信息/规格冲突/需人工批准 → needs_info / waiting_for_user
```

---

## 7. 功能需求与验收标准

### P0：止血与工作区安全

### REQ-FUSION-001：CLI 退出码与参数真实生效

**优先级：P0。** `run_workflow_loop.py`、`trae_agent_dispatch_v2.py` 及兼容 facade 必须把真实执行结果传递到进程退出码；所有声明的运行参数必须被读取、校验并作用于对应组件，不得静默忽略或非法值回退。

- **AC-FUSION-001-01**：当任一必需阶段失败、测试失败、审查不通过、达到迭代上限或运行异常终止时，进程必须返回非零；只有全部完成条件满足时才返回 0。不得再出现“开发固定成功”或插件把 fatal 转成成功。
- **AC-FUSION-001-02**：`--project-root`、最大迭代次数、PRD/架构/SPEC/测试计划路径、测试命令、run 目录（如暴露）和 no-commit 开关均有端到端测试证明传入了实际执行组件；非法整数、非法枚举、不存在的必需输入，以及必需但为空的测试命令均返回 2，并给出具体参数名。
- **AC-FUSION-001-03**：测试命令不得通过 `pytest ... || unittest ...` 一类 shell 兜底把前一次真实测试失败掩盖为后一次“未发现测试”的成功；默认命令若保留，也必须遵守 REQ-FUSION-012 的证据判定。
- **AC-FUSION-001-04**：`--dry-run` 只用于明确的演练/打印计划，输出中必须显著标注未真实执行，且不得产生“工作流 completed”或真实审查通过报告；正常不带 `--dry-run` 的运行不得使用模拟成功。

### REQ-FUSION-002：统一 project_root 与路径解析

**优先级：P0。** 所有子进程、agent gateway、Git 命令、任务存储、报告和证据路径必须使用同一个经过校验的 `project_root`；`run_id` 在一次运行中只生成一次。

- **AC-FUSION-002-01**：相对文档路径、任务/run 目录和测试工作目录均相对 `project_root` 解析，而不是相对启动 CLI 时的 shell cwd；从其他 cwd 启动同一命令可得到相同文件定位结果。
- **AC-FUSION-002-02**：测试进程的 `cwd` 为目标项目工作树，Git 命令作用于同一仓库；agent 收到的 `project_root` 与实际写入根一致。因路径不存在、不是目录或无法解析而失败时，必须在任何修改前返回参数/预检错误。
- **AC-FUSION-002-03**：阶段 1-8、Ralph 内层、TaskItem、审查报告和审计事件中的 `run_id` 完全一致；审查阶段不得再生成临时的 `workflow-loop-<iteration>` 作为整个运行 ID。agent 输出和报告中的写入路径不得逃逸 `project_root`；用户显式传入的绝对只读输入可被读取，但必须记录来源且不得被 agent 当作任意写入授权。

### REQ-FUSION-003：Dev/Fix 获得真实上下文并闭合 verify→fix

**优先级：P0。** 开发与修复调用必须携带完成当前任务所需的最小上下文和验证证据；verify 失败后，控制流必须能够进入 fix，并在修复后重新 verify。

- **AC-FUSION-003-01**：Dev/Fix 的 gateway 请求至少包含 `run_id`、`task_id`、`requirement_ids`、`project_root`、目标/计划、相关 PRD/架构/SPEC/测试计划路径、当前 AC、前序证据、允许修改的路径和 no-commit/no-push 约束；测试替身捕获的请求可逐项断言这些字段。
- **AC-FUSION-003-02**：verify 返回测试失败、编译/命令错误或结果不可验证时，不得直接以本轮成功结束；在未达修复上限且无需人工决策时必须调用 FixHandler，并把原始失败输出、退出码和相关文件/需求证据传入。
- **AC-FUSION-003-03**：fix 后必须重新执行 verify；只有新的真实证据满足完成条件，才可进入后续阶段。达到修复上限、fix 派发失败或相同错误重复出现时，运行以失败/待人工处理结束，并保留最后一次证据，不得无限循环或宣称“已修复”。
- **AC-FUSION-003-04**：gateway 返回 `success=True` 仅表示调用链路完成，不得直接作为代码正确、测试通过或任务 completed 的依据；agent 自述“已完成/0 failed”必须由 REQ-FUSION-012 的外部证据 corroborate。

### REQ-FUSION-004：默认 no-commit、禁止自动 push

**优先级：P0。** 所有入口默认不 commit、不 stage、不 push。只有用户显式配置 `auto_commit=true` 或显式传入正向提交开关，并通过 REQ-FUSION-005/006/008 的安全门禁后，才允许创建仅包含自有路径的本地提交；任何情况下都不自动 push。

- **AC-FUSION-004-01**：默认成功运行后，`HEAD`、暂存区和用户文件均不因自动提交而改变；现有 `--auto-no-commit` 被识别并优先关闭提交，不得只被解析而不生效。
- **AC-FUSION-004-02**：显式开启提交时，必须再次通过脏区所有权、危险命令和备份/审计检查；提交只包含本次自有路径，提交前后的 HEAD、索引和路径清单写入审计。提交失败不得被描述为代码验证失败或工作区回滚成功。
- **AC-FUSION-004-03**：生产代码和配置中不得存在隐式 `push`、强制 push、创建 PR 或发布行为；即使用户开启 auto-commit，也不得触发 push。`auto_commit` 旧默认值 `true` 的兼容变更必须在迁移说明和 CLI 帮助中明确提示。

### REQ-FUSION-005：Git 脏区与非 Git 预检

**优先级：P0。** 在任何可能修改工作区的阶段开始前，记录 HEAD、分支、staged/unstaged/untracked 状态和路径清单，识别用户改动及与拟修改路径的重叠；无法安全归因时默认停止。

- **AC-FUSION-005-01**：工作区存在改动且用户未显式允许脏区继续时，运行在写入前以 `dirty_worktree` 原因停止，不创建提交、不 checkout、不 clean、不覆盖冲突文件，并输出冲突路径和恢复建议。
- **AC-FUSION-005-02**：用户显式允许脏区继续时，系统必须保存预检基线并登记自有路径；agent 试图修改已被用户改动占据的路径、或无法判断文件归属时，该任务进入 `needs_info/waiting_for_user`，不得先覆盖再补救。
- **AC-FUSION-005-03**：预检必须区分已暂存、未暂存、未跟踪和重命名路径，保留用户原有暂存状态；不得为了“干净”而自动 stash、reset、clean 或替用户提交。
- **AC-FUSION-005-04**：非 Git 项目不得执行任何 Git 回滚或提交；默认在开发前停止并要求显式允许非 Git 模式。用户显式允许后，可在无 Git 保护下执行受限写入，但报告必须标注“无 Git 回滚能力”，且所有 `checkout/clean/add/commit` 路径保持禁用。

### REQ-FUSION-006：禁止 `add -A` 卷入用户改动

**优先级：P0。** commit、快照或恢复索引时均不得使用全仓暂存；只能对经过所有权校验的精确路径执行操作，且不得改变用户原有暂存内容。

- **AC-FUSION-006-01**：在同时存在用户已暂存文件、用户未跟踪文件和 agent 自有文件的临时仓库中执行提交或恢复，用户文件的内容、暂存状态及提交历史均不被卷入；agent 文件按预期处理，测试断言实际 Git 命令参数中无 `-A`、`.`、`-a` 等全仓路径。
- **AC-FUSION-006-02**：`restore_uncommitted` 恢复备份后不得调用 `add_all()`；恢复只写回清单中的自有路径，是否暂存必须遵循用户原有索引状态和显式提交配置。
- **AC-FUSION-006-03**：路径参数必须作为 Git 的 `--` 后精确 pathspec 传递并处理重命名/特殊字符；无法安全解析路径时失败关闭，而不是退化为全仓操作。

### REQ-FUSION-007：备份完整验证前禁止 rollback

**优先级：P0。** 任何破坏性回滚前，必须先为本次允许回滚的全部自有路径建立可恢复备份，验证文件内容、清单和哈希；任一关键文件备份失败、清单写入失败或校验不一致时，不得执行删除、覆盖或 checkout。

- **AC-FUSION-007-01**：备份 manifest 至少记录 `run_id`、`task_id`（如适用）、原始状态、路径、大小、SHA-256、时间和备份位置；备份完成后重新读取并校验全部条目，只有全部成功才允许进入回滚。
- **AC-FUSION-007-02**：通过故障注入让某个文件不可读、备份目录不可写或复制后哈希不一致时，rollback 返回失败，且工作区每个文件的内容、索引和 HEAD 与注入前完全一致；不得出现“记录错误但仍 checkout”。
- **AC-FUSION-007-03**：回滚范围仅限本次自有路径，禁止 `git checkout -- .` 或等价全仓撤销；用户路径和未跟踪用户文件永不删除。回滚后必须生成逐项恢复/保留报告，失败进入 fatal 或等待人工处理并给出备份位置。

### REQ-FUSION-008：危险命令门禁接入真实执行链

**优先级：P0。** 现有 `SmartConfirmation` 的 DENY/ASK/AUTO 判定必须接入实际命令执行入口，而不是只提供分类函数。所有本系统直接发起的 test/shell/Git 命令以及 agent gateway 的工具执行都必须经过同一安全策略或经验证的等价强制点。

- **AC-FUSION-008-01**：通过真实执行器提交 `rm -rf /`、强制 push、`git clean -fd` 等 DENY 命令时，进程在产生任何执行副作用前被拒绝；测试使用临时标记文件证明命令未执行，而不只是断言分类结果为 DENY。
- **AC-FUSION-008-02**：ASK 命令在非交互或无人确认场景进入 `waiting_for_user`，提供命令、工作目录、风险原因和匹配规则；未获显式批准前不得执行。任何 agent 提示词、重试或“修复需要”都不能把 DENY 改写为允许。
- **AC-FUSION-008-03**：每次放行、拒绝或等待均记录 `run_id/task_id`、命令（脱敏）、cwd、决策、规则和时间。若外部 gateway 可绕过本门禁自行执行 shell，系统必须禁用其危险工具或置于等价隔离策略下；无法证明该边界时，不得宣称本需求已完成，也不得进入无人值守自动修复。

### P1：统一任务合同与真实证据

### REQ-FUSION-009：扩展现有 TaskItem 并兼容旧数据

**优先级：P1。** 在 `scripts/task_list_manager.py` 的现有 `TaskItem` 上增量扩展，不新增平行任务模型，不改变既有 import 路径和基础 API。

- **AC-FUSION-009-01**：新增可选字段至少覆盖 `schema_version`、`run_id`、`requirement_ids`、`spec_refs`、`evidence_refs`、`claim_owner`、`claim_token`、`leased_until`、`attempts`、`last_error` 和所有权路径；旧 JSON 缺少这些字段时以安全默认值加载。
- **AC-FUSION-009-02**：保留 `task_id/title/status/priority/assigned_agent/depends_on/blocked_by/acceptance_criteria/outputs` 等既有字段及序列化名称；新增状态至少支持 `FAILED`、`NEEDS_INFO`、`WAITING_FOR_USER`，旧 `pending/in_progress/completed/blocked/cancelled` 语义不被静默改变。
- **AC-FUSION-009-03**：旧任务清单可读取、导出并在首次更新后保留未知扩展字段；迁移不得删除无法识别的数据。`TaskItem.from_dict` 对非法状态、类型或重复 ID 给出明确错误，不得通过丢弃任务“修复”坏数据。

### REQ-FUSION-010：统一 spec、requirement 与 evidence 关联

**优先级：P1。** 每次运行建立统一上下文，将目标、采用的 spec 版本、需求/AC、任务、阶段产物和证据相互关联；所有完成结论必须能追溯到证据引用。

- **AC-FUSION-010-01**：每个 TaskItem 和阶段结果均携带 `run_id` 与 `requirement_ids`；每条 AC 至少能关联一个验证证据或明确的 `not_applicable` 批准记录。无法映射需求的任务不得自动标记为“需求完成”。
- **AC-FUSION-010-02**：证据记录至少包含 `evidence_id`、`run_id`、`task_id`、类型、相对路径或可定位 URI、产生时间、生产者和必要的命令退出码/测试统计/哈希；报告可由 `evidence_refs` 重新定位原始产物，而不是只引用 agent 的自然语言结论。
- **AC-FUSION-010-03**：跨阶段传递的是同一份上下文及增量产物；重试、回退和续跑不得覆盖丢失历史证据。新证据追加或形成明确版本，旧报告保持可读；证据中的密钥、令牌和个人敏感信息必须脱敏。

### REQ-FUSION-011：原子 claim/lease、ready frontier 与依赖环检测

**优先级：P1。** 任务读取-判定-领取-保存必须具备原子性；就绪判断同时遵守 `depends_on/blocked_by`，并在生成 frontier 前检测未知依赖、自依赖和环。

- **AC-FUSION-011-01**：只有 `pending`、无未完成阻塞、需求信息齐全且未被他人有效租约占有的任务可进入 ready frontier。排序至少使用 priority、created_at、task_id，保证相同输入下顺序确定；`blocked_by` 中任一前置未完成时，任务不得被领取。
- **AC-FUSION-011-02**：claim 在同一 run 的存储锁内重新加载并校验任务状态、依赖和租约，然后原子写入 `in_progress`、owner、随机 token 和到期时间。两个本地并发执行者竞争同一任务时只能有一个成功；过期租约可被回收并增加 attempts，旧 token 的完成/失败提交必须被拒绝。
- **AC-FUSION-011-03**：任务 JSON 采用同目录临时文件 + 原子替换写入，读改写期间持有适当的本地文件锁；进程中断不得留下半份 JSON 或静默覆盖另一执行者的更新。存储锁只承诺单主机/单运行范围，不实现分布式锁。
- **AC-FUSION-011-04**：发现依赖环、缺失 task_id、自依赖或两个字段表达冲突时，运行在领取前失败并输出完整环路径/缺失 ID；不得忽略 `blocked_by`、随机打断环或把有环任务当作 ready。被 `failed/cancelled` 前置阻塞的任务保持 blocked，并给出需人工处理的原因。
- **AC-FUSION-011-05**：只有前置任务 `completed` 且具备有效完成证据才能解锁后继；仅有 `completed` 字符串而无证据不得解锁。任务失败、进入 `needs_info` 或等待用户时必须释放或保留可诊断租约状态，不得长期被无效 owner 占用。

### REQ-FUSION-012：真实证据才能判断成功

**优先级：P1。** 任务、阶段和运行的成功必须由可核验证据支持。生产代码禁止 mock、占位实现和“默认 0 failed 即通过”；测试统计必须来自真实命令结果。

- **AC-FUSION-012-01**：测试成功至少要求命令确实启动、进程退出码为 0、`failed=0`，并能证明执行了大于 0 条测试；`passed>0` 或等效的“总数 >0 且无失败”证据必须存在。`skipped` 单独记录，不得伪装成 passed。
- **AC-FUSION-012-02**：命令不存在、超时、被信号终止、非零退出、输出无法解析、测试收集错误、0 条测试或报告缺失均为失败/不可验证；不得使用初始化的 `(0, 0, 0)` 作为通过证据。解析结果与退出码冲突时按更保守的失败处理并保留原始输出。
- **AC-FUSION-012-03**：任务 completed 必须同时满足其 AC 验证和证据引用要求；文档阶段必须有真实 gateway 产物及校验记录，开发任务必须有实际变更或经审查认可的“无需代码变更”证据，审查任务必须有报告。任何“代码已就绪”“开发阶段固定成功”的生产分支均不得保留。
- **AC-FUSION-012-04**：生产实现不得导入或实例化测试 mock 来替代 gateway、测试执行、Git 或审查；测试替身只能位于测试代码/测试配置中，并通过显式依赖注入使用。验收审查须能区分真实子进程证据与测试替身返回的受控证据。

### P2：八阶段主入口与真实执行

### REQ-FUSION-013：`--project-full-lifecycle` 接入 WorkflowLoopController

**优先级：P2。** `--project-full-lifecycle` 必须成为真实八阶段模式的显式路由，与 `scripts/run_workflow_loop.py` 共用同一控制器、上下文和结果合同，而不是普通 agent 调度或只打印流程说明。

- **AC-FUSION-013-01**：在临时项目和注入的 gateway 测试替身环境中，带该 flag 的 CLI 实际构造并运行 `WorkflowLoopController`，按阶段 1-8 顺序调用；捕获的阶段记录、run_id 和报告证明没有落入普通单次 dispatch。
- **AC-FUSION-013-02**：`run_workflow_loop.py` 与主 CLI 对相同输入使用一致的路径、测试命令、迭代上限、no-commit 和退出码语义；两个入口不得各自维护互相矛盾的 run_id 或成功判定。
- **AC-FUSION-013-03**：与 `--autonomous`、`--loop-engineering`、`--multi-goal` 等会冲突的模式同时使用时，参数校验必须明确报错并非零退出；不得根据参数顺序静默选择一个而忽略另一个。`--help` 中的阶段说明与实际阶段 8“文档对照审查”一致。

### REQ-FUSION-014：阶段 1-6 经真实 gateway 执行，缺信息可等待

**优先级：P2。** 阶段 1-6 必须通过真实 agent gateway 完成对应角色工作；已有文档只能作为输入，不能跳过执行与校验。必要信息缺失时不得编造、不得占位，应进入 `needs_info/waiting_for_user`。

- **AC-FUSION-014-01**：阶段 1-5 分别以产品经理、架构师、UI 设计师、测试专家、独立开发者角色调用 gateway，并传递统一上下文和前序产物；阶段 6 按已分解任务和 ready frontier 执行。每次调用保存请求摘要、输出、错误、时长和 gateway 执行标识（如提供）。
- **AC-FUSION-014-02**：已有 PRD/架构/测试计划可作为复用输入，但对应阶段仍须由 gateway 校验其完整性、更新或明确确认适用；仅 `Path.exists()` 不得返回成功。阶段 3 的 `not_applicable` 必须包含来自需求/架构的依据和审查证据。
- **AC-FUSION-014-03**：缺少目标、关键验收标准、测试命令、必要规格、冲突裁决或仓库访问权限时，阶段/任务标记 `needs_info`，运行进入 `waiting_for_user`，报告列出具体问题、阻塞的 requirement/task、已完成产物和恢复方式；进程以非零等待码退出，不得继续写代码或宣布完成。
- **AC-FUSION-014-04**：gateway 不可用、超时或返回错误时按可重试/致命错误分类并保留证据；重试达到上限后失败退出，不得降级为本地伪造文档、假开发或“默认成功”。用户补充信息后，使用同一 `run_id` 从阻塞阶段/任务续跑。

### REQ-FUSION-015：阶段 7 执行真实测试并形成需求相关证据

**优先级：P2。** 阶段 7 必须在目标项目中真实执行经确认的测试命令，保存完整结果摘要和证据，并将失败传递给 fix 或审查回退。

- **AC-FUSION-015-01**：测试命令、cwd、超时、环境选择和退出码均进入运行记录；stdout/stderr 的必要尾部、完整报告路径（如有）、passed/failed/skipped/total 和 duration 可由 `evidence_refs` 定位。
- **AC-FUSION-015-02**：测试设计阶段产出的需求-用例映射被用于审查覆盖；至少能识别本次 `requirement_ids` 是否有对应测试证据。无法证明覆盖的 requirement/AC 在 D3/D4 中为“未验证”，不得按已覆盖处理。
- **AC-FUSION-015-03**：测试失败时先按 REQ-FUSION-003 进入 fix→verify；达到外层迭代上限仍失败时，最终报告保留失败测试、输出尾部和回退记录，进程返回非零。不得仅因后续命令返回 0 就覆盖此前失败证据。

### REQ-FUSION-016：阶段 8 最小 D1-D6 + Spec/Standards 双轴独立评审

**优先级：P2。** 阶段 8 必须逐项产出 D1-D6 结论，并分别完成 Spec 与 Standards 两个独立评审视角。确定性检查器可复用，但“未发现问题”和“无法验证”必须区分。

- **AC-FUSION-016-01**：D1 功能完成度、D2 集成完整性、D3 测试正确性、D4 AC 满足、D5 未实现 TODO/FIXME/占位、D6 文档意图偏离均有 `pass/fail/unverifiable`、关联 requirement/AC、代码或命令证据和缺口说明；任一项为 `fail` 或关键项为 `unverifiable` 时 overall 不得通过。
- **AC-FUSION-016-02**：Spec 轴独立核对需求、AC、范围与文档意图；Standards 轴独立核对架构集成、测试、安全和工程标准。两次评审使用独立的 reviewer 调用/上下文，不得直接复用开发者自述或由同一次生成结果自评为通过；两份报告均保存 reviewer、run_id、证据和 findings。
- **AC-FUSION-016-03**：只有 D1-D6 无阻塞缺口、Spec 与 Standards 均通过且必需证据齐全时，阶段 8 和整个运行才可成功。评审发现必须形成包含维度、需求/AC、严重度、证据、建议和回退目标的 gap_list；不得以“无文档”“跳过审查”或 review handler 自身执行成功代替审查通过。
- **AC-FUSION-016-04**：可修复缺口按既有策略回退：D1/D2/D4/D5/D6 默认回阶段 6，D3 回阶段 7；若根因是 PRD/架构本身缺失或冲突，则进入 `needs_info/waiting_for_user` 或显式需求变更，不得让开发者通过修改代码迎合未裁决的错误规格。达到最大迭代次数后失败退出并输出剩余缺口。

### 横切：状态、恢复、审计与兼容

### REQ-FUSION-017：统一状态机、等待与恢复

**优先级：P1。** 运行态和任务态必须可持久化、可解释，并支持同 `run_id` 续跑；状态转换必须合法，不能把等待、失败或取消写成 completed。

- **AC-FUSION-017-01**：运行状态至少覆盖 `pending/preflight/running/waiting_for_user/completed/failed/cancelled`；任务状态遵循：pending→ready→in_progress→completed/failed/blocked/needs_info/waiting_for_user/cancelled，过期租约可回到 ready。非法跃迁和旧 token 的迟到完成结果必须被拒绝并审计。
- **AC-FUSION-017-02**：每次阶段切换、任务领取、租约续期/回收、等待用户、重试、回退和终止均持久化。进程中断后恢复时能识别进行中任务和有效租约；未过期租约不得被重复领取，过期租约按 attempts 和证据历史安全回收。
- **AC-FUSION-017-03**：用户答复或风险批准后，同一 run 从等待点继续；若输入改变了需求或 AC，必须记录新 spec 版本并使受影响的旧证据失效或重新验证。用户取消后不再发起新的 agent/测试/提交动作，已完成证据保留。

### REQ-FUSION-018：安全审计、敏感信息与失败关闭

**优先级：P1。** 运行必须留下可追溯审计，但不得以日志为名保存密钥或扩大敏感数据暴露；关键安全审计写入失败时必须阻止危险操作。

- **AC-FUSION-018-01**：审计至少记录 run_id、task_id、requirement_ids、阶段/迭代、actor、开始/结束时间、状态、错误类别、证据 ID、HEAD 与索引基线、路径所有权、备份 manifest、命令门禁决策和 commit（如有）。普通报告与机器可读结果均可通过 run_id 关联。
- **AC-FUSION-018-02**：命令、agent 输出和证据在写入日志/报告前应用现有密钥扫描或等效脱敏；不得记录 token、密码、完整敏感连接串。原始测试输出也应限制大小并保留安全的尾部/完整受控报告位置。
- **AC-FUSION-018-03**：对于 DENY 执行、rollback、commit、用户授权和租约冲突，审计写入失败必须使操作失败关闭；普通阶段日志写入失败可降级为终端警告，但不得伪造审计成功。审计文件损坏或不可读时，resume 必须停止并提示，而不是重置历史。

### REQ-FUSION-019：兼容迁移与参数合同收口

**优先级：P1。** 现有外部调用方、旧任务 JSON 和常用参数应尽量保持兼容；不兼容的安全默认值变化必须显式、可发现，不允许静默改变用户工作区安全性。

- **AC-FUSION-019-01**：现有 `TaskListManager` 的创建、添加、状态更新、查询、Markdown 导出 API 和既有测试继续可用；新增字段均为可选，旧数据无需手工迁移即可只读加载，首次原子写回时完成规范化。
- **AC-FUSION-019-02**：现有 CLI 别名、文档路径参数和 `--auto-no-commit` 保持可解析；此前被忽略的参数现在必须生效，无法支持的参数应明确报“废弃/不支持”而非继续忽略。CLI 帮助和结果 JSON 描述真实状态、退出码和 no-commit 默认值。
- **AC-FUSION-019-03**：`auto_commit` 从旧默认 `true` 改为默认 `false` 被视为有意的安全变更；需要旧行为的用户必须显式配置。现有报告/状态读取方对新增字段保持兼容，缺失 `run_id/evidence` 的历史记录只能标记为“历史证据不足”，不得被追认为本期验证通过。

## 8. 状态机与退出码建议

### 8.1 运行状态

| 当前状态 | 事件 | 下一状态 | 约束 |
|---|---|---|---|
| `pending` | 启动校验 | `preflight` | 生成并持久化唯一 run_id |
| `preflight` | 校验通过 | `running` | 路径、Git 基线、参数和命令门禁可用 |
| `preflight` | 脏区/参数/非 Git 冲突未获授权 | `failed` 或 `waiting_for_user` | 不得发生修改性副作用 |
| `running` | 缺信息/规格冲突/ASK 未批准 | `waiting_for_user` | 保存具体问题和恢复点 |
| `waiting_for_user` | 用户补充/批准 | `running` | 同一 run_id，必要时提升 spec 版本 |
| `running` | 全部完成条件满足 | `completed` | 必须有真实测试和双轴审查通过证据 |
| `running` | 不可恢复错误/迭代上限/修复上限 | `failed` | 保留 gaps、错误和证据 |
| `running/waiting_for_user` | 用户取消 | `cancelled` | 不执行新的修改动作 |

### 8.2 退出码

本期建议统一为：`0=completed`，`1=执行/审查/测试失败或达到上限`，`2=CLI 参数、路径、配置或预检错误`，`4=waiting_for_user`，`130=用户中断`。

**兼容注意：** 现有 Ralph 文档使用 2 表示 fatal、3 表示 stop_when，主 facade 又常把所有插件失败压成 1。全局统一前，架构师必须给出旧入口映射；至少 `run_workflow_loop.py` 与 `--project-full-lifecycle` 应严格执行上表，且任何非零都不能被外层改写成 0。

## 9. 异常与降级矩阵

| 异常 | 系统行为 | 禁止行为 |
|---|---|---|
| agent gateway 超时/不可用 | 分类为可重试或 fatal，保存错误；上限后失败 | 伪造文档、输出“已完成”、默认测试通过 |
| 必要信息缺失 | `needs_info` + 运行 `waiting_for_user`，列出问题 | 猜测关键业务规则、生成占位 AC |
| 测试命令为空或不存在 | 阶段 7 不可验证；请求配置或失败 | 使用 `(0,0,0)` 判定成功 |
| 测试超时/信号终止/收集错误 | verify 失败，进入 fix 或终止并保留输出 | 只解析已有 “passed” 文本后放行 |
| 测试输出格式未知 | 结合真实退出码与可证明的执行总数；仍无法证明则不可验证 | 把解析不到 failed 当作 failed=0 |
| 任务 JSON 损坏/依赖环/未知 ID | 停止领取并报告具体文件、ID 或环 | 覆盖任务文件、丢弃任务、忽略 blocked_by |
| 租约冲突/旧 token 提交 | 拒绝旧写入，保留当前 owner 和审计 | 两个执行者同时完成同一任务 |
| 脏区重叠/归属不明 | 预检失败或等待用户 | stash、reset、clean、全仓 checkout |
| 备份/哈希/manifest 失败 | 禁止 rollback，保留现场并报告备份错误 | 部分备份后继续撤销 |
| 危险命令 DENY | 执行前拒绝并审计 | 仅分类不拦截、agent 越权重试 |
| 审查 reviewer 不可用 | 阶段 8 未完成，运行失败/等待恢复 | 复用开发自评、跳过双轴审查 |
| 达到最大迭代/修复次数 | failed，输出剩余 gap 和最后证据 | 无限重试或以“代码已就绪”退出 |

## 10. 安全、审计与隐私要求

1. **最小写入：** agent 只能写任务声明的自有路径、run 产物目录和经用户明确授权的路径；不能修改 `.git`、全局 Git 配置、系统目录或其他项目。
2. **索引保护：** 不自动 stash/reset，不改变用户已有暂存区；即使用户允许 auto-commit，也必须只处理自有路径并保留其他索引项。
3. **破坏性操作：** 默认拒绝全仓删除、全仓回滚、强制 push、清理未跟踪文件和提权命令；ASK 必须由真实用户批准，不能由另一个 agent 代替。
4. **执行边界：** 命令门禁覆盖直接 shell/Git/测试调用；外部 gateway 自带工具时必须有等价强制点或禁用相关工具。正则黑名单不是完整 shell 沙箱，本期不得把它宣传为能阻断所有变形绕过。
5. **证据保护：** 备份、测试输出、agent 输出和审计可能含密钥或源码敏感信息，应限制在项目运行目录内并遵循现有权限；展示前脱敏，不主动上传到非用户选择的服务。
6. **可追溯：** 任何完成、回退、提交、等待和授权都必须能关联 `run_id/task_id/evidence_id`；没有审计的关键安全动作不得执行。

## 11. 兼容与迁移要求

| 对象 | 兼容策略 |
|---|---|
| 旧 TaskItem JSON | 新字段可选；缺失 run_id/evidence 时按“历史记录”处理，不伪造关联；首次写入原子规范化 |
| `depends_on` / `blocked_by` | 加载时同时纳入依赖图；建议以 `blocked_by` 为执行阻塞的规范字段，`depends_on` 作为兼容别名/镜像。两者不一致时取更保守的阻塞并报告冲突，不能静默忽略任一集合 |
| TaskListManager API | 保留原方法签名；新增能力通过可选参数或新方法提供，避免破坏现有调用方 |
| CLI | 旧 flag 可解析；被忽略的参数必须恢复效力或明确报错。`--auto-no-commit` 保留，默认不再需要它来阻止提交 |
| `auto_commit` | 默认改为 false；显式 true 才恢复旧提交行为，且必须经过新安全门禁 |
| 报告与结果 JSON | 新字段增量添加；`run_id/status/evidence/gaps` 供新入口使用，旧消费者可忽略未知字段 |
| 历史运行证据 | 不追溯判定为通过；如需纳入新 run，必须重新执行验证或由审查显式接受现有材料 |

## 12. 测试与验收方案

### 12.1 允许的测试替身与夹具

- **agent gateway 测试替身：** 仅在测试中按脚本返回阶段产物、捕获请求、模拟超时/缺信息/失败；不得出现在生产默认依赖中。
- **临时 Git 仓库 fixture：** 每个安全用例独立初始化，预置用户 staged/unstaged/untracked 文件和 agent 自有文件，记录内容哈希、索引和 HEAD。
- **真实测试子进程：** 至少使用临时项目中的真实测试命令产生 passed/failed；另用命令不存在、退出码非零、0 测试、超时和不可解析输出做故障注入。
- **故障注入：** 备份不可写、复制失败、哈希不一致、任务锁竞争、租约过期、旧 token、依赖环和 reviewer 不可用。

### 12.2 最低验收矩阵

| 验收组 | 必测场景 |
|---|---|
| CLI/上下文 | 错误退出码、参数实际传入、跨 cwd 的 project_root、同一 run_id、非法参数 |
| Dev/Fix | 上下文完整、verify 失败后 fix 被调用、fix 后复测、修复上限、gateway 假成功不被采信 |
| Git 安全 | 干净/脏区、允许脏区但路径重叠、用户 staged/untracked 保护、显式路径提交、恢复后不 add -A、非 Git 模式 |
| 备份回滚 | 全部备份成功才回滚；读取/写入/哈希任一失败则零回滚；回滚不触碰用户路径 |
| 命令门禁 | 真实执行链 DENY 零副作用、ASK 等待、审计；直接调用与 gateway 工具入口均覆盖 |
| 任务 | 旧 JSON 迁移、blocked_by、未知依赖/环、ready 排序、原子 claim、并发竞争、租约过期、旧 token 拒绝、证据不足不解锁 |
| 证据 | 真实通过、非零退出但输出含 passed、0 测试、命令不存在、超时、不可解析、默认 `(0,0,0)` 不放行 |
| 八阶段 | 主 flag 实际进入控制器；阶段 1-6 gateway 调用；已有文档不等于成功；UI N/A；缺信息等待与同 run 恢复 |
| 审查 | D1-D6 逐项证据、unverifiable 阻塞、双轴独立调用、缺口回退、迭代上限、审查服务不可用不通过 |
| 端到端 | 成功纵切片、测试失败→fix→复测、缺信息等待、审查缺口→回退四条路径 |

### 12.3 完成定义（Definition of Done）

只有同时满足以下条件，本纵切片才可标记完成：

1. REQ-FUSION-001 至 019 的每条 AC 都有自动化测试或明确的人工验收记录，且不存在未批准的 skipped/fail。
2. 至少一个临时项目完成真实端到端流程：agent gateway 可以是测试替身，但它真实地产出文件/代码，测试命令真实启动，D1-D6 和双轴审查基于这些产物给出证据，最终报告与退出码一致。
3. P0 安全矩阵全部通过，用户文件、索引和 HEAD 非预期变更为 0；任何安全例外都有用户显式授权和审计。
4. 生产代码走查确认无 mock 分支、无“代码已就绪”固定成功、无默认 0 测试通过、无全仓 add/checkout/clean、无隐式 push。
5. 旧任务数据与既有 TaskListManager 测试通过；`auto_commit=false` 的新默认值和 CLI 帮助已验证。
6. 运行报告包含同一 `run_id`、阶段状态、需求/AC 证据、测试退出码与统计、剩余 gaps、等待问题、提交/回滚/命令审计位置。
7. 架构师对第 13 节冲突给出裁决；若改变本 PRD 的外部行为，必须同步更新 AC 后再验收。
8. 产品经理本轮只交付本 PRD；实现阶段的代码、测试和用户文档修改由对应角色在后续任务中完成，不以本 PRD 代替实现验证。

## 13. 需要架构师裁决的冲突与实现风险

以下问题不影响本 PRD 的用户目标，但会影响数据模型或控制流实现，需在编码前给出最小 ADR/设计结论：

1. **`depends_on` 与 `blocked_by` 的规范来源。** 现状是 `depends_on` 参与就绪、`blocked_by` 仅存储。PRD 建议 `blocked_by` 为执行阻塞规范字段、`depends_on` 为兼容镜像；需架构师确认旧数据归一化、冲突处理及是否允许外部调用方继续只写 `depends_on`。
2. **外层 WorkflowLoop 与内层 Ralph 的组合方式。** 现状两套控制器、两套 run_id/上下文，且 Ralph 在 verify 失败时提前返回、成功时无条件 commit。需裁决是让阶段 6/7 复用 Ralph、抽取共享执行服务，还是由 WorkflowLoop 直接控制 dev/verify/fix；无论选哪种，都必须满足单一 run_id 和统一 TaskItem 合同。
3. **D5 扫描范围与历史技术债。** 现有检查器倾向全仓扫描并用启发式判断 TODO 是否已有实现，而 SKILL 的表述在“TODO 清零”和“未实现=0”之间存在解释空间。PRD 建议本次只把自有/变更代码中的未解决占位作为阻塞，存量无关债务单列；需架构师和测试专家确认扫描边界及“已实现 TODO”的判定。
4. **退出码历史语义冲突。** Ralph 文档中的 `2=fatal、3=stop_when` 与 `run_workflow_loop` 的 `2=参数错误` 不一致，facade 还会压缩插件退出码。需决定旧模式保留映射还是统一迁移；新八阶段入口必须保持本 PRD 的非零语义。
5. **外部 agent gateway 的命令强制点。** 本进程可以包住直接 subprocess，却无法凭 Python 调用自动拦截外部 agent 自己启动的 shell。架构师必须确认 gateway 是否提供工具白名单/审批回调/隔离执行；若不能，本期“危险命令接入实际执行链”只能覆盖本系统直接命令，不能对 agent 自由 shell 作虚假安全承诺。
6. **独立审查的最小可信度。** 现有 DocCodeConsistencyChecker 主要是符号、关键词和正则启发式，不能单独证明所有 AC、集成和文档意图。需裁决确定性检查与两次独立 LLM 审查如何组合，以及 `unverifiable` 如何避免因解析能力不足而大面积误阻塞或误放行。
7. **原子存储的锁粒度与 run 目录。** 需确认沿用 `.gnhf/runs`、任务清单现有存储位置，还是统一到项目内新的 run 目录；同时明确本地文件锁、Windows/macOS/Linux 兼容和原子替换实现。原则是不新建第二套任务模型，且所有路径位于 `project_root` 内并可审计。

## 14. 参考资料

- [SKILL.md：八阶段、D1-D6 与循环约束](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/SKILL.md#L585-L680)
- [PRD 模板](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/docs/roles/product-manager/PRD_TEMPLATE.md)
- [八阶段循环设计](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/docs/dev/DOC_CODE_REVIEW_STAGE.md)
- [CLI 参数定义](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/cli/parser.py)
- [WorkflowLoopController](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/workflow_loop_controller.py)
- [RalphLoopController](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/loop_controller.py)
- [TaskListManager](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/task_list_manager.py)
- [GitDriver](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/git_driver.py)
- [SmartConfirmation](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/smart_confirmation.py)
