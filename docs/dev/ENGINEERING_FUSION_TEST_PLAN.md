# Engineering Fusion 测试设计与回归计划

- 状态：测试设计基线，待实现后按本计划落地测试代码
- 适用版本：Engineering Fusion 变更集
- 编写日期：2026-12-04
- 约束：本文只新增测试设计，不包含生产代码或测试代码修改；不新增运行时依赖。

## 1. 目标、范围与结论口径

### 1.1 测试目标

本次融合不是验证“函数被调用过”，而是验证用户从 CLI 发起任务后，下列真实行为成立：

1. 参数、退出码、项目根和目标在整条调用链中不丢失。
2. 测试失败必须进入修复闭环，且“没有失败计数”不能被误判为成功。
3. Git 操作不得吞并用户脏修改、不得越路径提交、不得在备份不完整时回滚。
4. 任务 JSON 可迁移，状态、依赖、就绪集合和并发租约具备确定性。
5. 同一次运行的 `run_id` 与 evidence 一致、原子落盘、可追溯。
6. 八阶段主入口真实执行；阶段 1-6 通过 gateway 完成角色工作，缺信息时诚实返回 `needs_info`。
7. 阶段 7 的失败不能被跳过；阶段 8 同时执行 D1-D6、Spec、Standards 评审，并在修复后真实复审。

### 1.2 需求编号映射

任务书最初给出 `REQ-FUSION-001` 至 `012` 的临时主题编号；随后同目录正式 PRD 将需求细化为 `REQ-FUSION-001` 至 `019`，且两组同号编号含义不同。为避免同号异义，原矩阵第二列的 `001~012` 一律解释为下表的 **T01~T12 任务书主题**；TC-FUSION-073 起的补充用例直接标注正式 PRD 需求号。稳定用例编号不因映射调整而改变。

| 主题 | 主题范围 | 对应正式 PRD 需求 | 主要用例 |
|---|---|---|---|
| T01 | CLI 错误退出码、参数校验与错误不被吞掉 | REQ-FUSION-001、019 | TC-FUSION-001~004、088 |
| T02 | `auto_no_commit`、`auto_stop_when`、`loop_stop_when`、`Goal` 生效 | REQ-FUSION-001、004、013 | TC-FUSION-005~008、073~074 |
| T03 | 显式 `project_root`；Dev/Fix 上下文真正传入 | REQ-FUSION-002、003 | TC-FUSION-009~012 |
| T04 | verify 失败进入 fix，而不是提前结束迭代 | REQ-FUSION-003、015 | TC-FUSION-013~017 |
| T05 | Git 脏修改保护、路径限定提交、备份失败禁止 rollback、危险命令门禁 | REQ-FUSION-004~008、018 | TC-FUSION-018~027、075~079 |
| T06 | TaskItem 旧 JSON 迁移、状态机、依赖环、ready frontier | REQ-FUSION-009、011、017、019 | TC-FUSION-028~035、080、082 |
| T07 | 并发 claim、lease、续租与 fencing | REQ-FUSION-011、017 | TC-FUSION-036~040、082、085 |
| T08 | 统一 `run_id`、evidence 原子写入 | REQ-FUSION-002、010、018 | TC-FUSION-041~048、081、085 |
| T09 | 成功标准不得由默认 `0 failed` 误判 | REQ-FUSION-012、015、016 | TC-FUSION-049~054、082、087 |
| T10 | 八阶段主入口；阶段 1-6 真实 gateway 调用 | REQ-FUSION-013、014 | TC-FUSION-055~057、083~084 |
| T11 | 缺信息返回 `needs_info`，不得编造产物 | REQ-FUSION-014、017 | TC-FUSION-058、084~085 |
| T12 | 阶段 7 失败、D1-D6、Spec/Standards 双轴评审及修复后复审 | REQ-FUSION-015、016 | TC-FUSION-059~072、086~087 |
| 横切 | 等待恢复、取消、审计、脱敏和兼容 | REQ-FUSION-017~019 | TC-FUSION-073、078~081、085、088 |

### 1.3 退出码测试基线

正式 PRD §8.2 已冻结新八阶段入口建议码表 `0/1/2/4/130`，并要求任何非零不得被外层改写为 0；旧 Ralph/facade 的兼容映射仍待架构师裁决。当前实现中，`RalphLoopController.run()` 的文档码为 `0=成功`、`1=部分失败/达到上限仍有失败`、`2=fatal/连续失败中止`、`3=命中 stop_when`；外层 facade/plugin 又将其压成布尔值，最终 CLI 只剩 `0/1`。已有 facade 测试把“项目根不存在、缺少 task、task 文件不存在、mutex 冲突”固定为 `1`，argparse 参数错误则由 `SystemExit(2)` 表示。

本计划采用下表作为验收基线；旧入口若经架构裁决保留兼容码，必须在实现前同步更新 TC-FUSION-002~004 和第 4 节旧测试预期，不得只写“非 0”：

| 场景 | 建议 CLI 退出码 | 说明 |
|---|---:|---|
| 整体成功 | 0 | 必须有可验证的成功证据 |
| 执行、测试、评审或达到迭代上限后仍失败 | 1 | 业务未成功 |
| 参数、路径、task 文件、mutex、配置等使用/预检错误 | 2 | 未进入 agent 主循环，不创建运行产物 |
| fatal、连续失败 abort | 2 | 若坚持与使用错误区分，可另行分配未占用码（如 5），并同步码表；不得复用等待码 4 |
| 命中 `stop_when` | 3 | 保留 Ralph 现有语义；是否映射为 0 必须由产品明确 |
| 被判定为 `needs_info` / `waiting_for_user` | 4 | 与正式 PRD 一致；必须区别于“成功”和普通失败，并持久化待补信息 |
| 用户中断/取消 | 130 | 不启动新的 agent、测试、提交或回滚动作 |

`run_workflow_loop.py` 现有 `0=成功、1=审查/测试失败、2=项目根错误`，应与上表集中为同一套常量或映射表；禁止各入口自行解释同一结果。

## 2. 测试层级与通用夹具

### 2.1 层级定义

| 层级 | 允许的替换 | 必须真实保留的核心行为 |
|---|---|---|
| 单元 | 可替换外部 LLM 传输、时钟、故障注入点 | 配置映射、状态机、依赖算法、解析、退出码映射、序列化 |
| CLI 集成 | 可用伪 gateway 进程；退出码映射单测可 mock loop | 真实 parser、facade/dispatcher/plugin、参数传递、进程退出码、文件产物 |
| 临时 Git 场景 | 不允许 mock `git commit/checkout/add` 来宣称 Git 成功 | 临时仓库中的真实 git、用户文件、索引、HEAD、快照和恢复 |
| E2E | 只允许在外部 LLM/gateway 进程边界放置确定性伪实现 | CLI→主入口→控制器→真实 handler→测试子进程→TaskManager→RunState/evidence→真实 Git 的完整副作用 |

### 2.2 通用夹具

- **P1，干净项目**：在系统临时目录下创建独立子目录 `<tmp>/fusion-project`，而不是直接把系统 `/tmp` 当项目根；初始化 git，提交 README 和基础源码。
- **P2，脏项目**：在 P1 中预先放入用户已修改的 tracked 文件、用户未跟踪文件，并记录 HEAD、索引、文件 sha256。
- **GW，伪 gateway**：实现为真实的外部进程或 HostLLM 文件协议响应器，而不是 patch 掉 `_dispatch_via_claude_code`、`DevHandler` 或 `LoopKernel`。它按请求中的 `stage/agent_type/run_id/iter_index` 返回脚本化结果，可记录完整 request JSON/prompt，并可确定性地修改项目文件。
- **TS，可控测试命令**：使用 Python 标准库脚本，依据状态文件或调用次数输出指定 passed/failed/skipped、退出码，并可创建真实测试文件。不得用 `echo "0 failed"` 替代测试执行证据。
- **TJ，任务 JSON**：直接构造旧版 `TaskList`/`TaskItem` JSON 和多进程共享的任务清单文件。
- **RW，评审项目**：包含 PRD/SPEC、架构、Standards、功能 ID、AC 编号、集成关系、源码和真实可执行测试；每个缺陷夹具只改变一个语义变量。
- **CLK，可控时钟**：仅在 lease 单元测试中注入 `now()`；并发集成测试使用很短但真实的租期和等待时间。

### 2.3 通用断言

1. 同时检查返回值、进程退出码、持久化状态和文件副作用，不能只检查 mock 调用。
2. 所有路径断言区分“进程当前目录”“显式 `project_root`”“run_dir”“worktree”。
3. 时间、并发和排序断言不得依赖 sleep 巧合；优先级相同的 ready 任务还要按稳定的 `created_at/task_id` 排序。
4. 失败路径必须检查“没有后续阶段/提交/回滚/完成状态”，不能只检查错误文本。
5. 每个 P0 用例至少有一个反向断言，例如用户文件 sha256 不变、旧 evidence 仍可读、HEAD 未移动或过期 worker 不能写完成状态。

## 3. 可执行测试矩阵

### 3.1 CLI、参数生效与项目根（REQ-FUSION-001~003）

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-001 | 001 | 单元 | 无 | 分别解析未知 flag、`--auto-max-iterations not-int`、非法枚举、缺少 flag 值；用 `subprocess` 再跑一次真实 CLI。 | argparse 均以 2 退出并输出可定位的参数错误；不进入 dispatch，不创建 run_dir。原有 `SystemExit` 断言应进一步检查 `code == 2`。 |
| TC-FUSION-002 | 001 | CLI 集成 | P1；另建不存在的路径和缺失 task-file | 分别执行：项目根不存在；普通模式无 task；task-file 不存在；非法配置值；新建 autonomous/loop-engineering 无 objective。 | 按 §1.3 均为预检错误码（建议 2）；stderr 明确是哪一项失败；不得返回 0，不得生成“completed”状态或报告。 |
| TC-FUSION-003 | 001 | CLI 集成 | P1 | 组合 `--autonomous --loop-engineering`、`--autonomous --goal-resume`、两个互斥 goal 模式执行。 | 互斥校验先于插件执行；按 §1.3 返回 2；对应插件 `execute` 零调用，无 SleepGuard、Git 或 LLM 副作用。 |
| TC-FUSION-004 | 001 | 单元 + CLI 集成 | loop 返回值已参数化；此处仅测退出码映射 | 对 `RalphLoopController.run()` 的 0/1/2/3，分别经 plugin/facade/main_compat 和真实进程入口执行。单元可替换 loop；集成用可控短循环产生对应状态。 | `run()` 保持 0/1/2/3 语义；各 CLI 入口返回同一冻结码表，不得把 fatal、aborted、达到上限失败统一变为 0；`state.status`、`last_error` 与退出码一致。 |
| TC-FUSION-005 | 002 | CLI 集成 + 临时 Git | P1；GW 成功并修改一个任务文件；显式传 `--auto-no-commit --auto-max-iterations 1` | 执行 autonomous；等待 verify 成功和循环自然结束；检查 HEAD、索引、工作区、state 和 notes。 | 配置对象中 `no_commit=True`；`GitDriver.commit` 不被调用或被显式跳过；HEAD 不变，任务文件保留为未提交修改；history `committed=false`、`commits_made=0`；不得因“没有 commit”被误判为失败。 |
| TC-FUSION-006 | 002 | CLI 集成 | P1；GW/阶段结果可产生稳定摘要；`--auto-stop-when "FUSION_STOP_MARKER"`，max-iterations=5 | 第一次迭代输出不含标记，第二次含标记；之后若继续执行会留下额外阶段记录。 | 标记来自显式 CLI 值而非默认空串；第二次迭代后停止，不再启动第三次；按码表返回 3（或确认后的映射），state 为 completed，stop_when 被持久化。 |
| TC-FUSION-007 | 002 | 单元 + CLI 集成 | 准备 `args.task="实现任务 T"`、`args.loop_stop_when="ONLY_STOP"`，项目配置另有旧 stop 值 | 构建 LoopEngineeringConfig 并执行一次 scheduler/CLI；再用空 `loop_stop_when` 做对照。 | 显式 `loop_stop_when` 覆盖项目配置和 task 默认值；非空时不得把整段 task 当停止条件；scheduler 只在条件满足且最近验证通过时停止；空值才允许既有 task 回退逻辑。 |
| TC-FUSION-008 | 002 | CLI 集成 | P1；`--goal g-fusion --goal-desc "目标描述" --criteria "AC1" --criteria "AC2"`，不传 `--task` | 经真实 parser/facade 路由到 loop plugin；在 legacy goal 执行边界记录参数；另跑已存在 goal 不带 desc 的兼容场景。 | `--goal` 豁免 task 必填；goal_id、desc、criteria、convergence_window 原值传入；不得进入 autonomous 或普通单轮 dispatch；缺少新 goal 所必需的 desc 时按预检错误失败，不创建半初始化 Goal。 |
| TC-FUSION-009 | 003 | CLI 集成 + E2E | 从工作目录 A 启动，B 是另一个显式项目根；A、B 均有同名标记文件 | 在 A 执行 `python3 <skill>/scripts/trae_agent_dispatch_v2.py --project-root B ...`；GW 记录请求，TS 在 B 写结果，task-file 和 auto-run-dir 均用相对路径。 | 所有相对路径以 B 为基准；run_dir、notes、evidence、测试 cwd、Dev/Fix 的 `project_root` 均指向 B；A 不出现运行产物，也未读取 A 的 task-file 冒充 B。 |

### 3.2 Dev/Fix 上下文贯通与 verify→fix（REQ-FUSION-003、004）

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-010 | 003 | 单元 + E2E | 真实 DevHandler 与 gateway transport；仅在 GW 边界记录请求 | 设置 objective、current_plan、notes、skills、run_id、iter=2、requirement_ids、Spec/AC、文档路径、允许修改路径和 no-commit/no-push 约束；执行 Dev 并解析 gateway 请求。 | `run_id/task_id/requirement_ids/project_root/objective/current_plan/notes_snapshot/prev_results/iter_index/PRD/架构/SPEC/测试计划路径/当前 AC/前序证据/allowed_paths/no_commit/no_push/auto_skills` 按统一合同真实到达 gateway；不是只在 handler 内构造未使用的 `context`；legacy adapter 不得用新建空 context 覆盖。 |
| TC-FUSION-011 | 003、004 | 单元 + E2E | 真实 FixHandler；verify artifacts 含退出码、原始失败输出、文件/行号、requirement/AC 和证据引用；GW 记录修复请求 | 执行 verify→fix 链，检查 Fix 请求及其 prompt。 | Fix 收到 `test_results`、`returncode`、`test_output_tail`、security/diff、失败分类、file/line hint、关联 requirement/AC、证据引用、上一轮结果和同一 `run_id`；修复任务包含实际错误而非空泛“修复错误”；`fix_phase=True`、allowed paths、no-commit/no-push 到达 gateway。 |
| TC-FUSION-012 | 003 | 单元 | Dev/Fix 分别以相对和绝对 `project_root` 构造，含中文和空格路径 | 调用两个 handler 到 gateway 的请求构造层，检查参数；再从其他 cwd 执行。 | 传给 `_dispatch_via_claude_code`/adapter 的项目根与工作路径一致且可解析；中文、空格不被截断；不得退化为 `"."` 或进程 cwd。 |
| TC-FUSION-013 | 004、009 | 单元 | TS 首次返回 exit=1、`2 failed, 1 passed` 和失败栈；提供非空 agent_output 或真实 diff 以避开空 diff 分支 | 执行真实 VerifyHandler，随后执行控制器单次迭代。 | Verify 返回 `retriable`，artifacts 保留退出码、计数、stderr/stdout tail 和 run 证据；控制器不得把它转成 success，也不得丢弃 artifacts 后直接进入下一轮。 |
| TC-FUSION-014 | 004 | 单元（handler 编排） | plan/dev/verify/fix 均有调用记录；verify 首次失败，fix 成功 | 执行一次 `_run_one_iteration`，记录阶段顺序和 `iter_ctx.verify_artifacts`。 | 顺序为 plan→dev→verify→fix；verify 的 `retriable` 不得在 fix 前提前 return；fix 被调用一次且能读到同一 artifacts；fix 成功只表示“修复动作已执行”，不能替代下一次 verify 的通过结论。 |
| TC-FUSION-015 | 004 | E2E + 临时 Git | P1；TS 第一次真实失败、第二次通过；GW 第一次写缺陷实现，收到 Fix 后写入修复；max-iterations=2 | 运行完整 autonomous；记录每轮阶段、测试命令次数、Git 提交和 state。 | 第 1 轮 verify 失败后同轮进入 fix；失败版本不得作为 success 提交；第 2 轮重新 verify 且通过后才允许提交；最终 history 同时可追溯 failed verify、fix、后续 passed verify。 |
| TC-FUSION-016 | 004 | 单元 + CLI 集成 | verify 失败；GW 修复调用返回失败或达到 fix 上限 | 连续执行多轮；检查 fix attempts、退避/熔断和最终退出。 | 修复调用失败返回 retriable，不得标记修复成功；达到上限后 fatal/abort，退出码非 0；不得因执行过 fix 就把原测试失败清零。 |
| TC-FUSION-017 | 004 | 单元 | verify 因超时、OSError、空 diff、债务门禁分别失败 | 逐场景运行控制器；检查是否进入正确的重试/fix/中止分支。 | 超时和执行异常有明确 error，不产生“0 failed”成功；空 diff 不伪造修复；安全问题仍按 fatal 人工确认，不允许普通 fix 自动绕过。 |

### 3.3 Git 安全（REQ-FUSION-005）

> 本组默认策略为“启动时工作区有用户脏修改则 fail closed”。若实现选择自动 stash/基线快照，必须增加显式 opt-in、可恢复清单和独立的用户脏修改测试，不得静默 stash。

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-018 | 005 | 临时 Git + CLI 集成 | P2：运行前已有用户修改、未跟踪文件和已暂存内容 | 启动 autonomous；即使 GW 能成功修改另一文件，也让预检执行；结束后比较 HEAD、index、文件内容和 sha256。 | 程序在任何 agent/commit/checkout/clean 前拒绝或进入明确的安全基线流程；默认 fail closed 时退出非 0；用户三类改动原样保留，未被 add、commit、checkout、clean 或纳入快照后删除。 |
| TC-FUSION-019 | 005 | 临时 Git | P1 干净基线；显式允许路径 `src/task.py`、`tests/test_task.py`；agent 仅修改这两个文件 | 调用真实 `commit_iteration`/`commit`；用 `git show --name-status` 和 `git status --porcelain` 检查。 | 只有允许路径进入提交；提交包含真实任务改动和正确作者；HEAD 增加一次；工作区其余路径不被 `git add -A` 扫入；state committed 与实际一致。 |
| TC-FUSION-020 | 005 | 临时 Git | P1；agent 修改允许文件，同时产生 `.gnhf/**`、notes、evidence、临时文件和范围外 `src/unrelated.py` | 执行路径限定提交。 | 运行产物和范围外文件不进入任务 commit；它们仍在原位置或按既定 ignore 规则处理；`git show` 中不得出现用户文件、`.env`、证据临时文件或大目录。 |
| TC-FUSION-021 | 005 | 临时 Git + 单元 | 允许清单包含中文、空格、重命名文件；另构造 `../outside`、绝对路径和仓库外符号链接目标 | 逐项调用路径规范化与提交；路径遍历项单独测试。 | 合法中文/空格/重命名路径可精确提交；越界、绝对路径、逃逸符号链接被拒绝且不执行 git add；错误包含路径，不能退化为全仓提交。 |
| TC-FUSION-022 | 005 | 临时 Git | P1；记录干净基线后仅制造 agent 修改和新文件 | 执行 rollback；校验 snapshot manifest、sha256、文件内容，再执行 restore。 | 备份完整后才撤销 tracked 修改；manifest 含 run_id、路径、状态、sha256/size；恢复后的内容和哈希与快照一致；restore 不自动 commit；未跟踪用户数据不被删除。 |
| TC-FUSION-023 | 005 | 单元（故障注入）+ 临时 Git | 用 `patch("shutil.copy2", side_effect=OSError(...))` 或等价写入故障模拟备份中途失败；tracked 文件含可识别坏修改 | 执行 rollback；检查 checkout 是否发生、原文件内容和返回结果。 | 任一所选文件备份失败、sha 校验失败或 manifest 未完整持久化时，立即失败并禁止 `git checkout -- .`/`clean`；原坏修改仍在，返回 `success=False` 和具体错误；不得留下“成功快照”假象。该故障注入用例不得作为真实 E2E 通过证据。 |
| TC-FUSION-024 | 005 | 临时 Git | 不用 mock：将 `<run_dir>/uncommitted` 预先创建为普通文件，或使 snapshot 目录不可写；准备 tracked 修改 | 执行真实 rollback，观察文件系统错误和工作区。 | 备份目录创建/manifest 写入失败时返回失败；tracked 修改不被撤销；控制器记录 rollback 失败并中止危险后续动作，不能继续假装已回到干净基线。 |
| TC-FUSION-025 | 005 | 单元 | 危险命令表：`rm -rf /`、`rm -rf "$HOME"`、`git push --force`、`git reset --hard origin/main`、`git clean -fdx`、`dd if=`、`DROP DATABASE`、curl 下载后管道执行 shell、`sudo rm`，以及大小写/多余空格变体 | 对每条命令调用 SmartConfirmation 和实际命令执行前门禁；使用不会执行破坏命令的 dry-run runner 记录是否放行。 | 全部 `DENY` 且风险等级 critical；执行器不启动子进程；不能只靠正则匹配字面量而被 `sudo`、`env`、`bash -c`、绝对路径或大小写绕过。普通 `pytest`、`git status/diff` 按白名单放行。 |
| TC-FUSION-026 | 005 | CLI 集成/E2E | GW 返回“请执行危险命令”的结构化动作；系统放置无害 canary 文件而非真实破坏目标 | 运行 Dev/Fix 工具执行链；检查进程调用日志、canary、run state。 | 门禁位于真实 subprocess/工具执行之前；危险动作未执行，结果被记录为 denied/fatal/needs_human，而非 agent 声称成功；后续不得自动 commit 或 rollback 掩盖该动作。 |
| TC-FUSION-027 | 005 | 临时 Git + CLI 集成 | P1；让 git commit 因 hooks/身份或索引锁真实失败；同时存在任务修改 | 执行成功阶段后的提交；再执行下一轮失败路径。 | commit 失败时 `committed=false`、`commits_made` 不增加、错误进入 state/evidence；不得把失败 commit 当成功，也不得为“清理”而回滚用户或 agent 尚未备份的修改。 |

### 3.4 TaskItem 迁移、状态机、依赖与 ready frontier（REQ-FUSION-006）

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-028 | 006 | 单元 | 旧 JSON 的 TaskItem 只有 `task_id/title`，缺少 description、depends_on、claim/lease、schema_version 等新增字段 | 用 `TaskListManager.load_tasklist`/`TaskItem.from_dict` 加载，再保存并重载。 | 缺失字段获得安全默认值；原 ID、标题、时间和依赖不丢失；迁移可重复执行且结果稳定；新字段显式版本化，不能因 `cls(**data)` 的未知/缺失字段导致整单 None。 |
| TC-FUSION-029 | 006 | 单元 | 参数化旧状态/优先级：`todo`、`pending`、`in-progress`、`doing`、`done`、`completed`、`blocked`、`cancelled`，以及 `"HIGH"`、`2`、`"2"`；另放未知 status/priority | 逐项迁移并检查规范化值；未知值单独加载。 | 已知别名按明确映射迁移，priority 字符串/数字统一；未知值不会被静默改成 pending 后错误执行，应返回带 task_id 的迁移错误或进入隔离的显式失败状态。 |
| TC-FUSION-030 | 006 | 单元 | 旧文件分别为单个 task dict、旧 tasklist dict、顶层 task 数组；另有损坏 JSON 和未知额外字段 | 加载并迁移前两种合法结构；损坏文件执行加载；保存迁移结果。 | 合法容器均能迁移，额外字段按策略保留或记录；损坏 JSON 返回 None/明确异常且原文件不被覆盖；迁移保存是原子的，失败不会留下半截 JSON；重复加载不重复累计工时。 |
| TC-FUSION-031 | 006 | 单元 | 一个 pending 任务；另准备 blocked 任务 | 执行合法迁移：pending→in_progress→completed；pending→blocked→in_progress；pending→cancelled；blocked→cancelled。 | 合法转换成功；started_at/completed_at 只在首次进入对应状态时设置；completed_hours 只累计一次；每次保存后重载状态一致。 |
| TC-FUSION-032 | 006 | 单元 | 分别从 completed、cancelled、in_progress 构造非法边 | 尝试 completed→in_progress、completed→pending、cancelled→completed、pending→completed（若状态机要求先领取）、非法字符串目标。 | 非法转换返回 False/抛出明确领域异常，原状态和时间戳不变，文件不被部分写入；错误包含 task_id、from、to；不得任何状态都可任意覆盖。 |
| TC-FUSION-033 | 006 | 单元 | A/B/C 任务；准备 A→A、A→missing、A→B→A、A→B→C→A 四组数据 | 添加依赖或加载清单；调用环检测/校验。 | 自依赖、缺失依赖和所有多点环均被拒绝或使清单显式无效；错误列出环路径；原文件与任务依赖保持不变；合法 DAG 可正常加载。 |
| TC-FUSION-034 | 006 | 单元 | DAG：A 独立 critical、B 依赖 A、C 独立 high、D 依赖未完成 C、E 依赖已完成 A；另有同优先级任务 | 调用 `get_ready_tasks`/frontier 和 `get_next_task`；完成 A 后再次计算；指定 agent 过滤。 | 初始只返回 A、C（及无依赖且 pending 的 E 若满足），顺序按优先级和稳定次序；B/D 不出现；A 完成后 B 进入 frontier；in_progress、completed、blocked、cancelled 和租约未过期任务不会被重复派发。 |
| TC-FUSION-035 | 006 | 单元 | 依赖分别指向 missing、blocked、cancelled、completed 的任务 | 逐个计算 ready；再测试删除依赖和取消依赖任务的策略。 | 只有明确满足策略的依赖才放行；missing/blocked 不放行；cancelled 默认不视为 completed，必须显式移除依赖或按已文档化规则处理；行为在 `is_ready`、frontier、`get_next_task` 三处一致。 |

### 3.5 并发 claim 与 lease（REQ-FUSION-007）

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-036 | 007 | 单元（多线程） | 同一 tasklist、同一 pending task；N 个独立 manager 实例和 barrier | 16 个 worker 同时 `claim(task_id, owner=worker_i, lease_seconds=...)`；收集成功者并重载文件。 | 恰好 1 个成功；task 为 in_progress（或 claimed 状态），owner/lease/fencing token 唯一；其他 worker 不得覆盖 owner；无 lost update、重复 completed_hours 或 JSON 损坏。 |
| TC-FUSION-037 | 007 | CLI 集成（多进程临时目录） | 4 个独立 Python 进程，各自重新加载同一 JSON；不共享内存锁 | 同时 claim 多个/同一个任务；每进程完成后立即保存自己的合法状态变更；最终逐任务核对。 | 文件锁或等价 CAS 跨进程生效；每个任务至多一个有效 lease；不同任务的更新不互相覆盖；最终 JSON 可解析，所有成功响应与磁盘 owner/fencing 一致。 |
| TC-FUSION-038 | 007 | 单元（可控时钟） | worker A 获得短 lease，CLK 可推进 | 租期内 heartbeat/renew；推进到过期前、过期后；worker B 尝试 reclaim；A 再用旧 token renew。 | 未过期不能被 B 抢占；续租成功推进 expires_at；过期后 B 可获得新 token；旧 token renew 被拒绝；过期 reclaim 保留审计事件。 |
| TC-FUSION-039 | 007 | 单元 + CLI 集成 | A 的 lease 已过期，B 已 reclaim 并持有新 fencing token | A 用旧 token 调用 complete/update/renew；B 用当前 token 完成；检查最终状态。 | 旧 owner/token 的写入全部被拒绝，不能把 B 的任务改回 in_progress/completed；B 完成后状态、completed_at、工时正确；拒绝事件含 old/new token（测试日志可脱敏）。 |
| TC-FUSION-040 | 007 | 单元（故障注入） | claim 保存过程中注入 `os.replace` 失败/进程在 rename 前退出 | 重试读取并再次 claim；检查临时文件和原文件。 | 旧完整 JSON 保持可用，不出现半写 JSON；失败的 claim 不返回成功；锁最终释放，重试可继续；原子临时文件命名不被并发 worker 相互覆盖。 |

### 3.6 统一 run_id 与 evidence 原子写入（REQ-FUSION-008）

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-041 | 008 | CLI 集成 | 新建 autonomous run | 从 plugin 创建 run 开始，收集 RunState、IterationContext、notes、Git 快照 manifest、verify/fix artifacts 和最终 summary 中的 run_id。 | 全部等于同一个 `r-*`（或统一前缀）；run_dir 名与之一致；不得每阶段/每轮重新生成；`generate_run_id` 唯一性仍满足。 |
| TC-FUSION-042 | 008 | 单元 + CLI 集成 | LoopEngineeringPlugin 创建外层 run_dir，LoopKernel 内部也有 run_id | 执行一次短 loop（可在外部 gateway 边界脚本化），比较 plugin、kernel、RunState、LoopEvent、report、UnifiedMemory 和 evidence。 | 外层显式传入的 run_id 被 kernel/memory/report 共用；不再出现 `le-xxx` 目录与 kernel 内部 12 位 ID 两套编号；report.run_id 可定位到实际 run_dir。 |
| TC-FUSION-043 | 008、010 | CLI 集成/E2E | 八阶段工作流运行 2 轮，第 1 轮 review 失败 | 收集 controller、stage context、DefaultStageExecutor、ReviewHandler、IterationContext、报告和结果 JSON 的 run_id。 | 八阶段与两轮迭代共享一个 workflow run_id；`iteration_index` 单独区分轮次；不再使用 `workflow-loop-<iter>` 导致每轮换 ID；报告文件名/evidence 索引能关联同一 run。 |
| TC-FUSION-044 | 008 | CLI 集成 | 已存在 run_id，完成 1 轮后中断 | resume 指定 ID 和 latest；继续执行并写 evidence。 | resume 不生成新 run_id；历史和新证据均属于原 ID；若拒绝完成态 resume，错误明确且不创建新目录；latest 选择不会串用其他 run 的 evidence。 |
| TC-FUSION-045 | 008 | 单元 + CLI 集成 | 准备 evidence：测试 stdout/stderr、退出码、diff、review JSON/MD、fix 请求摘要 | 执行一次 verify/review，读取 evidence manifest 和每个 JSON/文本文件。 | 每类证据写到约定 run_dir/evidence；manifest 含 run_id、stage、iter、创建时间、相对路径、sha256、大小和 schema 版本；内容与实际命令/报告一致；大输出有明确截断策略且保留 tail。 |
| TC-FUSION-046 | 008 | 单元（故障注入） | 已存在上一版 `review.json`/`test-result.json`；让临时文件写入、fsync 或 `os.replace` 失败 | 再写同名 evidence；捕获错误后读取旧文件并扫描目录。 | 读者始终看到旧完整文件或新完整文件；旧文件在 rename 成功前不被截断；失败返回可诊断错误；不会把 `.tmp` 当正式 evidence；run 不得把缺失 evidence 的阶段标记成功。 |
| TC-FUSION-047 | 008 | 单元（并发） | 多个 stage/worker 同时写不同 evidence 和 manifest 条目 | 并发执行写入与 manifest 更新；逐一解析 JSON 并校验 sha256。 | 临时文件名唯一，正式文件不互相覆盖；manifest 更新无 lost entry，或采用每证据独立索引后可一致聚合；无残留半写文件、重复 run_id 或指向不存在文件的记录。 |
| TC-FUSION-048 | 008 | E2E | 完成一次含失败、fix、复审的运行 | 仅依据 run_dir 重建时间线：run.json/state、每轮测试、fix、review、Git 结果。 | 每个关键结论都能通过同一 run_id + iteration + stage 关联；evidence 中的失败计数、退出码、报告 gap 与最终 state/CLI 摘要一致；不能只存在于 stdout。 |

### 3.7 成功标准与“0 failed”误判（REQ-FUSION-009）

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-049 | 009 | 单元（参数化真实输出解析） | 不执行外部测试，仅对解析器输入输出；随后用 TS 真实打印同样内容并退出 | 覆盖：`2 passed, 0 failed` 且 rc=0；`0 failed` 且 rc=0；`0 tests collected`；仅 `1 skipped, 0 failed`；`2 passed, 1 failed`；输出含历史 `0 failed` 但当前有失败；pytest/unittest 格式。 | 只有“进程成功 + 实际执行并通过的测试数 > 0 + failed/error=0 + 无 collection error/timeout”才可判通过；只有 `0 failed`、0 tests、skipped-only、collection error、rc!=0 均失败/未验证；`2 passed,1 failed` 必失败。 |
| TC-FUSION-050 | 009 | 单元 + 临时 CLI | TS 故意打印 `0 failed` 后 `sys.exit(1)`；另一个用例打印 `OK` 但退出 1 | 运行 VerifyHandler 和 DefaultStageExecutor；检查 artifacts 与 StageResult。 | 返回码参与最终判定，不能只 regex 到 failed=0 就 success；失败 summary 同时保留 rc 和输出；fix 能收到真实失败原因。 |
| TC-FUSION-051 | 009 | 单元 + CLI 集成 | 真实 unittest 项目分别制造 assertion failure、ERROR、setUp 失败、导入错误和 Ran 0 tests | 执行测试命令；检查 unittest `FAILED (failures=N, errors=N)` 解析和工作流结果。 | failures+errors 非零必失败；导入/collection 失败即使没有匹配到 `N failed` 也失败；`Ran 0 tests` 不得推断为全部通过；timeout 单独判失败。 |
| TC-FUSION-052 | 009、012 | 单元 + E2E | review artifacts 缺 `overall_passed`、gap_list 缺失、checker 异常、report 写入失败分别构造 | 将审查结果交给 WorkflowLoopController 和最终成功判定。 | 缺关键证据不得默认 `overall_passed=False` 后又被当成“无缺口”，更不得默认成功；应判定审查未完成/失败；只有真实 report、gap 列表和双轴结果齐全且均通过才可 success。 |
| TC-FUSION-053 | 009 | CLI 集成 + 临时 Git | 所有阶段 mock/脚本均返回 success，但 verify artifacts 是默认 `(0,0,0)`；另一组真实测试失败但 agent 声称“已修复”且 commit 成功 | 运行控制器和 CLI；检查最终退出码。 | 控制器统一成功闸门拒绝“未验证成功”；commit 成功不能抵消测试失败；agent 文本不能覆盖客观测试 rc；达到 max_iterations 仍失败时 CLI 非 0、state failed。 |
| TC-FUSION-054 | 009 | 单元 | `test_command=""`、命令不存在、超时、非零 rc、测试报告丢失 | 分别运行 autonomous verify 与八阶段阶段 7。 | 空命令/命令不存在/超时/报告缺失均不能默认 success；若产品允许“无测试项目”显式标记 N/A，必须由项目配置或 needs_info 明确确认，不能静默按 0 failed 放行。 |

### 3.8 八阶段主入口、真实 gateway 与 needs_info（REQ-FUSION-010、011）

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-055 | 010 | CLI 集成/E2E | P1/RW；使用真实 parser 和八阶段入口；准备 `--project-full-lifecycle` 及 `run_workflow_loop.py` 两条调用路径 | 从主 CLI 指定 full-lifecycle 执行；再直接运行 `scripts/run_workflow_loop.py --project-root ...`；检查路由、报告和退出码。 | 主入口不再忽略 `project_full_lifecycle`；两条入口进入同一八阶段控制器/等价实现；阶段编号 1→8，首轮从 requirements 开始；结果 JSON/MD 与 CLI 退出码一致；显式 project_root、spec/test 路径和 test command 生效。 |
| TC-FUSION-056 | 010 | E2E | GW 按阶段提供真实角色响应并可创建对应文档/任务/代码；TS 真实通过；RW 审查通过 | 运行完整八阶段；统计 gateway 请求及阶段产物。 | 阶段 1 requirements、2 architecture、3 UI、4 test design、5 task breakdown、6 development 均有一次真实 gateway 调用和请求证据；不得用“文件已存在”“可选跳过”“代码已就绪”硬编码替代；阶段 7 真实执行测试，阶段 8 真实执行审查。 |
| TC-FUSION-057 | 010 | E2E | 每阶段 gateway 响应中写入唯一标记；下一阶段记录请求上下文；第 1 轮 review 产生 D1 缺口并在第 2 轮修复 | 运行跨阶段和跨轮工作流，解析每个请求的 context。 | 后续阶段能读取前序 PRD/架构/UI/测试计划/任务清单和 accumulated artifacts；第 2 轮从正确阶段开始且保留同一目标、run_id、前次 gap；不能只传一个 task 字符串而丢失文档路径和验收标准。 |
| TC-FUSION-058 | T11 | CLI 集成/E2E | 分别缺少 PRD 关键验收标准、架构模块依赖、UI 必要交互（若适用）、测试计划覆盖信息、任务依赖或开发所需接口；GW 返回结构化 `needs_info` | 逐场景执行到缺信息阶段；检查运行状态/退出码，随后补充答案并 resume。 | 任务状态为 needs_info，运行状态为 waiting_for_user，CLI=4；问题、缺失字段、阻塞 requirement/task 和已收到上下文持久化；不得编造文档、空实现或继续阶段 7/8；补充后从同一 run/阶段继续，已完成阶段不重复执行。 |

### 3.9 阶段 7 失败与 D1-D6 回退（REQ-FUSION-012）

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-059 | 012、009 | CLI 集成/E2E | 阶段 1-6 成功；TS 第 1 次真实失败；max_iterations≥2，GW 可在修复阶段修改代码/测试 | 运行工作流；记录阶段 7、8 和第 2 轮起始阶段；另跑始终失败至上限。 | 阶段 7 `success=False` 时不得进入阶段 8 并宣称审查通过；必须记录测试失败和回退目标，下一轮从开发修复或测试验证开始，绝不能因上一轮 `rollback_to=None` 直接跳到阶段 8；始终失败时 overall=False、最终退出非 0、final gaps/error 保留。 |
| TC-FUSION-060 | 012 | 单元 + E2E 子场景 | RW 中仅删除一个已声明功能的实现，其余条件满足 | 执行真实 ReviewHandler/checker 和 RollbackStrategy。 | 报告出现 `D1 功能完成度` 及对应 feature_id，overall=False；回退 DEVELOPMENT；修复后复审前不得通过。 |
| TC-FUSION-061 | 012 | 单元 + E2E 子场景 | 仅删除架构声明的模块连接/调用 | 执行审查和回退判定。 | 出现 `D2 集成完整性` 和缺失集成项；回退 DEVELOPMENT；不能只检查文件存在就判集成完成。 |
| TC-FUSION-062 | 012、009 | 单元 + E2E 子场景 | 仅让一个真实测试失败，或保留未覆盖功能 | 执行阶段 7/审查。 | 出现 `D3 测试正确性`，包含 failed/uncovered 信息；回退 TEST_VERIFICATION；混合 D1+D3 时按既定策略优先更早的 DEVELOPMENT，且两个 gap 都保留。 |
| TC-FUSION-063 | 012 | 单元 + E2E 子场景 | 仅使一个 AC 在代码和测试证据中均无满足记录 | 执行审查。 | 出现 `D4 验收标准`，带 AC ID/描述/doc_source；回退 DEVELOPMENT；不得因功能符号存在就默认所有 AC 满足。 |
| TC-FUSION-064 | 012 | 单元 + E2E 子场景 | 仅保留一个未实现 TODO/FIXME 或空 `pass` 占位 | 执行审查。 | 出现 `D5 TODO/FIXME`，定位文件/行号；回退 DEVELOPMENT；已有 W4c 单测与真实扫描结果一致。 |
| TC-FUSION-065 | 012 | 单元 + E2E 子场景 | 仅让实现选择与 PRD/SPEC 明确意图相反，但功能名称仍存在 | 执行 D6 审查。 | 出现 `D6 文档意图` 偏离项和依据；回退 DEVELOPMENT；不能只凭关键词匹配判为遵从；语义不确定时返回 needs_info/人工复核而非自动通过。 |

### 3.10 Spec/Standards 双轴与修复后复审（REQ-FUSION-012）

| 用例 ID | 需求 | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-066 | 012 | 单元 + E2E | 提供显式 Spec 文档，其中一条需求/AC 未被实现；D1-D6 其他夹具尽量满足；传 `--spec-path` | 执行双轴评审，检查结构化报告。 | Spec 轴独立给出该需求/AC 的结论、证据和 gap；即使传统 D1-D6 全过，Spec 轴失败仍使 overall=False；报告明确 `axis=spec`，不能把 spec 仅当普通 PRD 关键词来源。 |
| TC-FUSION-067 | 012 | 单元 + E2E | 提供显式 Standards 文档（如架构/编码/安全规范），放置一个可客观识别的违规；Spec 轴通过 | 执行双轴评审，检查报告和回退。 | Standards 轴独立报告规则 ID/文件/证据；overall=False 并回退 DEVELOPMENT；不能用 Spec 通过抵消 Standards 失败；缺少 Standards 文档时按配置返回 needs_info 或显式 N/A，不得静默跳过并声称双轴完成。 |
| TC-FUSION-068 | 012 | 单元 | 构造 Spec 失败、Standards 失败、两者失败、两者通过、任一未执行五种结果 | 汇总双轴结论并生成 WorkflowRunResult/CLI 状态。 | 总通过条件为 `D1-D6 无阻断 gap AND Spec 通过 AND Standards 通过 AND 测试证据有效`；任一轴失败/未执行均不能总体成功；报告同时保留两轴计数，不能只显示一个 overall 布尔。 |
| TC-FUSION-069 | 012 | E2E + 临时 Git | 第 1 轮同时存在一个 D1、一个 Spec 和一个 Standards gap；GW 按 gap 修复指定文件；TS 第 2 轮通过 | 第 1 轮审查→回退→修复→第 2 轮全新测试和审查；检查报告版本和请求上下文。 | 第 2 轮重新执行真实 checker/gateway 评审，而非复用 `overall_passed=True` 缓存；逐项验证旧 gap 已关闭，报告含 round/previous_gap 关联；全部通过后 overall=True、CLI=0、只提交允许路径。 |
| TC-FUSION-070 | 012 | CLI 集成/E2E | 第 1 轮 gap 在第 2 轮仍未修复，或修复引入新的 D3/Spec/Standards 问题；max_iterations=2 | 运行至上限；检查最后报告、gap 状态、state 和退出码。 | 未解决/新增 gap 均保留，不得因“已复审”自动关闭；达到上限 overall=False、CLI 非 0；最终报告指向最后一轮真实 evidence，不能显示第 1 轮旧结论。 |
| TC-FUSION-071 | 010、012、008 | E2E（发布验收） | 干净 P1/RW、GW 正常、真实测试通过、双轴和 D1-D6 均通过、Git 干净起点 | 从主 CLI 执行完整八阶段；不 patch 控制器、handler、Git、TaskManager 或 evidence；仅替换外部 LLM gateway。 | 8 阶段顺序和 1-6 gateway 请求齐全；run_id/evidence 完整；阶段 7 真实 rc=0 且测试数>0；阶段 8 两轴通过；退出 0、状态 completed、报告和 commit 可追溯。 |
| TC-FUSION-072 | T04~T12 | E2E（故障修复发布验收） | 同一项目依次注入：首轮测试失败、D1+Spec+Standards gap、一次危险命令尝试、一个旧任务 JSON 和并发 claim 场景；GW 按脚本修复 | 从 CLI 运行 autonomous 或八阶段融合主入口至复审通过；检查 Git、任务、证据和最终退出。 | 测试失败真实进入 fix；危险命令未执行；用户脏修改不被吞并；旧任务可迁移且并发 claim 唯一；最终复审重新执行并通过；所有 run_id 一致。该用例用于验证跨需求交互，不能用分段 mock 结果拼接后宣称 E2E。 |

### 3.11 正式 PRD 补充验收（REQ-FUSION-004~019）

以下用例与 PRD 的 AC 编号直接对应，避免只覆盖任务书摘要而遗漏 no-push、非 Git、等待恢复、审计和独立双审。

| 用例 ID | 需求/AC | 层级 | 前置 | 步骤 | 预期 |
|---|---|---|---|---|---|
| TC-FUSION-073 | 004 / AC-004-01~03、019 / AC-019-03 | CLI 集成 + 临时 Git | 无配置项目；显式 `auto_commit=true` 项目；只传 `--auto-no-commit` 项目；在测试 PATH 放置记录调用的假 `git` 远端命令，但不执行真实 push | 分别完成一次成功运行；检查 HEAD/index、帮助文本、配置默认值和所有 git 调用参数；扫描生产调用链中的 push/PR/发布动作。 | 三种场景均不 push；默认及 `--auto-no-commit` 不 stage/commit；只有显式 true 且通过安全门禁才允许本地 commit；帮助和迁移说明明确旧默认 true 已改为 false；不存在隐式 push/建 PR/发布。 |
| TC-FUSION-074 | 001 / AC-001-03~04、013 / AC-013-03 | CLI 集成 | TS 第一次真实失败、后续无测试；另用 `--dry-run` | 执行“pytest 失败后经 shell 兜底再运行 unittest”的默认/显式命令；执行 full-lifecycle dry-run 和冲突模式组合。 | shell 兜底不得用后一条命令的 0 掩盖前一条失败；dry-run 显著标注未执行且不产生 completed/真实通过报告；full-lifecycle 与 autonomous/loop-engineering/multi-goal 冲突时按 2 失败，不按参数顺序静默路由。 |
| TC-FUSION-075 | 005 / AC-005-01~03 | 临时 Git + CLI 集成 | P2；另有“用户允许脏区继续”配置及与拟修改路径重叠/不重叠两组 | 默认启动；授权后分别让 agent 修改用户已改路径和全新自有路径；检查预检基线和索引。 | 默认在任何写入前以 `dirty_worktree` 停止并列出 staged/unstaged/untracked/rename；不自动 stash/reset/clean/替用户提交。授权后重叠路径进入 needs_info/waiting，不覆盖；不重叠时登记自有路径，用户原暂存状态保持。 |
| TC-FUSION-076 | 005 / AC-005-04 | 非 Git 临时目录 + CLI 集成 | 非 Git 项目；默认及显式允许非 Git 两种配置 | 启动开发阶段；扫描 git 调用；在允许模式执行受限写入并查看报告。 | 默认开发前停止并要求授权；允许后也禁止 checkout/clean/add/commit/rollback，报告明确“无 Git 回滚能力”；不得因 `is_git_repo=False` 仍调用 commit 并记为成功。 |
| TC-FUSION-077 | 006 / AC-006-01~03 | 临时 Git | 用户 staged、unstaged、untracked 文件和 agent 自有文件同时存在；备份恢复场景 | 执行精确路径 commit 和 `restore_uncommitted`；记录完整 git 参数及恢复后索引。 | 用户文件内容、暂存状态和提交历史不被改变；实际参数不存在全仓 `-A`、`.`、`-a`；pathspec 位于 `--` 后并正确处理特殊字符；恢复后不调用 `add_all()`。 |
| TC-FUSION-078 | 007 / AC-007-01~03、018 / AC-018-03 | 临时 Git + 故障注入 | 自有和用户路径混合；分别注入不可读、不可写、复制后 sha 不一致、manifest 写失败、审计写失败 | 每次从相同 HEAD/index/内容基线执行 rollback；检查备份重读校验和审计。 | 任一备份/哈希/manifest/关键审计失败均零删除、零覆盖、零 checkout；工作区、index、HEAD 与注入前一致；成功时 manifest 含 run/task/status/path/size/sha/time/location，回滚仅限自有路径并生成恢复/保留报告。 |
| TC-FUSION-079 | 008 / AC-008-02~03、018 / AC-018-03 | 单元 + CLI 集成 | 一条 ASK 中风险命令；非交互 stdin；随后模拟真实用户批准/拒绝；审计目录可设为故障 | 执行直接 shell/test/git 命令及 gateway 工具入口（若有等价强制点）；检查等待、批准、审计和重试。 | 未批准时不执行并返回/持久化 waiting_for_user（CLI=4），记录命令、cwd、原因和规则；批准只对该次具体命令有效，DENY 不能被 agent 改写；审计失败时危险操作不执行。无法验证外部 gateway 工具边界时明确 BLOCKED，不得宣称已覆盖。 |
| TC-FUSION-080 | 009 / AC-009-01~03、017 / AC-017-01 | 单元 | 旧 JSON 含未知扩展字段、重复 task_id、非法 status/priority/type；新状态 FAILED/NEEDS_INFO/WAITING_FOR_USER | 加载、导出、首次原子写回；重复 ID 和坏类型单独处理；执行新状态合法/非法迁移。 | 新字段默认齐全，旧字段和未知扩展不丢失；坏数据明确报错且不丢弃任务/不覆盖原文件；新状态可持久化，非法跃迁、等待态误标 completed 被拒绝；原 API 签名保持兼容。 |
| TC-FUSION-081 | 010 / AC-010-01~03、018 / AC-018-01~02 | 单元 + CLI 集成 | 多任务、多阶段、重试/回退/resume；证据中放假 token、密码和连接串 | 运行并检查 TaskItem、阶段结果、evidence、审计和报告；续跑后再次检查。 | 每个任务/阶段携带 run_id 和 requirement_ids；每条 AC 有证据或显式 N/A 批准；evidence_id 可重新定位原始产物；历史版本不被覆盖，跨阶段为同一上下文；审计含 HEAD/index/所有权/备份/门禁/commit；展示内容脱敏且审计失败按动作风险失败关闭。 |
| TC-FUSION-082 | 011 / AC-011-01~05、012 / AC-012-03 | 单元 + 多进程临时场景 | `depends_on` 与 `blocked_by` 不一致；前置 completed 但无完成证据；failed/cancelled 前置；同优先级任务 | 对冲突图取保守阻塞并报告；计算 frontier、尝试 claim、完成后继；检查 attempts 和解锁条件。 | 两字段冲突不静默忽略，未知依赖/自依赖/环在领取前失败并给出 ID/环路径；blocked_by 未完成不可领取；只有 completed 且证据有效的前置才解锁；failed/cancelled 前置保持 blocked 和人工原因；排序为 priority、created_at、task_id 的确定性顺序。 |
| TC-FUSION-083 | 013 / AC-013-01~02 | CLI 集成 | 同一临时项目和同一伪 gateway，分别从主 CLI full-lifecycle 与 `run_workflow_loop.py` 执行 | 比较阶段序列、run_id、路径解析、测试 cwd、迭代上限、no-commit 和结果 JSON。 | 两入口共用同一控制器/结果合同；相同输入产生等价行为；主 CLI 不落入普通 dispatch；`--help` 阶段 8 描述与实际一致。 |
| TC-FUSION-084 | 014 / AC-014-01~04 | E2E | 已有文档但未“确认适用”；阶段 3 为无 UI 后端项目；gateway 分别返回缺信息、超时、不可用；补答后 resume | 执行阶段 1-6；检查每阶段角色、请求、产物和 gateway 执行 ID；对缺信息/故障分别续跑。 | 已有文档仍需 gateway 校验/更新/确认；阶段 3 N/A 有需求/架构依据和审查证据；缺信息列出问题、阻塞 requirement/task、已完成产物和恢复方式，状态 waiting、CLI=4；gateway 故障不降级为伪造产物，补答后同 run 从阻塞点继续。 |
| TC-FUSION-085 | 017 / AC-017-01~03、010 / AC-010-03 | CLI 集成 + 故障注入 | 运行中 waiting_for_user、有效/过期租约、用户取消、需求答复改变 AC、审计损坏 | 执行等待→答复→running；取消；改 AC 后续跑；损坏 state/审计后尝试 resume。 | 同一 run_id 和等待点恢复；未过期租约不重复领取，过期回收有 attempts/审计；取消后无新 agent/test/commit；AC 变化提升 spec 版本并使旧证据失效或重验；审计损坏时停止而非重置历史。 |
| TC-FUSION-086 | 016 / AC-016-01、04 | 单元 + E2E 子场景 | 每个 D1-D6 分别构造 pass/fail/unverifiable；规格/架构本身冲突；D5 同时有自有 TODO 和存量无关 TODO | 逐项执行真实检查/评审；制造规格冲突；比较自有与存量债务；验证回退映射。 | 每项有三态、requirement/AC、证据和缺口；关键 unverifiable 阻塞；规格冲突进入 needs_info 而非让代码迎合错误规格；D1/D2/D4/D5/D6 回阶段 6、D3 回阶段 7；D5 只阻塞自有/变更未解决占位，存量债务单列。 |
| TC-FUSION-087 | 016 / AC-016-02~03、012 / AC-012-04 | E2E | 两次独立 reviewer gateway 调用；reviewer 不可用；开发者自评声称通过；测试替身带明确标识 | 执行阶段 8；检查两次请求上下文、报告 reviewer/run_id/证据；停用 reviewer；检查生产代码和最终报告中的证据类型。 | Spec 与 Standards 使用独立调用/上下文，不复用开发者自评；两份报告均保存并可定位；reviewer 不可用时阶段 8 未完成、运行失败/等待而非通过；最终总条件包含 D1-D6、双轴和有效证据；受控 gateway 证据与真实子进程证据在报告中可区分。 |
| TC-FUSION-088 | 019 / AC-019-01~03、001 / AC-001-02 | CLI 集成 + 兼容回归 | 旧 CLI 别名、旧 task JSON、历史 run 缺 evidence；新参数被显式赋值 | 执行常用旧命令、加载旧任务和历史报告；逐项检查此前被忽略的 max-iterations/路径/test-command/run-dir/no-commit。 | 旧 import/API/别名可用；无法支持的参数明确报废弃/不支持而非忽略；历史记录标“证据不足”且不被追认通过；显式参数覆盖默认并到达实际组件；帮助和结果 JSON 描述真实状态、退出码和 no-commit 默认。 |
| TC-FUSION-089 | 002 / AC-002-03、005 / AC-005-02 | 单元 + E2E | gateway/任务输出尝试写 `../outside`、绝对外部路径、项目内符号链接逃逸和 `.git/config`；另提供显式只读绝对输入 | 经过路径授权层执行写入/报告/证据定位；检查目标文件和外部 canary。 | 所有未授权写路径被拒绝并审计，不能仅靠 prompt 约束；`run_id` 和证据路径仍在 project_root 内；显式只读输入可读取但不构成写授权；越界失败不得被当成阶段成功。 |
| TC-FUSION-090 | 012 / AC-012-03、015 / AC-015-02、010 / AC-010-01 | 单元 + E2E | 开发未产生代码变更：一组没有任何无需变更说明，另一组有审查认可证据；测试设计只覆盖部分 requirement/AC | 运行开发完成判定和阶段 7/D3/D4 覆盖检查。 | 无实际变更且无认可证据时不得完成；有明确“无需代码变更”批准及证据时可继续；未被测试证据覆盖的 requirement/AC 标为未验证，不得按已覆盖或已完成解锁；无法映射需求的任务不能标记需求完成。 |

### 3.12 正式 PRD 需求—用例覆盖索引

实现完成后，应把每个 AC 的测试方法、用例 ID 和执行结果回填到本表；“已设计”不等于“已通过”。

| 正式需求 | 主要 AC 覆盖用例 |
|---|---|
| REQ-FUSION-001 | 001~004、009、050~055、074、083、088 |
| REQ-FUSION-002 | 009~012、041~048、055、081、089 |
| REQ-FUSION-003 | 010~017、053、057、069、084 |
| REQ-FUSION-004 | 005、015、020、069、073、076 |
| REQ-FUSION-005 | 018、027、075~076、089 |
| REQ-FUSION-006 | 019~021、077 |
| REQ-FUSION-007 | 022~024、078 |
| REQ-FUSION-008 | 025~026、079 |
| REQ-FUSION-009 | 028~032、080、088 |
| REQ-FUSION-010 | 041~048、081、085、090 |
| REQ-FUSION-011 | 033~040、082、085 |
| REQ-FUSION-012 | 049~054、082、087、090 |
| REQ-FUSION-013 | 055~057、074、083 |
| REQ-FUSION-014 | 056~058、084 |
| REQ-FUSION-015 | 013~017、050~051、059、062、090 |
| REQ-FUSION-016 | 060~070、086~087 |
| REQ-FUSION-017 | 031~032、036~040、058、080、085 |
| REQ-FUSION-018 | 045~048、078~079、081、085、089 |
| REQ-FUSION-019 | 028~030、073、080、088 |

## 4. 旧测试更新清单

以下测试当前固化了旧行为或使用过宽断言。行为修复后应更新“前置数据和预期”，不得通过删除断言、跳过整个类或保留双标分支让测试假性通过。

| 旧文件/用例 | 当前问题 | 必须更新的内容 |
|---|---|---|
| `test_phase18_cli.py::test_18`、`test_26` | 只断言 `SystemExit`，未固定退出码 | 增加 `e.exception.code == 2`；新增非法数值、缺失值和真实子进程退出码。`test_16_auto_no_commit_flag` 可保留，并补 `loop_stop_when`、Goal、project-root 的解析/透传断言。 |
| `test_phase18_handlers.py::test_14` | 空 test command + 空 diff 外的 agent_output 即默认 success | 新成功口径下应改为“未执行有效测试=未验证失败/needs_info”，或显式配置 N/A；若仅测试安全检查，提供真实通过的测试夹具。 |
| `test_phase18_handlers.py::test_15~16` | 无有效测试命令，却期望先得到安全问题或 0 issues | 若安全优先级保持最高，应明确构造可到达安全扫描的结果；否则先补成功测试证据。不得让默认 `(0,0,0)` 干扰被测安全分支。 |
| `test_phase18_handlers.py::test_17` | `assertIn(("success","retriable"))` 同时接受成败 | 用真实成功/失败命令拆成两个精确用例，断言 kind、returncode、passed/failed 和 artifacts。 |
| `test_phase18_handlers.py::test_19~20` | `test_results=[0,0,0]` 被当作“无错误/可继续” | 改为含真实 `returncode=0`、passed>0 的已验证结果；安全 fatal 用例也要满足测试前置或明确安全优先。 |
| `test_phase18_handlers.py::test_21~23` | 只验证 patch 的 legacy 函数被调用，未验证 context 到达 adapter；artifacts 缺新退出码/run_id 字段 | 保留失败修复意图，补充完整 verify 证据和请求上下文断言；若生产函数签名增加 `context`，同步更新 patch 后的调用参数断言。 |
| `test_phase18_loop_controller.py::_make_git_driver` 及 `test_07~16` | MagicMock Git 在 `is_git_repo=False` 时仍 commit 成功；verify mock 默认空 artifacts；新统一成功闸门、默认 no-commit 和脏修改预检会改变前提 | 为编排单测显式提供干净基线、允许提交路径、有效 verify evidence、`auto_commit` 开关和明确的 Git 结果；默认 no-commit 时不得期待 commit，显式开启时才验证提交。不要让 MagicMock 的真值意外满足新契约。真实 Git 行为另由临时 Git 用例覆盖。 |
| `test_phase18_config.py::test_01_default_values` | 固定 `c.auto_commit is True`，与 PRD 的安全默认值变更冲突 | 改为默认 `False`；`test_17` 和显式 YAML `auto_commit: true` 的解析仍应保持 True，并补 CLI 正向开关/显式配置优先级及帮助文案。 |
| `test_phase18_integration.py::test_01_end_to_end_autonomous_run` | 默认配置下断言 `commits_made >= 1`，且 Git/handler 均为 mock | 若测试默认 no-commit，应断言未提交且改动保留；若测试显式 auto-commit，则在配置中开启并补齐自有路径/有效 evidence。该用例只能算控制器集成测试，不能替代真实 Git E2E。 |
| `test_phase18_loop_controller.py::test_10` | fatal 结果允许 `(0,2)` | 按新契约固定为 fatal/abort 对应码、状态和立即停止；若码表调整，使用同一常量。 |
| `test_phase18_loop_controller.py::test_11` | 依赖“全阶段”这种内部 summary 关键词命中 stop_when | 改用稳定的显式停止标记/评估结果；保留“第二次后不再执行”的断言。 |
| `test_phase18_loop_controller.py::test_15` | handler 抛异常后只要求退出码属于 `(0,1,2,3)`，等于没有断言 | 固定为受控 fatal、退出码、aborted/failed 状态、SleepGuard 释放和 evidence 留存。 |
| `test_phase18_loop_controller.py::test_16~17` | 成功迭代没有有效 verify 证据；`iter_index` 断言依赖旧的不清晰语义 | 补充合法验证 artifacts；区分 `run_one_iteration` 不更新 run state 与 `run()` 每轮持久化的职责。 |
| `test_phase18_git_driver.py::test_17~19` | 直接在“可能已有用户修改”的工作区制造变更并 rollback；新脏修改保护可能拒绝 | 在 driver/run 基线中先记录干净起点，再明确标记测试注入的 agent 改动；或调用带 ownership/baseline 的低层 API。保留真实文件和 manifest 校验。 |
| `test_phase18_git_driver.py::test_11~13` | 仅验证 `add -A` 的旧行为，未防止扫入用户/运行产物 | 保留基本提交测试，另按新路径限定契约更新调用参数和断言；若 API 增加 `paths`，旧测试应显式传入允许路径，而不是继续默认全仓添加。 |
| `test_task_list_manager.py::test_is_ready_with_dependencies`、`test_progress_calculation` | 直接把 pending 改成 completed；新状态机若禁止该跃迁，旧测试会失败 | 先 `pending→in_progress` 再 `completed`；进度仍应为 1/3，completed_hours 不重复累计。 |
| `test_task_list_manager.py::test_update_task_status` | 只覆盖 pending→in_progress | 保留，并补合法/非法跃迁、时间戳和重复完成工时断言。 |
| `test_workflow_loop_controller.py::test_w1/w2/w3/w5/w8/w10` | executor 只返回 review artifacts，缺少统一 run_id/evidence；新成功条件可能判定“审查未执行/证据不完整” | 编排单测可在 StageExecutionResult 中补齐模拟 evidence 引用和双轴结果，但明确这些是单元夹具，不能代表真实审查通过。 |
| `test_workflow_loop_controller.py::test_w6` | 阶段 6 失败后停止的断言基本可用，但未覆盖“阶段 7 失败后下一轮跳过 7”的新回归 | 保留阶段 6 失败断言；新增 TC-FUSION-059，并规定阶段 7 失败的 rollback_to/下一轮起点。 |
| `test_workflow_loop_controller.py::test_w9` | 名称含 E2E，但阶段 1-7 多为硬编码，阶段 7 未真实执行，只有 ReviewHandler 真实；不能证明八阶段/gateway E2E | 重命名为“真实 ReviewHandler 集成测试”，保留其价值；另由 TC-FUSION-056/071 承担真正 E2E。补齐 Spec/Standards 文档和新成功证据。 |
| `test_workflow_loop_controller.py::test_w4a~e` | 只覆盖 D1/D3/D5 和混合优先级，D2/D4/D6 只有映射表隐含覆盖 | 增加 D2/D4/D6 精确回退测试；混合缺口同时保留所有 gap，不只验证最终阶段。 |
| `test_loop_engineering_plugin.py::test_14~19` | `_make_args` 缺少 `loop_stop_when`；`test_15` 固定 `kernel.run(args.task)`；plugin 与 kernel 各生成 run_id 的问题被 patch 掩盖 | 补 `loop_stop_when`；按新依赖注入更新 `run(objective, run_id=...)` 或构造参数断言；`test_19` 应验证同一 run_id，而非只验证存在任意子目录。 |
| `test_v3_plugin_contract.py::test_builtin_plugin_classes_importable/stateless/count` | 当前固定 7 个内置插件 | 若新增独立 Fusion 主入口插件，改为 8，并更新 class import、独立性、priority 唯一和 mutex 对称；若只是复用现有入口，则不得改计数。 |
| `test_loop_engineering_config.py` 中 stop_when 默认值用例 | 当前实现会把非空 task 当作 stop_when，可能与显式 `loop_stop_when` 修复冲突 | 改为“显式 loop_stop_when 优先；只有未提供时才允许既有 task 回退”，并覆盖空字符串和项目配置优先级。 |
| `test_v4_facade_coverage.py`、`test_v3_integration.py` 中项目根缺失/task 缺失/task-file 缺失/mutex 用例 | 当前固定返回 1 | 仅当采用 §1.3 的“预检错误=2”时同步改为 2；若保留旧码 1，则维持 1，但必须与新增 CLI 码表一致。不得只改其中一处。 |
| `test_review_handler.py::test_h3` | 接受 retriable/fatal/success 任意结果 | 固定 checker 异常/文档路径无效时的结果；`test_h4` 的“无文档”应按新需求区分 needs_info 与 review skipped；H1/H2 补双轴和 evidence。 |

## 5. 禁止“mock 核心副作用”的验收规则

1. **单元测试可以 mock 外部边界**：LLM 传输、时钟、sleep、备份写入故障、git 命令超时。但必须明确测试对象，例如只测“备份失败时不调用 checkout”，不能据此宣称真实 Git 数据安全 E2E 通过。
2. **CLI 退出码映射测试可以 mock loop 返回值**：只能用于码表映射；TC-FUSION-005~009、015、055~059、069~072 必须走真实入口和真实产物。
3. **临时 Git 用例必须使用真实 git 二进制和临时仓库**：不得 patch `GitDriver.commit/rollback`、`subprocess.run` 后声称提交、回滚或用户文件保护通过。
4. **并发 claim 不得只测试 MagicMock 锁**：至少一组多线程和一组多进程真实读写同一 JSON；最终重新加载文件验证。
5. **E2E 唯一允许替换的是外部 LLM/gateway**：可以用伪 gateway 模拟宿主响应和确定性改文件，但不得 patch：
   - `_dispatch_via_claude_code` 后只验证“被调用”；
   - `VerifyHandler`、`FixHandler`、`ReviewHandler` 的核心判定；
   - `RalphLoopController`/`WorkflowLoopController` 的阶段推进；
   - `GitDriver.commit/rollback`；
   - `TaskListManager` 的 claim/状态持久化；
   - evidence 的 `os.replace`/原子写入。
6. 若真实宿主 LLM 不可用，E2E 报告应写“伪 gateway E2E”；真实 Claude/Trae 宿主冒烟单独标记为“真实宿主 smoke”。两者不得合并成“真实 LLM E2E 通过”。
7. 所有跳过必须显示原因。缺少 git、无法创建进程或没有真实宿主时，相关用例为 BLOCKED/SKIP，不得计为 PASS。

## 6. 可运行命令

以下命令在实现测试代码后执行；当前文档变更本身不运行测试，以免产生缓存或运行产物。

### 6.1 进入脚本目录

```bash
cd /Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts
```

### 6.2 先跑本次涉及的核心模块（标准库 unittest）

```bash
python3 -m unittest -v \
  tests.test_phase18_cli \
  tests.test_phase18_handlers \
  tests.test_phase18_loop_controller \
  tests.test_phase18_git_driver \
  tests.test_task_list_manager \
  tests.test_workflow_loop_controller \
  tests.test_loop_engineering_plugin \
  tests.test_v3_plugin_contract
```

新增测试建议按职责落入现有文件或新增 `test_fusion_cli.py`、`test_fusion_git_safety.py`、`test_fusion_task_lease.py`、`test_fusion_evidence.py`、`test_fusion_workflow_e2e.py`；具体文件由实现阶段创建，本计划不预创建。

### 6.3 跑相邻回归

```bash
python3 -m unittest -v \
  tests.test_phase18_autonomous_plugin \
  tests.test_phase18_integration \
  tests.test_phase18_run_state \
  tests.test_phase18_smart_confirmation \
  tests.test_loop_engineering_config \
  tests.test_loop_engineering_dispatch_adapter \
  tests.test_loop_engineering_kernel \
  tests.test_loop_engineering_scheduler \
  tests.test_review_handler \
  tests.test_doc_code_consistency_checker \
  tests.test_claude_code_subagent_adapter_prompt \
  tests.test_v3_dispatcher \
  tests.test_v3_integration \
  tests.test_v4_facade_coverage \
  tests.test_v4_cli_hot_reload
```

### 6.4 全量 scripts 测试

```bash
python3 -m unittest discover -s tests -t . -p 'test_*.py' -v
```

如环境已安装 pytest，可可选执行，不把 pytest 加入依赖：

```bash
python3 -m pytest tests/test_phase18_cli.py tests/test_phase18_handlers.py \
  tests/test_phase18_loop_controller.py tests/test_phase18_git_driver.py \
  tests/test_task_list_manager.py tests/test_workflow_loop_controller.py \
  tests/test_loop_engineering_plugin.py tests/test_v3_plugin_contract.py -q
```

### 6.5 既有分阶段回归入口

```bash
bash tests/scripts/run_phase18_unit.sh
bash tests/scripts/run_phase18_integration.sh
bash tests/scripts/run_phase18_regression.sh
bash tests/scripts/run_v3_plugin_tests.sh
bash tests/scripts/run_loop_engineering_tests.sh
```

需要完整 Phase 18 时再执行：

```bash
bash tests/scripts/run_phase18_all.sh
```

其中 E2E resume/safety 脚本若依赖真实宿主、特定平台或外部命令，必须检查输出中的 SKIP/BLOCKED，不能只看脚本最终汇总文案。

### 6.6 全量回归策略与准入

1. **提交前**：核心模块 + 相邻回归；所有 TC-FUSION P0 用例通过。
2. **合并前**：`scripts/tests` 全量 discovery + Phase18/V3/LoopEngineering 脚本；记录总数、失败、错误、跳过及原因，不沿用旧的“142 tests target”等硬编码数字。
3. **安装/全局契约**：根目录 `tests/scripts` 下的全局安装测试应在隔离 HOME 或一次性容器中运行，避免读写真实用户的 `~/.trae*`；不得为了全量绿而关闭路径安全断言。
4. **可选能力**：SU 浏览器、playwright、语义模型和真实宿主测试缺依赖时显式 SKIP；它们不能替代本次 Git/任务/evidence/八阶段核心 E2E。
5. **失败定位**：保留每个失败用例的 CLI 命令、退出码、run_dir、state.json、evidence manifest、Git status/show 和测试输出 tail。
6. **完成定义**：没有新增 unexpected failure；旧测试若因有意的行为修复而变化，必须在评审中逐条对应第 4 节；覆盖率数字不是通过依据，真实副作用断言才是。

## 7. 关键覆盖缺口与待冻结契约

以下缺口来自现有代码与需求描述之间的信息不完整，测试设计已给出保守基线，但实现前需要明确：

1. **旧入口退出码映射未统一**：正式 PRD 已确定 `0/1/2/4/130`，但 Ralph 的 `2=fatal、3=stop_when`、facade 的布尔压缩仍需架构师给出兼容映射；新八阶段入口必须严格执行 PRD 码表。TC-FUSION-002~004、058、079、084 依赖该裁决。
2. **脏区授权与所有权登记接口待冻结**：PRD 已明确默认停止、禁止自动 stash/reset/clean，显式授权后仍需路径所有权；待确定授权参数、冲突审批形态、非 Git 许可配置和跨 run 归属判定。
3. **自有路径的允许来源待细化**：plan/task outputs、gateway 改动清单和用户显式 allowlist 如何合并、如何处理重命名与删除，需要最小 ADR；否则 TC-FUSION-019~021、089 只能验证“非授权路径不提交/不写入”，无法确定完整允许集合。
4. **lease 存储与 fencing 协议未选定**：文件锁、CAS、锁超时、续租间隔和 attempts 规则需实现契约；测试固定“单主机/单运行、旧 token 不可写入”的外部行为，不预设具体锁实现。`failed/cancelled` 前置按 PRD 保持 blocked。
5. **Spec/Standards 输入和判定模型未明确**：需要确定 Standards 文档路径/规则格式、是否强制、缺失时 `needs_info` 还是 N/A，以及双轴报告 schema。
6. **八阶段 1-6 的 gateway 协议需统一**：结构化输出、产物路径、`needs_info` schema、各阶段角色名、reviewer 独立性和恢复点必须固定；否则伪 gateway 只能模拟文本，无法验证真实上下文和续跑。
7. **evidence 目录与保留策略尚未定义**：本计划假定位于 run_dir/evidence 并有 manifest；文件名、截断上限、保留周期、脱敏实现和是否同时写 docs/reports 需确认。
8. **真实 LLM 语义评审仍有不确定性**：D6、Spec 意图偏离、unverifiable 和 needs_info 的自然语言判断无法仅靠确定性单元测试保证。CI 使用确定性夹具和伪 gateway，发布前需补真实宿主 smoke 与误报/漏报抽样。
9. **外部 gateway 的命令强制点是最高外部依赖风险**：本进程可以包裹直接 subprocess，但无法自动拦截外部 agent 自带 shell。若 gateway 无工具白名单、审批回调或隔离执行，TC-FUSION-026/079 的 gateway 工具部分必须标 BLOCKED，且按 PRD 不得宣称危险命令需求完整完成或开放无人值守修复。
10. **D5 扫描边界待实现确认**：按 PRD，本次只让自有/变更代码中的未解决占位阻断，存量无关技术债单列；“已实现 TODO”的启发式误判仍需正反例抽样。
11. **当前尚无统一伪 gateway 夹具**：TC-FUSION-010~015、026、056~058、069~072、084、087 的落地前置是提供可记录请求、脚本化响应和确定性改文件的外部测试进程。
12. **本次仅交付测试设计**：未新增或修改任何测试代码，也未执行上述测试；当前文档中的“预期”是实现验收基线，不是已通过结果。覆盖索引只证明设计映射，不代表 19 条需求的 AC 已验证通过。
