# Engineering Fusion 最终验收报告

- 审查日期：2026-12-04
- 审查角色：产品经理 / 文档与验收审查
- 基线：`HEAD=35c2c87` + 当前未提交融合工作区；本报告不把该工作区描述为已提交版本
- 审查方式：只读对照 PRD、架构、测试计划、生产代码与测试；仅新增本报告
- 需求基线：`REQ-FUSION-001~019`，共 **65 条 AC**
- 结论口径：**已实现**＝代码与至少一个可定位自动化证据覆盖该 AC 的主要行为；**部分实现**＝只覆盖部分入口/子条件，或存在本报告列明的明确缺口；**未实现**＝主要行为缺失；**无法在本环境验证**＝依赖真实宿主、外部系统或非本机平台。环境受限的子项在“限制”中单独标注，不用 skip 冒充 pass。

> **总体结论：可有条件验收为“受控 gateway + 可解析真实测试 + 单主机/单运行、单 active worker”的最小真实纵切片。** 这里的 gateway 自动化证据是测试替身；生产传输复用现有 `ClaudeCodeSubAgentAdapter`，但真实宿主 LLM 端到端尚未在本环境验证。不得据此宣称无人值守、恶意 agent 安全、外部 shell 已受控、跨主机分布式互斥或全入口等价。

## 1. 验收统计

### 1.1 AC 总览（截至本次静态/定向审查）

| 状态 | 数量 | 说明 |
|---|---:|---|
| 已实现 | 48 | 主要行为有实现与测试证据；不代表真实 LLM 语义质量已验证 |
| 部分实现 | 17 | 存在入口差异、子条件缺失或仅能验证保守失败/等待 |
| 未实现 | 0 | 没有整条需求完全空白 |
| 无法在本环境验证（作为独立主状态） | 0 | 相关 AC 已按“部分实现”计，并在明细及限制中列明未验证子项 |
| **合计** | **65** | 与 PRD 一一对应 |

### 1.2 按需求统计

| REQ | AC 数 | 已实现 | 部分实现 | 主要扣分点 |
|---|---:|---:|---:|---|
| 001 | 4 | 2 | 2 | 独立 CLI 高级参数未完全等价；dry-run 仅不执行，不是完整演练计划 |
| 002 | 3 | 2 | 1 | 各入口 run_id/requirement 贯通程度不一，报告路径约束有例外 |
| 003 | 4 | 3 | 1 | 不可验证结果按设计不盲目 fix；“所有失败均进 fix”未按字面实现 |
| 004 | 3 | 2 | 1 | lifecycle 未消费 `--auto-commit`；loop-engineering 显式提交会失败 |
| 005 | 4 | 3 | 1 | 非 Git 归属仅能依据 agent 声明，无法发现未声明写入 |
| 006 | 3 | 3 | 0 | 精确 pathspec、空 index、恢复不 add 已覆盖 |
| 007 | 3 | 3 | 0 | 备份完整、哈希/index/HEAD 变化阻止回滚已覆盖 |
| 008 | 3 | 2 | 1 | 仅 Python 直接命令受控；外部 agent 自带 shell 未强制沙箱 |
| 009 | 3 | 3 | 0 | TaskItem 扩展、旧容器/未知字段/坏数据处理已覆盖 |
| 010 | 3 | 2 | 1 | 阶段级 requirement_ids 与逐 AC 映射不完整 |
| 011 | 5 | 4 | 1 | 同线程 flock 不可重入；仅承诺单主机/单运行 |
| 012 | 4 | 4 | 0 | 真实 rc/统计/输出复读、严格完成与测试替身标识已覆盖 |
| 013 | 3 | 2 | 1 | 独立 `run_workflow_loop.py` 未暴露全部主 CLI 高级参数 |
| 014 | 4 | 3 | 1 | 真实宿主 LLM 未测；已有文档由 gateway 校验的协议覆盖但语义未知 |
| 015 | 3 | 2 | 1 | requirement→用例映射主要由审查 agent/关键词承担，非确定性全覆盖 |
| 016 | 4 | 3 | 1 | D1-D6 与 requirement/AC 的结构化关联不均，D2/D5/D6 仍有启发式边界 |
| 017 | 3 | 1 | 2 | spec/AC 变化失效、SIGINT/取消收口未完整验证 |
| 018 | 3 | 2 | 1 | HMAC 不防同用户恶意改写；部分审计仍依赖普通日志/状态 |
| 019 | 3 | 2 | 1 | 历史证据不追认已覆盖，但部分旧 API 保持宽松兼容而非严格状态机 |
| **合计** | **65** | **48** | **17** | — |

## 2. 已实际执行的验证范围

### 2.1 本报告直接执行（Python 3.9.6，macOS）

工作目录除特别说明外均为 `scripts/`。

| 命令/范围 | 实际结果 |
|---|---|
| `python3 -m unittest discover -s tests -p 'test_fusion_*.py'` | **Ran 184 tests in 18.897s — OK** |
| `python3 -m unittest discover -s tests -p 'test_phase18_*.py'` | **Ran 259 tests in 9.056s — OK** |
| `python3 -m unittest tests.test_phase18_cli tests.test_phase18_handlers tests.test_phase18_loop_controller tests.test_phase18_git_driver tests.test_task_list_manager tests.test_workflow_loop_controller tests.test_loop_engineering_plugin tests.test_v3_plugin_contract` | **Ran 151 tests in 9.325s — OK** |
| `python3 -m unittest discover -s tests -p 'test_task_list_manager.py'` | **Ran 15 tests — OK** |
| `python3 -m unittest discover -s tests -p 'test_workflow_loop_controller.py'` | **Ran 8 tests — OK** |
| `python3 -m unittest discover -s tests -p 'test_review_handler.py'` | **Ran 12 tests — OK** |
| `python3 -m unittest discover -s tests -p 'test_doc_code_consistency_checker.py'` | **Ran 12 tests — OK** |
| `python3 -m unittest tests.test_loop_engineering_handoff` | **Ran 15 tests in 0.346s — OK**，含 `test_auto_commit_never_fakes_committed_count` |

上述集合有重叠，**不能相加为独立用例总数**。测试输出中的任务清单保存日志不属于失败。未执行完整 `scripts/tests` discovery、浏览器/SU E2E、全局安装测试、真实宿主 LLM 冒烟或 Python 3.8 解释器验证。

### 2.2 主代理最终回归汇总

最终执行环境为 macOS、Python 3.9.6，统一设置 `PYTHONPATH=scripts`。以下命令均从仓库根目录运行；不同测试集合存在重叠，不能把用例数相加。

| 范围 | 最终结果 |
|---|---|
| `python3 -m unittest discover -s scripts/tests -p 'test_fusion_*.py'` | **184 项通过，0 failure / 0 error**（最终一轮 18.643s） |
| 核心集合：phase18 handlers/loop/git/config/run_state、review、workflow、v3 plugin、handoff、Claude adapter prompt | **177 项通过，0 failure / 0 error**（W9 测试夹具补齐真实 Verify 摘要后） |
| `test_phase18_*.py` | **259 项通过**（角色修复阶段实测） |
| 其余旧模块分组 | **92 个模块中 90 个首次通过**；`test_loop_goal` 的 1 个 Python 3.10 API 测试已改为 3.8/3.9 兼容读取并复测通过；`test_goal_orchestrator` 单独复测 **75 项 / 121.119 秒通过**（首次 75 秒模块超时只是分组时限，不是测试失败） |
| `test_loop_goal` + `test_fusion_cli_wiring` + `test_loop_engineering_plugin` | **154 项通过，0 failure / 0 error**（11.610s） |
| `compileall -q scripts`、`git diff --check` | 均通过 |

**未执行**：一次性全仓 `unittest discover` 的完整长运行（此前在既有的 `test_performance_fingerprint` 多进程用例处停滞，已停止并改为分模块执行）、浏览器/SU E2E、全局安装测试、真实宿主 LLM 冒烟、Python 3.8 解释器运行。Python 3.8 仅完成 AST 语法兼容检查。

因此结论保持为**有条件验收**：本轮改动相关的单元、CLI、临时 Git/证据/恢复集成测试通过；不能据此宣称全仓所有 E2E、真实宿主或跨平台场景均已验证。

## 3. 65 条 AC 逐项验收

> 测试名均位于 `scripts/tests/`；代码路径均位于 `scripts/`，除特别写为 `docs/` 外。为控制篇幅，重复出现的测试文件在表中使用简称：
> **CLI**=`test_fusion_cli_wiring.py`，**GIT**=`test_fusion_git_security.py`，**TASK-C**=`test_fusion_task_contract.py`，**TASK-B**=`test_fusion_task_blockers.py`，**EVI-R**=`test_fusion_evidence_review.py`，**EVI-I**=`test_fusion_evidence_integrity.py`，**AUTO**=`test_fusion_autonomous_integration.py`，**LIFE**=`test_fusion_lifecycle_integration.py`。

### REQ-FUSION-001：CLI 退出码与参数真实生效

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 001-01 | 已实现 | `facade.py:77-90,371-378` 透传 `ctx.extra.exit_code`；`plugins/project_lifecycle.py:47-65`、`engineering/contracts.py:25-39` 固化 0/1/2/3/4/130。`CLI::TestExitCodeAndRouting.test_exit_codes_0_1_2_4_pass_through_main_compat`、`test_legacy_bool_result_maps_0_and_1`；`LIFE::test_03_test_failure_rolls_back_to_development_and_final_exit_1`、`test_02_needs_info_stops_with_4_without_completion`。 |
| 001-02 | 部分实现 | `cli/parser.py:287-470` 与 `plugins/project_lifecycle.py:285-317` 接入主要参数；`CLI::test_new_values_parse_and_max_iterations_alias`、`test_invalid_bounded_values_exit_2`、`test_doc_paths_and_test_command_reach_executor_contract` 覆盖解析和映射。但独立 `run_workflow_loop.py:398-458` 未暴露 `max-fix-attempts/max-review-rounds/review-base/standards-doc/auto-commit` 等全部高级参数，且空测试命令直到阶段 7 才等待，并非所有必需输入都在开发前预检。 |
| 001-03 | 已实现 | 默认命令已改为单一 unittest discovery（`run_workflow_loop.py:429-435`）；`engineering/lifecycle.py:1958-2058` 以 rc、failed、统计和空测试共同判定；`autonomous/handlers/verify_handler.py` 同样使用真实 rc 与有效计数。`LIFE::test_all_skipped_unittest_is_not_passed`、`test_partial_skipped_balances_total`；`EVI-I::test_real_unittest_subprocess_output_passes`。 |
| 001-04 | 部分实现 | `project_lifecycle.py:48-55` 明确 dry-run 不创建 run、不调用 agent/test，`LIFE::test_08_plugin_metadata_and_dry_run_do_not_complete` 证明不会 completed。但它是“不执行”的短路，不是 PRD 所述完整演练/计划预览；普通 facade dry-run 仍保留旧“模拟完成”提示，因此只算部分满足。 |

### REQ-FUSION-002：统一 project_root 与路径解析

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 002-01 | 已实现 | `engineering/lifecycle.py:2654-2703` 将文档/run 路径锚定 root；`project_lifecycle.py:101-135,213-224` 统一 run/task store；测试 cwd 为 root（`lifecycle.py:1911-1917`）。`LIFE::test_01_success_real_cli_run_id_and_no_commit`、`test_01b_tasklist_file_is_imported_and_executed`；跨 cwd 的真实 CLI 场景见 `AUTO` 与 `LIFE` 的项目根 fixture。 |
| 002-02 | 已实现 | `engineering/lifecycle.py:1806-1825,1911-1925` 固定测试 cwd；`GitDriver` 所有命令使用 `git -C repo_root`（`git_driver.py:1387-1430` 附近）；Dev/Fix context 传入真实 root。`AUTO::test_dev_and_fix_context_separate_run_and_execution_ids`、`test_dev_and_fix_receive_acceptance_requirements_and_failure_rc`；`GIT` 路径逃逸用例。 |
| 002-03 | 部分实现 | lifecycle 使用同一 `run_id` 贯穿 controller/store/review（`workflow_loop_controller.py:336-349,568-624`；`LIFE::test_01_success_real_cli_run_id_and_no_commit`），Ralph/Loop Engineering 也补了显式 ID（`CLI::test_kernel_uses_explicit_run_id_for_events`）。但旧 `run_workflow_loop.py:273` 的 legacy executor 仍生成临时 `workflow-loop-<iter>`；阶段结果本身没有统一 `requirement_ids` 字段，报告中也仍可能写 `docs/reports`，因此“所有入口/报告路径完全一致”未达成。 |

### REQ-FUSION-003：Dev/Fix 上下文与 verify→fix

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 003-01 | 已实现 | `autonomous/handlers/dev_handler.py:112-160`、`fix_handler.py:140-225` 构造 run/task/req/AC/失败证据；`dispatch/legacy.py` 支持合并 `extra_context`。`AUTO::test_dev_and_fix_context_separate_run_and_execution_ids`、`test_dev_and_fix_receive_acceptance_requirements_and_failure_rc`；`LIFE::test_09_gateway_preserves_fields_and_parses_trailing_questions`。 |
| 003-02 | 部分实现 | `loop_controller.py:613-624,672-787` 实现有界 verify→fix→reverify，原始 rc/output/evidence 进入 fix。`AUTO::test_fix_reverify_bounded_and_fix_failure_not_reverified` 覆盖。可是 `_can_auto_fix`（同文件 949-961）只允许 `test_returncode_nonzero/test_failed_count`；0 测试、不可解析、超时等 unverifiable 明确不自动 fix。这是较原 PRD“不可验证也可修复”更保守的安全口径，故标部分实现。 |
| 003-03 | 已实现 | 同轮 fix 后必走 verify，失败指纹、总次数、无 diff 短路和最终证据均有实现；`AUTO::test_fix_reverify_bounded_and_fix_failure_not_reverified`、`LIFE::test_fix_attempts_bounded_and_task_remains_incomplete`、`test_03_test_failure_rolls_back_to_development_and_final_exit_1`。 |
| 003-04 | 已实现 | `engineering/contracts.py:223-241` 明确 success 只代表 transport；`EvidenceStore.verify_task_completion` 要求真实测试证据；`AUTO::test_real_passed_evidence_completes_and_agent_success_alone_does_not`、`test_forged_evidence_cannot_complete_task`；`LIFE::test_strict_completion_evidence_rejects_forged_and_wrong_attempt`。 |

### REQ-FUSION-004：默认 no-commit、禁止 push

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 004-01 | 已实现 | `autonomous/config_loader.py:58-60` 与 `engineering/contracts`/CLI 默认均 false；Ralph 成功分支仅在 `auto_commit` 时提交（`loop_controller.py:327-335`）。`AUTO::test_default_success_does_not_stage_or_commit`；`CLI::test_stop_when_precedence_and_no_commit_default`、`test_auto_no_commit_wins_over_auto_commit`、`test_help_states_no_commit_default`。 |
| 004-02 | 部分实现 | Ralph 已有 `_commit_owned_paths`、提交前审计及 `commit_paths`，`AUTO::test_auto_commit_uses_only_explicit_changed_paths` 覆盖。但 **lifecycle 插件没有读取/消费 `auto_commit`，也没有调用 `commit_paths`**，主 `--project-full-lifecycle --auto-commit` 实际仍不提交；loop-engineering 显式请求时以 `auto_commit_unavailable` 退出 1（`plugins/loop_engineering.py:192-203`）。因此“所有入口显式开启均可安全本地提交”不成立。 |
| 004-03 | 已实现 | 生产代码未发现自动 push/PR 调用；`smart_confirmation.py:438,903-904` 将任何 `git push` 列为 DENY，`GIT::test_dangerous_commands_denied_with_fingerprint` 覆盖。`README/SKILL` 的旧“自动提交”宣传尚未在本轮允许修改，故迁移文档完整性另见 019-03；不影响代码无隐式 push 的结论。 |

### REQ-FUSION-005：Git 脏区与非 Git 预检

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 005-01 | 已实现 | `GitDriver.preflight`（`git_driver.py:226-397`）区分 staged/unstaged/untracked/rename，默认 `dirty_worktree`；`LIFE::test_07_dirty_git_preflight_returns_2_before_run`、`AUTO::test_dirty_and_non_git_preflight_block_before_dev_or_tests`、`GIT::test_default_dirty_worktree_stops_without_mutation`。 |
| 005-02 | 已实现 | allow-dirty 保存原始 baseline/protected paths；冲突等待、恢复后同 run 继续。`GIT::test_allow_dirty_saves_baseline_and_records_rename`；`LIFE::test_10_protected_baseline_write_waits_and_does_not_complete`、`test_12_answers_resume_same_run_at_development`。注意：测试先恢复用户文件，并非授权 agent 覆盖原用户修改。 |
| 005-03 | 已实现 | baseline 记录 HEAD、index hash、路径哈希和状态，未发现自动 stash/reset/clean；`GIT::test_baseline_file_does_not_appear_as_unexpected_changed_path`、`test_existing_staged_content_blocks_commit`。提交时已有 staged 内容默认停止，以保护用户索引。 |
| 005-04 | 部分实现 | `preflight` 默认拒绝非 Git，`allow_non_git` 后禁用 Git 写操作（`git_driver.py:245-266,1145-1149`）；`GIT::test_non_git_default_denies_and_allow_non_git_disables_writes`、`AUTO::test_non_git_mode_runs_without_changed_paths_since` 覆盖。但 `lifecycle.py:1430-1463` 明确标注非 Git **只能校验 agent declared paths，无法发现未声明写入**，所以“受限写入”与防越界只是声明级，不是文件系统沙箱。 |

### REQ-FUSION-006：禁止 `add -A` 卷入用户改动

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 006-01 | 已实现 | `add_all()` 已变为 `add_all_disabled`（`git_driver.py:746-756`），`commit_paths` 仅处理精确普通文件且拒绝目录/空 paths/已有 staged 内容。`GIT::test_commit_without_paths_requires_explicit_paths`、`test_commit_paths_excludes_user_unstaged_and_untracked`、`test_directory_path_is_rejected_instead_of_recursive_add`、`test_existing_staged_content_blocks_commit`。 |
| 006-02 | 已实现 | `restore_uncommitted` 只校验/恢复清单并保留索引，不再 `add_all`；`GIT::test_restore_verifies_and_does_not_stage`。 |
| 006-03 | 已实现 | `normalize_repo_paths` 拒绝绝对路径、`..`、符号链接逃逸和 `.git`，Git pathspec 位于 `--` 后并启用 literal pathspec；`GIT::test_path_escape_absolute_dotdot_symlink_and_git_are_rejected`、`test_leading_and_trailing_spaces_are_literal_filename`、`test_renamed_unicode_path_is_parsed_with_nul_records`。 |

### REQ-FUSION-007：备份完整验证前禁止 rollback

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 007-01 | 已实现 | `snapshot_paths` 记录 run/task/status/path/size/sha256/time/head/index，临时目录发布前复读 manifest 与全部哈希（`git_driver.py:936-1093`）。`GIT::test_snapshot_manifest_and_rollback_only_explicit_tracked_paths`。 |
| 007-02 | 已实现 | 任一读取/复制/目录/manifest/哈希失败均不进入 checkout；回滚前还校验 HEAD、index 和相关工作树是否变化。`GIT::test_missing_source_fails_snapshot_and_rollback`、`test_snapshot_directory_failure_prevents_rollback`、`test_tampered_backup_hash_blocks_checkout`、`test_rollback_without_safe_manifest_preserves_worktree`。 |
| 007-03 | 已实现 | 只允许本实例成功登记的 manifest 和明确 tracked paths，禁止全仓 checkout，不删除 untracked；`GIT::test_unregistered_rollback_path_blocks_entire_checkout`、`test_snapshot_manifest_and_rollback_only_explicit_tracked_paths`、`test_restore_verifies_and_does_not_stage`。当前主循环失败时默认保留现场，不主动 rollback，进一步降低风险。 |

### REQ-FUSION-008：危险命令门禁进入真实执行链

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 008-01 | 已实现 | `SafeCommandRunner.run` 在 `subprocess` 前执行 DENY/ASK 判定并使用 `shell=False`（`smart_confirmation.py:1253-1360`）；Verify/Handoff/Lifecycle/Checker 预检已接线。`GIT::test_safe_runner_blocks_deny_and_ask_before_subprocess` 验证未启动，而非只测分类；`test_dangerous_commands_denied_with_fingerprint`、`test_shell_controls_and_unknown_commands_fail_closed` 覆盖多类危险形态。 |
| 008-02 | 已实现 | ASK 需绑定 command hash、run/task/cwd/purpose 的审批；无审批进入 waiting，DENY 不可批准。`GIT::test_valid_approval_allows_only_same_command_run_task_and_cwd`；`LIFE::test_13_command_approval_resumes_at_test_verification`、`test_waiting_requires_real_approval_not_answers_alone`；`AUTO::test_ask_without_approval_waits_and_deny_fails`。 |
| 008-03 | 部分实现 | 直接命令有授权审计；但 `project_lifecycle.py:204-210` 自行记录 `external_agent_shell_ungated=True`，`LIFE::test_external_shell_boundary_is_persisted_in_state_and_report` 也只验证边界被披露。**外部 agent 自带 shell 没有被禁用、沙箱或证明经过同一门禁**，因此本 AC 的外部 gateway 部分无法验证，也不能开放无人值守自动修复。 |

### REQ-FUSION-009：扩展 TaskItem 并兼容旧数据

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 009-01 | 已实现 | `task_list_manager.py:439-468` 包含全部指定字段及 attempt/spec/ownership 扩展；旧 item/list 缺省按 v1 迁移。`TASK-C::test_v1_minimal_item_migrates_and_unknown_fields_survive`。 |
| 009-02 | 已实现 | 原字段保留，新增 FAILED/NEEDS_INFO/WAITING_FOR_USER（同文件 55-66），旧五状态仍接受；依赖在 `__post_init__` 取并集。`TASK-C::test_legacy_containers_and_status_priority_aliases`、`test_legal_and_illegal_transitions_leave_disk_unchanged`。 |
| 009-03 | 已实现 | 未知字段进入 `extra.unknown_fields`，高版本/混版/重复 ID/坏类型 fail closed，损坏 JSON 保留原字节。`TASK-C::test_unknown_high_version_and_mixed_item_version_fail_closed`、`test_duplicate_ids_and_bad_types_do_not_drop_tasks`、`test_corrupt_json_keeps_original_bytes`。 |

### REQ-FUSION-010：统一 spec、requirement 与 evidence

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 010-01 | 部分实现 | TaskItem 有 `run_id/requirement_ids/spec_refs/requirement_evidence`，生命周期会拒绝空 requirement ID（`lifecycle.py:1564-1591`；`LIFE::test_synthetic_requirement_id_is_rejected_not_backfilled`、`TASK-B::test_empty_requirement_blocks_claim_with_explicit_error`）。但 **StageExecutionResult 没有 requirement_ids 字段**，规划/测试阶段结果未逐项携带；`requirement_evidence` 也未强制覆盖每条 AC。故“每个阶段结果与每条 AC 均关联”只部分达成。 |
| 010-02 | 已实现 | `EvidenceRecord`（`contracts.py:340-373`）含 evidence/run/task/attempt/stage/kind/time/command/rc/output/hash 等；`EvidenceStore` 原子写 JSON/输出并签名。`EVI-R::test_atomic_json_roundtrip_and_no_temp_files`、`test_concurrent_append_gives_unique_sequential_ids`、`EVI-I::test_tampered_events_statistics_and_identity_rejected`。producer/agent 类型主要在 metadata，而非独立字段，不影响本 AC 的主要定位能力。 |
| 010-03 | 已实现 | 证据按 attempt/sequence 追加，verdict 保存 raw evidence 与 hash；重试/复审不覆盖历史原文。`EVI-R::test_same_diff_and_document_hashes_reuse_verdict`、`test_tampered_passed_verdict_cannot_be_reused_without_raw_evidence`；`LIFE::test_12_answers_resume_same_run_at_development`。但 spec/AC 改变后的主动失效另见 017-03。 |

### REQ-FUSION-011：原子 claim/lease、frontier、环检测

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 011-01 | 已实现 | `frontier_snapshot/claim_next` 对 pending、依赖并集、证据、需求 ID、attempts、租约和确定性排序做处理。`TASK-C::test_frontier_order_agent_filter_and_cancelled_upstream`、`test_frontier_separates_waiting_in_progress_and_expired`、`TASK-B::test_dependency_requires_real_record_and_same_run`。 |
| 011-02 | 已实现 | 事务内重读、revision CAS、flock、唯一 token、到期回收和 fencing 已实现；`TASK-C::test_threads_claim_same_task_exactly_once`、`test_processes_claim_same_task_exactly_once`、`test_renew_expiry_reclaim_and_old_token_rejected`、`test_complete_idempotent_only_with_valid_token_and_revision`。 |
| 011-03 | 部分实现 | 临时文件 + fsync + `os.replace` 与跨进程 flock 已验证（`TASK-C::test_atomic_replace_failure_leaves_old_json_and_releases_lock`、`TASK-B::test_flock_file_remains_after_transaction_and_process_exit`）。但进程内锁是普通 `threading.Lock`（`task_list_manager.py:1293-1297,1571-1589`），**同线程事务不可重入**，嵌套 `transact` 会等待超时；且 `fcntl.flock` 不支持 Windows，多 worker/跨主机未验证。按 PRD 的单主机/单运行范围可验收，不能扩大解释。 |
| 011-04 | 已实现 | `validate_dependencies` 检查缺失、自依赖和环路径；`depends_on ∪ blocked_by`，冲突按并集保守处理并留迁移标记；failed/cancelled 不放行。`TASK-C::test_union_dependencies_missing_self_and_cycles`、`test_frontier_order_agent_filter_and_cancelled_upstream`。 |
| 011-05 | 已实现 | 严格 claim 会调用 evidence registry 验证前置完成证据；旧 v1 completed 不解锁。`TASK-B::test_dependency_requires_real_record_and_same_run`、`test_arbitrary_string_and_forged_record_cannot_complete`、`TASK-C::test_legacy_direct_completion_does_not_unlock_strict_claim`、`test_release_requeue_invalidates_token_and_exhaustion_fails`。 |

### REQ-FUSION-012：真实证据才能判断成功

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 012-01 | 已实现 | `parse_test_output` 要求统计平衡；通过要求 rc=0、failed=0、passed>0、total>0，skipped 不冒充 passed（`lifecycle.py:85-115,1958-2001`；`evidence.py:1069-1186`）。`EVI-I::test_real_unittest_subprocess_output_passes`、`test_real_pytest_subprocess_output_passes`、`test_empty_output_and_only_pass_rejected`。 |
| 012-02 | 已实现 | 空命令、未启动、超时、非零、全 skip、0 测试、统计不平和输出不可解析均不能通过；`LIFE::test_06_zero_tests_wait_4_without_approval`、`test_06c_all_skipped_run_level_tests_do_not_pass`、`AUTO::test_run_level_no_tests_approval_does_not_complete_ac_ticket`。 |
| 012-03 | 已实现 | 严格完成校验 run/task/attempt/token、输出 hash、测试统计与原文一致性；无 diff 必须有审查/用户批准证据。`TASK-C::test_completion_requires_real_reference_or_explicit_user_approved_na`、`AUTO::test_real_passed_evidence_completes_and_agent_success_alone_does_not`、`LIFE::test_06b_approve_no_tests_does_not_complete_unverified_task`。 |
| 012-04 | 已实现 | 生产 `engineering/` 未导入测试 mock；gateway 通过显式注入，测试替身仅在测试文件/`ctx.extra.gateway`。报告与 evidence 可区分 `gateway=claude_code`、测试适配器及真实子进程 test 记录。`EVI-R::test_agent_result_from_adapter_mapping`、`LIFE::test_01_success_real_cli_run_id_and_no_commit` 的 FakeAdapter 仅位于测试模块。 |

### REQ-FUSION-013：`--project-full-lifecycle` 接入控制器

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 013-01 | 已实现 | 插件已注册并由 `matches` 匹配，`run()` 构造 `WorkflowLoopController` 与 `LifecycleStageExecutor`。`LIFE::test_01_success_real_cli_run_id_and_no_commit`、`test_08_plugin_metadata_and_dry_run_do_not_complete`；`CLI::test_lifecycle_task_exemption_reaches_plugin`。 |
| 013-02 | 部分实现 | 独立 CLI 默认复用 `ProjectLifecyclePlugin`（`run_workflow_loop.py:475-494`），主要 root/test/run_id/exit 语义一致；`LIFE::test_08b_standalone_workflow_cli_uses_real_lifecycle_and_project_root` 覆盖主路径。但 001-02 所列高级参数未完全等价，且独立 CLI 仍保留 `--legacy-doc-executor` 隐藏兼容路径；该路径明确允许旧假成功，不能用于生产验收。 |
| 013-03 | 已实现 | lifecycle 与 autonomous/loop-engineering/multi-goal 等互斥，facade 将其纳入长任务；`CLI::test_lifecycle_conflict_is_precheck_2`、`test_lifecycle_resume_does_not_activate_autonomous_mutex`、`test_lifecycle_doc_flags_outside_lifecycle_are_rejected`。parser help 已改为八阶段工程/审查口径，未再写“发布评审”。 |

### REQ-FUSION-014：阶段 1-6 真实 gateway 与 needs_info

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 014-01 | 已实现 | `_STAGE_AGENTS` 映射五角色，阶段 1-5 均调用 `_invoke_agent`，阶段 6 走 task claim/gateway；请求含 run/stage/root/前序文档/需求/证据。`LIFE::test_09_gateway_preserves_fields_and_parses_trailing_questions`、`test_01_success_real_cli_run_id_and_no_commit` 统计各阶段请求；`AUTO::test_dev_and_fix_context_separate_run_and_execution_ids`。这里的“真实”指真实 gateway 调用链，不是真实 LLM 已验证。 |
| 014-02 | 已实现 | 阶段产物必须由 payload 给出且文件非空，既有文件存在不再足够（`lifecycle.py:659-688`）；UI N/A 必须有理由。`LIFE::test_01b_tasklist_file_is_imported_and_executed`、`test_09_gateway_preserves_fields_and_parses_trailing_questions`；已有 PRD 复用仍经 agent 校验/产物确认。 |
| 014-03 | 已实现 | 结构化 trailing JSON `needs_info`、空 requirement、命令审批和所有权冲突均进入 waiting；controller 以 4 停止且不回退。`LIFE::test_02_needs_info_stops_with_4_without_completion`、`test_12_answers_resume_same_run_at_development`、`test_10_protected_baseline_write_waits_and_does_not_complete`。并非所有“关键规格缺失”都能被确定性识别，语义识别仍依赖 reviewer。 |
| 014-04 | 部分实现 | gateway 失败/超时返回失败而非伪造产物（`lifecycle.py:597-618`），`LIFE::test_01c_gateway_failure_does_not_count_as_stage_success` 覆盖测试替身故障；answers 同 run 恢复有测试。**真实 Claude/Trae 宿主的请求、超时、结构化 questions 和 resume 尚未做环境内冒烟**，因此真实宿主兼容性无法确认。 |

### REQ-FUSION-015：阶段 7 真实测试与需求证据

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 015-01 | 已实现 | 测试 evidence 保存 command/cwd/rc/起止时间/统计/output hash；`LIFE::test_01_success_real_cli_run_id_and_no_commit`、`EVI-R::test_base_diff_committed_change_and_untracked_snapshot` 及 `EVI-I` 真实 subprocess 用例。完整 stdout/stderr 写受控输出文件，报告保留 tail。 |
| 015-02 | 部分实现 | D3 会读取 checker 的 `uncovered_features`，无功能映射时标 unverifiable（`lifecycle.py:2591-2607`）；Spec/Standards agent 可检查 requirement/AC。但没有看到独立、确定性的“测试设计 requirement→用例映射”数据结构被逐 AC 强制核验，主要依赖文档解析和审查输出。`LIFE::test_synthetic_requirement_id_is_rejected_not_backfilled` 证明不伪造 ID，不等于覆盖映射完整。 |
| 015-03 | 已实现 | 测试失败会重开阶段 7/相关任务并保留前次 evidence，外层回退与最终非零退出已验证。`LIFE::test_03_test_failure_rolls_back_to_development_and_final_exit_1`、`test_fix_attempts_bounded_and_task_remains_incomplete`、`AUTO::test_failed_first_verify_evidence_is_replaced_by_passed_completion_set`。后续通过不会删除失败历史。 |

### REQ-FUSION-016：D1-D6 + Spec/Standards 独立评审

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 016-01 | 部分实现 | `_deterministic_dimensions` 输出 D1-D6，缺解析项时多项为 unverifiable，证据 ID 回填（`lifecycle.py:2482-2651`）；`EVI-R::test_dimension_fail_and_critical_unverifiable_block`、`LIFE::test_04_p1_on_either_axis_blocks_and_rolls_back` 覆盖阻断。但 `add()` 的 `requirement_ids` 均未实际传入，D1-D6 与具体 requirement/AC 的结构化关联不完整；D2 被设为非 critical，D5/D6 仍依赖启发式解析。 |
| 016-02 | 已实现 | `ReviewService._review_axis` 分别以 `spec`、`standards` 调用 gateway，使用独立 fresh context 和原始 evidence；缺文档默认 na_pending，显式用户 N/A 才通过。`EVI-R::test_two_axes_use_fresh_contexts_and_write_raw_evidence`、`test_wrong_review_type_is_rejected_and_retry_can_succeed`、`test_missing_spec_waits_and_explicit_na_is_recorded`。真实 LLM 的审查质量不在本测试证明范围。 |
| 016-03 | 已实现 | 聚合要求 D1-D6、双轴、测试和 evidence 同时满足；P0/P1 阻断，非法 JSON/缺 verdict 不放行。`EVI-R::test_p1_blocks_and_p2_p3_do_not`、`test_bad_json_retries_once_then_unverifiable`、`test_tampered_verdict_cannot_hide_raw_blocking_finding`；`LIFE::test_04b_standards_p1_also_blocks`。 |
| 016-04 | 已实现 | gap 带 dimension/severity/evidence/suggestion/rollback target；`RollbackStrategy` 保留 D1/D2/D4/D5/D6→开发、D3→测试；review round 和外层迭代均有上限。`LIFE::test_03_test_failure_rolls_back_to_development_and_final_exit_1`、`test_04_p1_on_either_axis_blocks_and_rolls_back`；`test_workflow_loop_controller.py` W 系列。规格冲突进入 needs_info 的协议存在，但“自动识别所有错误规格”仍依赖 agent，不能保证。 |

### REQ-FUSION-017：状态机、等待与恢复

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 017-01 | 已实现 | `RunState` schema v2 支持 preflight/running/waiting/completed/failed/cancelled（`run_state.py:34-71,232-331`）；TaskList 严格迁移和非法跃迁/旧 token 拒绝已测。`AUTO::test_run_state_v1_migration_and_waiting_resume`、`TASK-C::test_legal_and_illegal_transitions_leave_disk_unchanged`。 |
| 017-02 | 部分实现 | 阶段、claim、心跳、等待和 evidence 大多持久化；`LIFE::test_12_answers_resume_same_run_at_development`、`test_lease_heartbeat_stops_after_renew_failure`、`test_run_state_id_mismatch_and_corruption_do_not_reset` 覆盖。但没有逐项验证“每次回退/取消均有独立持久事件”，进程被强杀后的恢复只覆盖锁释放和租约机制，不覆盖任意阶段中断点。 |
| 017-03 | 部分实现 | answers 按 question/task 绑定并消费归档，审批与答案分离，同 run 恢复已验证；`LIFE::test_answers_are_question_bound_and_consumed_immediately`、`test_waiting_requires_real_approval_not_answers_alone`。**未发现“答案改变需求/AC 后提升 spec hash 并使旧 requirement evidence 失效”的完整实现或测试**；也未验证 SIGINT/用户取消后的 130 与“不再启动新动作”。`mark_cancelled/EXIT_CANCELLED` 存在，但生命周期主流程未见完整 KeyboardInterrupt 收口。 |

### REQ-FUSION-018：安全审计、脱敏与失败关闭

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 018-01 | 已实现 | Evidence/Git/RunState 记录 run/task/attempt/stage、HEAD/index、路径所有权、备份、授权、commit 等；`EVI-R::test_base_diff_committed_change_and_untracked_snapshot`、`GIT::test_valid_approval_allows_only_same_command_run_task_and_cwd`、`LIFE::test_11c_git_fix_outside_write_preserves_worktree_and_blocks`。requirement_ids 在 task/gateway 中存在，但并非每条审计记录都强制非空。 |
| 018-02 | 已实现 | `evidence.py:63-82,288-335` 提供 secret assignment/bearer 等脱敏与输出 tail/2 MiB 截断；`EVI-R::test_redacts_secrets_and_truncates_output_tail`。脱敏是模式匹配，不能保证识别所有秘密格式，也不能替代不把秘密放入命令行/环境的运维要求。 |
| 018-03 | 部分实现 | 关键 commit/evidence 写失败会阻止操作，证据 key 缺失/损坏 fail closed（`EVI-I::test_missing_key_fails_closed_without_rebuild`、`test_tampered_events_statistics_and_identity_rejected`）。但 **每 run HMAC 密钥 `.evidence-key` 与数据位于同一用户可读 run_dir**（`evidence.py:369-442`），只能发现意外损坏/普通篡改，不能防止同用户恶意 agent 同时改记录和密钥；审计覆盖也未达到所有普通日志/外部 gateway 动作。 |

### REQ-FUSION-019：兼容迁移与参数合同

| AC | 状态 | 代码/测试证据与审查结论 |
|---|---|---|
| 019-01 | 已实现 | 原 `TaskListManager` API 保留；旧 15 项测试通过。`TASK-C::test_v1_minimal_item_migrates_and_unknown_fields_survive`、`test_legacy_containers_and_status_priority_aliases` 验证新增字段和旧容器。严格新路径使用严格状态机，旧 `update_task_status` 为兼容保留宽松行为，不会被新 claim 当作有效证据。 |
| 019-02 | 已实现 | 旧 flag 可解析，新参数有界校验，lifecycle resume 可单独激活入口；`CLI::test_new_values_parse_and_max_iterations_alias`、`test_lifecycle_resume_does_not_activate_autonomous_mutex`、`test_invalid_auto_stage_order_returns_1`。不支持的 confirm mode 会显式返回 2（`test_unsupported_confirm_mode_returns_2`），不再静默忽略。独立 CLI 参数差异仍按 001-02/013-02 扣分，不重复扣本 AC。 |
| 019-03 | 部分实现 | `auto_commit` 默认 false、help 明示 no-commit，旧无 evidence completed 不解锁（`CLI::test_help_states_no_commit_default`、`TASK-C::test_legacy_direct_completion_does_not_unlock_strict_claim`）。但本轮未允许更新 README/SKILL/CONFIGURATION 等用户文档，旧“自动提交/发布评审”表述可能仍在；也没有完整的迁移说明文档。代码兼容已实现，用户可见迁移说明未闭环。 |

## 4. 必须保留的诚实限制

以下限制是交付结论的一部分，不能从 README、release note 或最终汇报中省略：

1. **非 Git 归因是声明级。** `lifecycle.py:1430-1463` 只检查 agent 声明的 changed/allowed paths，无法发现未声明的实际文件写入；“允许非 Git”不等于文件系统沙箱。
2. **外部 agent shell 未强制沙箱。** Python 的 `SafeCommandRunner` 只包住本进程发起的测试/lint/Git 等命令。外部 gateway/宿主 agent 自己启动的 shell、Git 或文件工具没有被本报告证明受控；不能声称危险命令已在所有执行路径闭环。
3. **HMAC 不防同用户恶意 agent。** 每 run 密钥与证据在同一用户可访问目录，能提高意外损坏和低成本篡改的发现能力，但同用户进程可同时读取/重写密钥与记录，不构成对抗恶意 agent 的签名/不可抵赖审计。
4. **Python 3.8 仅做了 AST/语法兼容审查，未用 3.8 解释器执行。** 本次实际版本为 3.9.6；架构声明的 3.8+ 仍需真实 3.8 环境回归。
5. **真实宿主 LLM 未测。** 融合 E2E 使用测试替身 gateway；生产 adapter 的真实 Claude Code/Trae 宿主调用、结构化 needs_info、request_id/超时和审查质量均需单独 smoke。
6. **分布式/多 worker 未验证。** 已测同机多进程 claim、revision CAS、lease/fencing；未测 NFS、多主机时钟、网络文件系统或分布式锁。当前仅承诺单主机、单 run、单 active worker 的安全推进。
7. **loop-engineering 显式 auto_commit 会失败。** 因没有安全 commit API，插件以 `auto_commit_unavailable`、退出 1 结束且 `committed_count=0`，不会假报提交（`plugins/loop_engineering.py:192-203`；`test_loop_engineering_handoff.py::test_auto_commit_never_fakes_committed_count`）。默认 no-commit 可运行。
8. **独立 `run_workflow_loop.py` 高级参数不完全等价。** 它复用主插件，但 parser 未暴露全部 lifecycle 参数；`--legacy-doc-executor` 仍是显式隐藏的旧行为，不应在生产或验收中使用。
9. **`whitelist-only` / `blacklist-only` 确认模式显式不支持。** `CLI::test_unsupported_confirm_mode_returns_2` 证明会失败关闭；当前只支持安全策略下的 `smart`，未知/ASK 命令不能靠 blacklist-only 变成可执行。
10. **P2 flock 同线程不可重入。** 进程内普通 Lock + 同线程嵌套事务会等待超时；调用方不得在 `transact` mutator 内再次调用同一 tasklist 的事务 API。Windows 无 `fcntl.flock`，跨平台写操作被禁用。
11. **lifecycle 的 `--auto-commit` 尚未兑现。** 主八阶段入口即使显式传该 flag，也没有提交实现；默认 no-commit 不受影响。Ralph 的显式精确路径提交只在其自身入口和满足空用户 index/所有权/审计时可用。
12. **spec/AC 变更后的证据失效与取消收口未完整验证。** 同一 run 的答案恢复可用，但需求变更后的 spec 版本提升、旧证据自动失效，以及 SIGINT/用户取消的 130 完整链路仍需补齐。
13. **D1-D6 与语义审查存在解析/误报边界。** 确定性 checker 的符号、关键词、TODO 实现判断不能证明所有 AC、集成和文档意图；D2 非 critical、D5 只阻塞 owned/changed 代码。Spec/Standards 双轴降低风险但仍可能误判，需要真实项目抽样。
14. **全仓 E2E 与一次性完整 discovery 未全部执行。** 主代理已完成分组回归、核心回归和 Goal Orchestrator 单独复测；浏览器/SU、全局安装、真实宿主和外部工具测试仍未覆盖，详见 §2.2。

## 5. 用户使用方式与风险

### 5.1 推荐：默认 no-commit 的八阶段运行

```bash
cd /path/to/TraeMultiAgentSkill

python3 scripts/trae_agent_dispatch_v2.py \
  --project-root /path/to/target-project \
  --project-full-lifecycle \
  --task "实现一个可验收的小功能" \
  --tasklist-file /path/to/tasks.json \
  --test-command "python3 -m unittest discover -s tests -p 'test_*.py'" \
  --spec-doc docs/SPEC.md \
  --standards-doc docs/spec/CONSTITUTION.md
```

说明：

- 默认 **不 stage、不 commit、不 push**；代码和运行证据保留在工作区/`.gnhf/runs/<run_id>/`。
- `--tasklist-file` 可选，但复杂任务建议提供带真实 `requirement_ids`、AC、`allowed_paths` 的 TaskList，避免阶段 5 自动分解出不可执行票据。
- `--spec-doc` / `--standards-doc` 缺失且未提供显式 N/A 批准时，通常进入退出码 4，而不是静默通过。
- 测试命令应是无 shell 控制符、可直接 argv 执行的真实测试命令；含 `||`、管道、变量展开等可能进入 ASK，需要审批。
- 若已有 PRD/架构/测试计划，可传 `--prd-path`、`--architecture-path`、`--test-plan-path`；它们是 gateway 的输入，不等于跳过阶段。

也可使用独立入口（高级参数较少）：

```bash
python3 scripts/run_workflow_loop.py \
  --project-root /path/to/target-project \
  --task "实现一个可验收的小功能" \
  --max-iterations 3 \
  --test-command "python3 -m unittest discover -s tests -p 'test_*.py'"
```

### 5.2 同 run 恢复、answers 与 approvals

```bash
# 恢复等待中的 lifecycle run；不需要重新创建 run_id
python3 scripts/trae_agent_dispatch_v2.py \
  --project-root /path/to/target-project \
  --lifecycle-resume r-xxxxxxxxxxxx
```

在 `<run_dir>/answers.json` 写入按 task/question 绑定的答案：

```json
{
  "task_id": "task-xxxxxxxxxxxx",
  "answers": {
    "question-id": "补充后的真实需求或接口约束"
  }
}
```

命令审批写入 `<run_dir>/approvals.json`（也可用主 CLI 的 `--approval-file` 指定单独文件）。审批必须绑定命令 SHA-256、run_id、task_id、cwd、purpose（测试目的需一致）和批准人；只回答业务问题不等于批准危险/未知命令。答案和审批会被消费并归档，不能复用为其他命令或任务的永久通行证。

### 5.3 脏工作区与非 Git 项目

```bash
# 仅在确认已有改动与本任务不重叠、且理解归属限制后使用
python3 scripts/trae_agent_dispatch_v2.py \
  --project-root /path/to/target-project \
  --project-full-lifecycle \
  --task "..." \
  --allow-dirty

# 非 Git 目录：没有 HEAD/index/回滚保护，且只能做声明级路径检查
python3 scripts/trae_agent_dispatch_v2.py \
  --project-root /path/to/non-git-project \
  --project-full-lifecycle \
  --task "..." \
  --allow-non-git
```

风险：`--allow-dirty` 不是“允许 agent 覆盖用户改动”的通用授权；受保护路径冲突仍会等待，应先由用户恢复/明确处理。`--allow-non-git` 意味着没有 Git 回滚、HEAD/index 审计和实际变更发现能力；高保障任务不要使用。

### 5.4 显式 auto-commit 的风险与当前入口差异

Ralph/autonomous 入口可显式传：

```bash
python3 scripts/trae_agent_dispatch_v2.py \
  --project-root /path/to/target-project \
  --autonomous \
  --auto-goal "..." \
  --auto-commit
```

只有在空的用户暂存区、精确自有路径、所有权检查和提交前审计均通过时才会本地 commit；`--auto-no-commit` 与 `--auto-commit` 同时出现时 no-commit 优先。**任何情况下都不会自动 push。**

当前限制：

- `--project-full-lifecycle --auto-commit`：参数可解析，但 lifecycle 尚未接入提交实现，不能期待产生 commit。
- `--loop-engineering --auto-commit`：会明确报 `auto_commit_unavailable` 并非零退出，不会假报成功。
- 对无人值守运行，建议保持默认 no-commit，并由用户审查 diff 后自行提交。

### 5.5 退出码

| 码 | 用户动作 |
|---:|---|
| 0 | 仅在必需阶段、真实测试、D1-D6、双轴和证据门禁完成后返回；`dry_run=0` 单独标识未执行 |
| 1 | 查看测试/审查/gateway/租约/迭代上限失败及 run 证据 |
| 2 | 修正 CLI、路径、配置、TaskList schema 或 Git 预检；默认脏区/非 Git 未授权属于此类 |
| 3 | 仅旧 autonomous 的 `stop_when` 兼容语义，不代表客观验收完成 |
| 4 | 补充 answers/approvals、Spec/Standards 或测试 N/A 后，用同一 run 恢复 |
| 130 | 保留现场并检查状态；完整取消收口仍需按限制 12 验证 |

## 6. 建议的后续放行条件

若主代理要将本切片称为“可交付最小纵切片”，建议至少完成以下收尾，但不改变本次只读审查结论：

1. 主代理填写最终全量回归数字，并确保没有新增 unexpected failure/error。
2. 在真实宿主 LLM 可用时完成一次 smoke，明确记录平台、adapter、run_id 和真实输出；不得用测试替身结果替代。
3. 对高保障场景提供宿主工具禁用/审批/隔离证据；否则继续保持“外部 shell 未受控”的显著警告，不开放无人值守自动修复。
4. 若要宣称所有入口支持显式提交，补齐 lifecycle `auto_commit` 与 loop-engineering commit API；否则在帮助和发布说明中明确当前差异。
5. 若要逐条满足原始 PRD，补齐阶段级 requirement/AC 关联、spec/AC 变化失效、取消 130 收口、同线程锁重入说明/修复，以及用户迁移文档。
6. 用 Python 3.8 实跑一次；在非 POSIX 平台明确禁用或实现对应文件锁。

## 7. 审查依据索引

- 原始需求：[ENGINEERING_FUSION_PRD.md](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/docs/dev/ENGINEERING_FUSION_PRD.md)
- 架构基线：[ENGINEERING_FUSION_ARCHITECTURE.md](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/docs/dev/ENGINEERING_FUSION_ARCHITECTURE.md)
- 测试计划：[ENGINEERING_FUSION_TEST_PLAN.md](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/docs/dev/ENGINEERING_FUSION_TEST_PLAN.md)
- 统一契约：[contracts.py](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/engineering/contracts.py)
- 证据与严格完成：[evidence.py](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/engineering/evidence.py)
- 八阶段执行：[lifecycle.py](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/engineering/lifecycle.py)
- 双轴审查：[review.py](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/engineering/review.py)
- 任务合同/租约：[task_list_manager.py](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/task_list_manager.py)
- Git 安全：[git_driver.py](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/git_driver.py)
- 命令门禁：[smart_confirmation.py](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/autonomous/smart_confirmation.py)
- 主 lifecycle 插件：[project_lifecycle.py](file:///Users/wangwei/Documents/VG/Skills/TraeMultiAgentSkill/scripts/plugins/project_lifecycle.py)
