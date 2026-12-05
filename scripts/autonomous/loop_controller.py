"""Ralph 风格主循环控制器。

行为：
- 编排每轮迭代：plan → dev → verify → fix
- 与 GitDriver / NotesMemory / RunState 协作
- 强制 runtime caps（max-iterations / max-tokens / stop-when）
- 失败重试与退避（指数退避 + 连续 3 次失败 abort）
- try/finally 严格 release SleepGuard
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, List, Optional

from autonomous.handlers.base import StageResult


class StageKind(str, Enum):
    """Ralph 阶段枚举（v2.8 新增 REVIEW）。

    PLAN: 制定计划
    DEV: 实际开发
    VERIFY: 验证
    FIX: 修复
    REVIEW: 文档对照代码审查（v2.8 新增）
    """

    PLAN = "plan"
    DEV = "dev"
    VERIFY = "verify"
    FIX = "fix"
    REVIEW = "review"


@dataclass
class LoopConfig:
    """Ralph 循环配置。

    字段说明：
    - max_iterations: 硬上限
    - max_tokens: token 预算（0=不限制，默认）
    - stop_when: 自然语言停止条件
    - stage_order: 阶段顺序
    - backoff_base_sec: 失败退避基数
    - backoff_max_sec: 退避上限
    - consecutive_failure_abort: 连续失败次数阈值
    - git_author_name/email: commit 作者
    - test_command: 测试命令
    - security_analyzer: 安全分析器名称
    - auto_commit: 显式本地提交开关，默认 False；绝不隐式提交
    - allow_dirty / allow_non_git: 开发前 Git 现场授权
    - max_fix_attempts: 同一外层迭代内 fix/reverify 上限
    - approve_no_tests: 用户对无测试/不可验证测试的显式 N/A 批准理由
    - run_dir / evidence_dir / tasklist_*: 统一证据与票据上下文
    - allowed_paths: 非空时限制 Agent 可修改路径；为空时仍保护 baseline
    - approval_file: 绑定命令/run/task/cwd 的显式审批 JSON（可选）
    """

    max_iterations: int = 50
    # max_tokens=0 表示不限制（默认）；正整数表示显式预算上限。
    max_tokens: int = 0
    stop_when: str = ""
    stage_order: List[StageKind] = field(
        default_factory=lambda: [StageKind.PLAN, StageKind.DEV, StageKind.VERIFY, StageKind.FIX]
    )
    backoff_base_sec: float = 1.0
    backoff_max_sec: float = 60.0
    consecutive_failure_abort: int = 3
    git_author_name: str = "Ralph Autonomous Agent"
    git_author_email: str = "ralph@trae-multi-agent.local"
    test_command: str = "python3 -m unittest discover -s tests -p 'test_*.py'"
    test_timeout_sec: float = 600.0
    security_analyzer: str = "builtin"
    auto_commit: bool = False
    allow_dirty: bool = False
    allow_non_git: bool = False
    max_fix_attempts: int = 2
    approve_no_tests: str = ""
    approval_file: Optional[Path] = None
    run_dir: Optional[Path] = None
    evidence_dir: Optional[Path] = None
    tasklist_id: str = ""
    tasklist_store: Optional[Path] = None
    tasklist_file: Optional[Path] = None
    task_max_attempts: int = 3
    claim_lease_seconds: float = 1800.0
    allowed_paths: List[str] = field(default_factory=list)
    mode: str = "autonomous"


@dataclass
class IterationContext:
    """单次迭代上下文。

    字段说明：
    - run_id: 本次 Ralph run 的唯一 ID
    - iter_index: 当前迭代索引（从 1 开始）
    - stage: 当前阶段
    - current_plan: 当前 plan
    - notes_snapshot: notes.md 内容
    - prev_results: 历史迭代结果
    - project_root: 项目根目录
    - worktree_path: 工作路径
    - objective: 原始目标
    - agent_output: 智能体输出（dev 阶段填充）
    - token_used: 本轮 token 消耗
    - verify_artifacts: 最近一次 verify 产出
    - task_id: 票据 ID；未接入 TaskList 时为 run 派生执行 ID，绝非 Ticket ID
    - attempt_id: 当前执行尝试 ID（同轮 fix/reverify 可递增）
    - evidence_store / tasklist_manager / lease_token: 融合合同上下文
    - allowed_paths / protected_paths / baseline: Git 归因与提交范围
    - approval: 已解析的显式审批对象或审批文件路径
    - fix_attempts / failure_fingerprints: 同轮有界修复状态
    """

    run_id: str
    iter_index: int
    stage: StageKind
    current_plan: str
    notes_snapshot: str
    prev_results: List["IterationResult"]
    project_root: Path
    worktree_path: Path
    objective: str = ""
    agent_output: str = ""
    token_used: int = 0
    verify_artifacts: Optional[dict] = None
    task_id: str = ""
    tasklist_id: str = ""
    attempt_id: str = ""
    lease_token: str = ""
    evidence_store: object = None
    tasklist_manager: object = None
    allowed_paths: List[str] = field(default_factory=list)
    protected_paths: List[str] = field(default_factory=list)
    baseline: Optional[dict] = None
    base_sha: str = ""
    approval: object = None
    fix_attempts: Dict[str, int] = field(default_factory=dict)
    failure_fingerprints: List[str] = field(default_factory=list)
    requirement_ids: List[str] = field(default_factory=list)
    acceptance_criteria: List[str] = field(default_factory=list)
    spec_refs: List[str] = field(default_factory=list)
    previous_evidence_ids: List[str] = field(default_factory=list)
    lease_checker: object = None
    metadata: Dict[str, object] = field(default_factory=dict)


@dataclass
class IterationResult:
    """单次迭代结果（4 类判定）。

    字段说明：
    - kind: success / failed / retriable / fatal
    - summary: 摘要
    - agent_output: 智能体原始输出
    - diff_stats: (lines_added, lines_removed)
    - test_results: (passed, failed, skipped)
    - security_issues: 安全问题列表
    - duration_sec: 本轮耗时
    - token_used: 本轮 token 消耗
    - error: 异常对象
    - committed: 是否成功 commit
    """

    kind: str  # success / failed / retriable / fatal
    summary: str = ""
    agent_output: str = ""
    diff_stats: tuple = (0, 0)
    test_results: tuple = (0, 0, 0)
    security_issues: List[dict] = field(default_factory=list)
    duration_sec: float = 0.0
    token_used: int = 0
    error: Optional[BaseException] = None
    committed: bool = False
    exit_code: Optional[int] = None
    error_code: str = ""
    waiting_reason: str = ""
    evidence_ids: List[str] = field(default_factory=list)
    changed_paths: List[str] = field(default_factory=list)
    task_id: str = ""
    attempt_id: str = ""
    goal_completed: bool = False


class RalphLoopController:
    """Ralph 风格自主迭代主循环。

    设计原则：
    1. try/finally 严格 release SleepGuard
    2. RunState.persist() 在每轮结束后调用
    3. 失败按 4 类判定处理
    4. 真实执行每个阶段（不模拟）
    """

    def __init__(
        self,
        config: LoopConfig,
        project_root: Path,
        git_driver,
        notes_memory,
        auto_skill_loader,
        smart_confirmation,
        run_state,
        dispatcher_adapter,
        stage_handlers: Dict[StageKind, any],
        objective: str = "",
        log: Optional[Callable[[str, str], None]] = None,
        sleep_guard=None,
        evidence_store=None,
        tasklist_manager=None,
    ):
        """构造 RalphLoopController。

        Args:
            config: 循环配置
            project_root: 项目根目录
            git_driver: GitDriver 实例
            notes_memory: NotesMemory 实例
            auto_skill_loader: AutoSkillLoader 实例
            smart_confirmation: SmartConfirmation 实例
            run_state: RunState 实例
            dispatcher_adapter: DispatcherAdapter 实例
            stage_handlers: 4 阶段 handler 字典
            objective: 用户目标
            log: 日志函数 (level, message)
            sleep_guard: SleepGuard 实例（可选）
        """
        self._config = config
        self._project_root = Path(project_root).resolve()
        self._worktree_path = self._project_root
        self._git_driver = git_driver
        self._notes_memory = notes_memory
        self._auto_skill_loader = auto_skill_loader
        self._smart_confirmation = smart_confirmation
        self._run_state = run_state
        self._dispatcher_adapter = dispatcher_adapter
        self._stage_handlers = stage_handlers
        self._objective = objective or run_state.state.objective
        self._log = log or (lambda level, msg: None)
        self._sleep_guard = sleep_guard
        self._prev_results: List[IterationResult] = []
        self._preflight_done = False
        self._baseline: Optional[dict] = None
        self._protected_paths: List[str] = []
        self._base_sha = ""
        self._current_head_sha = ""
        self._active_claim = None
        self._last_changed_paths: List[str] = []
        self._evidence_store = evidence_store
        self._tasklist_manager = tasklist_manager
        self._lease_stop = None
        self._lease_thread = None
        self._lease_lost_error = ""
        self._non_git_snapshot: Dict[str, str] = {}
        self._non_git_declared: List[str] = []

    # ------------------------------------------------------------------ #
    # 公共 API                                                            #
    # ------------------------------------------------------------------ #

    def run(self) -> int:
        """主循环入口。

        Returns:
            int: 0=成功；1=执行/达到上限失败；2=预检/参数错误；
            3=旧 Ralph stop_when 兼容退出；4=等待用户。fatal 不再映射为 2。

        行为：
        1. 新 run 在任何 DEV 前执行 Git preflight
        2. 循环 while not should_stop()
        3. 每轮执行有界 verify→fix→reverify、路径归属检查与显式提交
        4. 失败保留现场，不调用无清单 rollback
        """
        self._log("info", f"[RalphLoop] 启动 run_id={self._run_state.state.run_id}")
        preflight_exit = self._run_preflight()
        if preflight_exit is not None:
            self._run_state.state.exit_code = preflight_exit
            self._run_state.persist()
            return preflight_exit
        self._run_state.mark_running()
        # 启动 sleep guard
        if self._sleep_guard is not None:
            try:
                self._sleep_guard.acquire()
            except Exception as e:
                self._log("warn", f"[RalphLoop] SleepGuard 启动失败: {e}")
        try:
            consecutive_failures = 0
            exit_code = 1
            while not self._should_stop():
                iter_index = self._run_state.state.iter_index + 1
                # 记录起始
                start_time = time.time()
                try:
                    iter_result = self._run_one_iteration(iter_index)
                except Exception as e:
                    iter_result = IterationResult(
                        kind="fatal",
                        summary=f"迭代未捕获异常: {type(e).__name__}: {e}",
                        error=e,
                    )
                iter_result.duration_sec = time.time() - start_time
                terminal_exit: Optional[int] = None

                lease_error = self._check_lease() if self._active_claim is not None else ""
                if lease_error:
                    iter_result.kind = "failed"
                    iter_result.error_code = "lease_lost"
                    iter_result.exit_code = 1
                    iter_result.summary += f"；租约失效，停止且不提交/回滚：{lease_error}"

                if iter_result.exit_code == 2:
                    terminal_exit = 2
                elif iter_result.kind == "waiting" or iter_result.exit_code == 4:
                    terminal_exit = 4
                elif iter_result.kind == "success":
                    # 默认 no-commit/no-stage；只有显式 auto_commit 才允许
                    # 使用本轮已确认归属的精确路径调用 commit_paths。
                    if self._config.auto_commit and iter_result.changed_paths:
                        commit_error = self._commit_owned_paths(iter_result, iter_index)
                        if commit_error:
                            iter_result.kind = "failed"
                            iter_result.error_code = commit_error.error_code or "commit_failed"
                            iter_result.summary += f"；提交失败，现场保留：{commit_error.error_message}"
                            iter_result.error = Exception(commit_error.error_message)
                    if iter_result.kind == "success":
                        task_error = self._complete_active_task(iter_result)
                        if task_error:
                            iter_result.kind = "failed"
                            iter_result.error_code = "task_completion_failed"
                            iter_result.summary += f"；票据未完成：{task_error}"
                    if iter_result.kind == "success":
                        consecutive_failures = 0
                if iter_result.kind in ("failed", "retriable", "fatal"):
                    consecutive_failures += 1
                    # 本期失败一律保留现场，绝不调用无清单 rollback。
                    self._mark_active_task_failed(iter_result)
                    if iter_result.kind == "fatal":
                        self._log("error", f"[RalphLoop] FATAL: {iter_result.summary}")
                    elif iter_result.kind == "retriable":
                        self._backoff_sleep(consecutive_failures - 1)

                self._run_state.record_iteration(
                    iter_index=iter_index,
                    result_kind=iter_result.kind,
                    summary=iter_result.summary,
                    tokens=iter_result.token_used,
                    committed=iter_result.committed,
                    error=str(iter_result.error) if iter_result.error else "",
                    task_id=iter_result.task_id,
                    attempt_id=iter_result.attempt_id,
                    stage=self._run_state.state.workflow_stage,
                    evidence_ids=iter_result.evidence_ids,
                    error_code=iter_result.error_code,
                )
                self._append_notes_for_iter(iter_index, iter_result)
                self._prev_results.append(iter_result)

                if terminal_exit == 2:
                    reason = iter_result.summary
                    self._run_state.mark_failed(
                        reason,
                        error_code=iter_result.error_code or "precheck_failed",
                        exit_code=2,
                    )
                    exit_code = 2
                    break
                if terminal_exit == 4:
                    reason = iter_result.waiting_reason or iter_result.summary
                    self._run_state.mark_waiting_for_user(
                        reason,
                        error_code=iter_result.error_code or "waiting_for_user",
                    )
                    exit_code = 4
                    break
                if iter_result.error_code == "frontier_classified":
                    exit_code = int(iter_result.exit_code or 1)
                    if exit_code == 4:
                        self._run_state.mark_waiting_for_user(
                            iter_result.waiting_reason or iter_result.summary,
                            error_code=iter_result.error_code,
                        )
                    elif exit_code == 0:
                        self._run_state.mark_complete(exit_code=0)
                    else:
                        self._run_state.mark_failed(
                            iter_result.summary,
                            error_code=iter_result.error_code or "unfinished_work",
                            exit_code=1,
                        )
                    break
                if iter_result.kind == "fatal":
                    self._run_state.mark_failed(
                        iter_result.summary,
                        error_code=iter_result.error_code or "fatal",
                        exit_code=1,
                    )
                    exit_code = 1
                    break
                if consecutive_failures >= self._config.consecutive_failure_abort:
                    self._log(
                        "error",
                        f"[RalphLoop] 连续失败 {consecutive_failures} 次，停止并保留现场",
                    )
                    reason = "连续失败次数超限"
                    self._run_state.mark_failed(
                        reason,
                        error_code=iter_result.error_code or "consecutive_failure_abort",
                        exit_code=1,
                    )
                    exit_code = 1
                    break
                if self._is_stop_when_matched():
                    self._log("info", f"[RalphLoop] 命中 stop_when: {self._config.stop_when}")
                    self._run_state.mark_complete(exit_code=3)
                    exit_code = 3
                    break
            else:
                # 达到上限时不能只看 consecutive_failures=0。最后一轮必须
                # 是完整验证成功（无票据 objective）或 frontier 全部结束
                # （有 TaskList），否则一律失败。
                last = self._prev_results[-1] if self._prev_results else None
                reached_iter_limit = (
                    self._run_state.state.iter_index >= self._config.max_iterations
                )
                if (
                    reached_iter_limit
                    and last is not None
                    and last.kind == "success"
                    and last.goal_completed
                    and not self._config.tasklist_id
                ):
                    exit_code = 0
                    self._run_state.mark_complete(exit_code=0)
                elif self._config.tasklist_id and self._active_claim is None:
                    frontier = self._classify_frontier_result()
                    exit_code = int(frontier.exit_code or 1)
                    if exit_code == 0:
                        self._run_state.mark_complete(exit_code=0)
                    elif exit_code == 4:
                        self._run_state.mark_waiting_for_user(
                            frontier.waiting_reason or frontier.summary,
                            error_code=frontier.error_code,
                        )
                    else:
                        self._run_state.mark_failed(
                            frontier.summary,
                            error_code=frontier.error_code or "iteration_limit_reached",
                            exit_code=1,
                        )
                elif self._config.tasklist_id:
                    exit_code = 1
                    reason = "达到迭代上限时仍有 active claim/未完成尝试，不能按 frontier 全部完成收口"
                    self._run_state.mark_failed(
                        reason, error_code="active_attempt_unfinished", exit_code=1
                    )
                else:
                    exit_code = 1
                    reason = "达到迭代/预算上限，目标尚未确认完成"
                    if last is not None:
                        reason = last.summary or reason
                    self._run_state.mark_failed(
                        reason,
                        error_code=(last.error_code if last else "") or "iteration_limit_reached",
                        exit_code=1,
                    )
            # final summary
            summary = self._build_final_summary()
            if self._notes_memory is not None:
                try:
                    self._notes_memory.write_final_summary(summary)
                except Exception as e:
                    self._log("warn", f"[RalphLoop] 写 final summary 失败: {e}")
            return exit_code
        finally:
            self._stop_lease_heartbeat()
            # 严格 release sleep guard
            if self._sleep_guard is not None:
                try:
                    self._sleep_guard.release()
                except Exception as e:
                    self._log("warn", f"[RalphLoop] SleepGuard release 失败: {e}")

    def run_one_iteration(self, iter_index: int) -> IterationResult:
        """公开 API：执行一次完整迭代（独立调用时也必须先通过 preflight）。"""
        preflight_exit = self._run_preflight()
        if preflight_exit is not None:
            return IterationResult(
                kind="failed",
                summary=self._run_state.state.last_error or "Git preflight 失败",
                exit_code=preflight_exit,
                error_code=self._run_state.state.last_error_code or "preflight_failed",
            )
        return self._run_one_iteration(iter_index)

    def should_stop(self) -> bool:
        """公开 API：判断是否应停止。"""
        return self._should_stop()

    # ------------------------------------------------------------------ #
    # 内部辅助                                                            #
    # ------------------------------------------------------------------ #

    def _run_one_iteration(self, iter_index: int) -> IterationResult:
        """执行一次外层迭代，并在其中完成有界 fix/reverify。"""
        notes_snapshot = self._notes_memory.load() if self._notes_memory else ""
        claim = self._claim_next_task()
        if claim == "frontier_classified":
            return self._classify_frontier_result()
        if isinstance(claim, IterationResult):
            return claim

        task_id = self._current_task_id()
        attempt_id = self._current_attempt_id(iter_index)
        allowed_paths = self._current_allowed_paths()
        task = getattr(self._active_claim, "task", None)
        iter_ctx = IterationContext(
            run_id=self._run_state.state.run_id,
            iter_index=iter_index,
            stage=self._config.stage_order[0] if self._config.stage_order else StageKind.DEV,
            current_plan=self._objective,
            notes_snapshot=notes_snapshot,
            prev_results=list(self._prev_results),
            project_root=self._project_root,
            worktree_path=self._worktree_path,
            objective=self._objective,
            task_id=task_id,
            tasklist_id=self._config.tasklist_id,
            attempt_id=attempt_id,
            lease_token=getattr(self._active_claim, "lease_token", ""),
            evidence_store=self._evidence_store,
            tasklist_manager=self._tasklist_manager,
            allowed_paths=allowed_paths,
            protected_paths=list(self._protected_paths),
            baseline=self._baseline,
            base_sha=getattr(task, "base_sha", "") or self._base_sha,
            approval=self._load_approval(),
            requirement_ids=list(getattr(task, "requirement_ids", []) or []),
            acceptance_criteria=list(getattr(task, "acceptance_criteria", []) or []),
            spec_refs=list(getattr(task, "spec_refs", []) or []),
            previous_evidence_ids=list(getattr(task, "evidence_refs", []) or []),
            lease_checker=self._check_lease,
        )
        self._run_state.state.current_task_id = task_id
        self._run_state.state.current_attempt_id = attempt_id
        self._run_state.state.workflow_stage = iter_ctx.stage.value
        self._run_state.persist()

        total_token = 0
        stage_kinds = list(self._config.stage_order)
        verify_artifacts: dict = {}
        evidence_ids: List[str] = list(iter_ctx.previous_evidence_ids)
        fix_handled = False
        verify_succeeded = False
        ownership_passed = False

        if self._is_non_git_mode():
            self._non_git_snapshot = self._snapshot_workspace_files(iter_ctx.allowed_paths)

        for stage_kind in stage_kinds:
            if stage_kind == StageKind.FIX and fix_handled:
                # verify 成功后的尾部 FIX 不应重复“无需修复”之外的副作用。
                continue
            handler = self._stage_handlers.get(stage_kind)
            if handler is None:
                if stage_kind == StageKind.VERIFY:
                    return self._missing_verify_result(iter_ctx, evidence_ids, total_token)
                continue
            iter_ctx.stage = stage_kind
            self._run_state.state.workflow_stage = stage_kind.value
            stage_result = handler.handle(iter_ctx)
            total_token += self._stage_tokens(stage_result)
            evidence_ids.extend(self._stage_evidence_ids(stage_result))
            if stage_kind == StageKind.VERIFY:
                verify_artifacts = stage_result.artifacts or {}
                iter_ctx.verify_artifacts = verify_artifacts
                verify_succeeded = stage_result.kind == "success"
            elif stage_kind == StageKind.DEV and stage_result.kind == "success":
                # VERIFY 必须覆盖最后一次代码写入，不能验证后再 DEV 仍完成。
                verify_succeeded = False
            elif (
                stage_kind == StageKind.FIX
                and stage_result.kind == "success"
                and int((stage_result.artifacts or {}).get("fix_attempts", 0) or 0) > 0
            ):
                verify_succeeded = False
            if stage_kind in (StageKind.DEV, StageKind.FIX, StageKind.VERIFY):
                # DEV/FIX 成功后、运行测试前立即归因；VERIFY 后再查一次，
                # 用于发现测试期间的外部写入。越界时不进入后续提交。
                ownership_result = self._check_changed_paths(iter_ctx)
                if ownership_result is not None:
                    ownership_result.token_used = total_token
                    ownership_result.evidence_ids = evidence_ids
                    return ownership_result
                ownership_passed = True
                if self._lease_lost_error:
                    return self._lease_lost_iteration_result(iter_ctx, evidence_ids)

            failure = self._stage_failure_result(
                stage_kind, stage_result, iter_ctx, total_token, evidence_ids
            )
            if failure is not None:
                if stage_kind == StageKind.VERIFY and self._can_auto_fix(stage_result):
                    fixed = self._fix_and_reverify(
                        iter_ctx, total_token, evidence_ids
                    )
                    if fixed is not None:
                        return fixed
                    total_token = int(iter_ctx.metadata.get("total_token", total_token))
                    evidence_ids = list(iter_ctx.metadata.get("evidence_ids", evidence_ids))
                    verify_artifacts = iter_ctx.verify_artifacts or {}
                    verify_succeeded = bool(iter_ctx.metadata.get("verify_succeeded"))
                    ownership_passed = True
                    fix_handled = True
                    continue
                return failure

        if self._active_claim is not None and (not verify_succeeded or not ownership_passed):
            return self._missing_verify_result(
                iter_ctx,
                evidence_ids,
                total_token,
                reason="票据完成要求本轮 VERIFY 成功且路径归属通过；DEV/Agent success 不足",
            )
        if self._active_claim is not None:
            verify_status = str((verify_artifacts or {}).get("verification_status", ""))
            task_obj = self._active_claim.task
            has_acceptance = bool(
                getattr(task_obj, "acceptance_criteria", [])
                or getattr(task_obj, "requirement_ids", [])
            )
            if verify_status == "not_applicable" and has_acceptance:
                return self._missing_verify_result(
                    iter_ctx,
                    evidence_ids,
                    total_token,
                    reason="run 级 approve_no_tests 不能让有 AC/需求的票据自动完成；需要逐票用户批准证据",
                )
        if not verify_succeeded and StageKind.VERIFY not in stage_kinds and self._active_claim is not None:
            return self._missing_verify_result(iter_ctx, evidence_ids, total_token)

        diff_stats, test_results = self._verify_summary(verify_artifacts)
        changed_paths = list(iter_ctx.metadata.get("changed_paths", []))
        return IterationResult(
            kind="success",
            summary=f"iter-{iter_index} 全阶段完成（{len(stage_kinds)} stages）",
            agent_output=iter_ctx.agent_output,
            diff_stats=diff_stats,
            test_results=test_results,
            token_used=total_token,
            evidence_ids=evidence_ids,
            changed_paths=changed_paths,
            task_id=task_id,
            attempt_id=iter_ctx.attempt_id,
            goal_completed=(
                self._active_claim is None
                and verify_succeeded
                and ownership_passed
            ),
        )

    def _fix_and_reverify(
        self,
        iter_ctx: IterationContext,
        total_token: int,
        evidence_ids: List[str],
    ) -> Optional[IterationResult]:
        """同轮执行 FIX→VERIFY，直到成功、不可修复或达到上限。

        返回 None 表示最终 verify 已通过；否则返回应结束外层迭代的结果。
        每次 fix 使用独立 attempt 编号和失败指纹；fix 失败不会 reverify。
        """
        fix_handler = self._stage_handlers.get(StageKind.FIX)
        verify_handler = self._stage_handlers.get(StageKind.VERIFY)
        if fix_handler is None or verify_handler is None:
            return None
        max_attempts = max(0, int(self._config.max_fix_attempts))
        if max_attempts == 0:
            return self._stage_failure_result(
                StageKind.VERIFY,
                StageResult(
                    kind="failed",
                    summary="max_fix_attempts=0，verify 失败后直接结束",
                    artifacts=iter_ctx.verify_artifacts or {},
                ),
                iter_ctx,
                total_token,
                evidence_ids,
            )
        while True:
            artifacts = iter_ctx.verify_artifacts or {}
            fingerprint = self._failure_fingerprint(artifacts)
            attempts = int(iter_ctx.fix_attempts.get(fingerprint, 0))
            total_attempts = sum(int(value) for value in iter_ctx.fix_attempts.values())
            if total_attempts >= max_attempts or attempts >= max_attempts:
                return self._verification_failure_result(
                    StageKind.VERIFY,
                    StageResult(
                        kind="failed",
                        summary=(
                            f"fix_exhausted: 同轮已尝试 {total_attempts} 次，"
                            f"当前指纹 {attempts} 次，上限 {max_attempts}"
                        ),
                        artifacts=artifacts,
                    ),
                    iter_ctx,
                    total_token,
                    evidence_ids,
                    error_code="fix_exhausted",
                    extra_artifacts={"fix_exhausted": True},
                )

            before_hash = self._workspace_diff_hash()
            iter_ctx.fix_attempts[fingerprint] = attempts + 1
            iter_ctx.failure_fingerprints.append(fingerprint)
            # attempt_id 是票据 lease/fencing 周期，不是阶段调用序号。
            # 同轮 fix/reverify 必须继续使用 claim 签发的 attempt，否则新
            # 证据会被 complete_task 的 token 校验拒绝。fix 次数另存于
            # fix_attempts，每条 Evidence 仍有独立 ev-ID。
            iter_ctx.metadata["last_fix_index"] = attempts + 1
            iter_ctx.stage = StageKind.FIX
            self._run_state.state.current_attempt_id = iter_ctx.attempt_id
            self._run_state.state.workflow_stage = StageKind.FIX.value
            fix_result = fix_handler.handle(iter_ctx)
            total_token += self._stage_tokens(fix_result)
            evidence_ids.extend(self._stage_evidence_ids(fix_result))
            if fix_result.kind in ("fatal", "failed", "retriable", "waiting"):
                return self._stage_failure_result(
                    StageKind.FIX, fix_result, iter_ctx, total_token, evidence_ids
                )
            after_hash = self._workspace_diff_hash()
            no_diff_effect = (
                before_hash is not None
                and after_hash is not None
                and before_hash == after_hash
            )
            if no_diff_effect:
                return IterationResult(
                    kind="failed",
                    summary="fix_no_effect: FIX 成功但 diff 未变化，停止重复验证",
                    agent_output=iter_ctx.agent_output,
                    token_used=total_token,
                    error_code="fix_no_effect",
                    evidence_ids=evidence_ids,
                    changed_paths=list(iter_ctx.metadata.get("changed_paths", [])),
                    task_id=iter_ctx.task_id,
                    attempt_id=iter_ctx.attempt_id,
                )

            iter_ctx.stage = StageKind.VERIFY
            self._run_state.state.workflow_stage = StageKind.VERIFY.value
            verify_result = verify_handler.handle(iter_ctx)
            total_token += self._stage_tokens(verify_result)
            evidence_ids.extend(self._stage_evidence_ids(verify_result))
            iter_ctx.verify_artifacts = verify_result.artifacts or {}
            ownership = self._check_changed_paths(iter_ctx)
            if ownership is not None:
                ownership.token_used = total_token
                ownership.evidence_ids = evidence_ids
                return ownership
            if verify_result.kind == "success":
                iter_ctx.metadata["total_token"] = total_token
                iter_ctx.metadata["evidence_ids"] = evidence_ids
                iter_ctx.metadata["verify_succeeded"] = True
                return None
            if not self._can_auto_fix(verify_result):
                return self._stage_failure_result(
                    StageKind.VERIFY, verify_result, iter_ctx, total_token, evidence_ids
                )
            new_fingerprint = self._failure_fingerprint(verify_result.artifacts or {})
            if new_fingerprint == fingerprint and no_diff_effect:
                return self._verification_failure_result(
                    StageKind.VERIFY,
                    verify_result,
                    iter_ctx,
                    total_token,
                    evidence_ids,
                    error_code="same_failure_no_diff",
                )

    def _run_preflight(self) -> Optional[int]:
        """在任何 DEV/FIX/测试前执行一次真实 Git 预检。"""
        if self._preflight_done:
            return None
        self._preflight_done = True
        state_existed = self._run_state.state_path.is_file()
        if state_existed:
            # resume 时旧 state.json 是本 run 的既有产物。先采集 baseline，
            # 再更新 preflight 状态；否则此次写入本身会被算作新增用户脏路径。
            self._run_state.state.status = "preflight"
            self._run_state.state.mode = self._config.mode
            self._run_state.state.tasklist_id = self._config.tasklist_id
            self._run_state.persist()
        preflight_method = getattr(self._git_driver, "preflight", None)
        if not callable(preflight_method) or not hasattr(preflight_method, "__func__"):
            # 旧单元测试用无 __func__ 的 MagicMock 占位；真实绑定方法和
            # 可调用函数均有 __func__/__name__，不能把 mock 当安全实现。
            return None
        # resume 时本 run 的 state/evidence 可能尚未被 Git 忽略。仅对这种
        # 已知自有产物临时允许 dirty；返回后若还存在任何其他 protected
        # 路径且用户未显式 allow_dirty，仍按 dirty_worktree 拒绝。
        preflight_allow_dirty = bool(self._config.allow_dirty or state_existed)
        try:
            result = preflight_method(
                allow_dirty=preflight_allow_dirty,
                allow_non_git=self._config.allow_non_git,
            )
        except Exception as exc:
            result = None
            self._log("error", f"[RalphLoop] preflight 异常: {exc}")
        if result is None or not result.success:
            error_code = getattr(result, "error_code", "") or "preflight_failed"
            message = getattr(result, "error_message", "") or "Git preflight 失败"
            self._record_git_evidence(
                "preflight", "failed", result, error_code=error_code
            )
            self._run_state.mark_failed(
                message, error_code=error_code, exit_code=2
            )
            self._log("error", f"[RalphLoop] 预检拒绝（2）：{message}")
            return 2
        metadata = getattr(result, "metadata", {}) or {}
        self._baseline = metadata.get("baseline")
        all_protected = list(getattr(result, "protected_paths", []) or [])
        self._protected_paths = [
            path for path in all_protected if not self._is_run_evidence_path(path)
        ]
        if state_existed and not self._config.allow_dirty and self._protected_paths:
            message = (
                "resume preflight 发现当前 run 证据之外的用户脏路径；"
                "必须显式 --allow-dirty 并完成路径归属: "
                + ", ".join(self._protected_paths)
            )
            self._run_state.mark_failed(
                message, error_code="dirty_worktree", exit_code=2
            )
            return 2
        self._base_sha = getattr(result, "head_sha", "") or ""
        self._current_head_sha = self._base_sha
        self._run_state.state.base_sha = self._base_sha
        self._run_state.state.last_error_code = ""
        self._run_state.persist()
        self._record_git_evidence("preflight", "passed", result)
        return None

    # ------------------------------------------------------------------ #
    # 证据、路径归属、票据与提交                                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _stage_tokens(stage_result) -> int:
        """从 StageResult.artifacts 安全读取 token 数。"""
        if not isinstance(stage_result.artifacts, dict):
            return 0
        try:
            return max(0, int(stage_result.artifacts.get("tokens", 0) or 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _stage_evidence_ids(stage_result) -> List[str]:
        """提取 handler 已落盘的证据 ID，供 RunState.history 保存摘要。"""
        if not isinstance(stage_result.artifacts, dict):
            return []
        raw = stage_result.artifacts.get("evidence_ids", [])
        if not isinstance(raw, (list, tuple)):
            return []
        return [str(item) for item in raw if str(item).strip()]

    @staticmethod
    def _verify_summary(artifacts: dict):
        """把 verify artifacts 转为 IterationResult 的统计元组。"""
        ds = artifacts.get("diff_stats", [0, 0, 0, 0]) if artifacts else [0, 0, 0, 0]
        tr = artifacts.get("test_results", [0, 0, 0]) if artifacts else [0, 0, 0]
        return (ds[1], ds[2]), (tr[0], tr[1], tr[2])

    def _stage_failure_result(
        self,
        stage_kind: StageKind,
        stage_result,
        iter_ctx: IterationContext,
        total_token: int,
        evidence_ids: List[str],
    ) -> Optional[IterationResult]:
        """把失败/等待 StageResult 转为统一 IterationResult。"""
        if stage_result.kind == "success":
            return None
        normalized_kind = (
            "waiting" if stage_result.kind in ("waiting", "waiting_for_user", "needs_info")
            else stage_result.kind
        )
        if normalized_kind not in ("fatal", "failed", "retriable", "waiting"):
            return None
        diff_stats, _ = self._verify_summary(iter_ctx.verify_artifacts or {})
        return IterationResult(
            kind=normalized_kind,
            summary=f"阶段 {stage_kind.value}: {stage_result.summary}",
            agent_output=iter_ctx.agent_output,
            diff_stats=diff_stats,
            token_used=total_token,
            error=(
                Exception(stage_result.error)
                if stage_result.error else None
            ),
            error_code=getattr(stage_result, "error_code", "") or "",
            exit_code=getattr(stage_result, "exit_code", None),
            waiting_reason=stage_result.summary if stage_result.kind == "waiting" else "",
            evidence_ids=evidence_ids,
            changed_paths=list(iter_ctx.metadata.get("changed_paths", [])),
            task_id=iter_ctx.task_id,
            attempt_id=iter_ctx.attempt_id,
        )

    def _verification_failure_result(
        self,
        stage_kind: StageKind,
        stage_result,
        iter_ctx: IterationContext,
        total_token: int,
        evidence_ids: List[str],
        *,
        error_code: str,
        extra_artifacts: Optional[dict] = None,
    ) -> IterationResult:
        """构造达到修复上限/无效果时的最终验证失败。"""
        result = self._stage_failure_result(
            stage_kind, stage_result, iter_ctx, total_token, evidence_ids
        )
        assert result is not None
        result.kind = "failed"
        result.error_code = error_code
        if extra_artifacts:
            iter_ctx.verify_artifacts = {
                **(iter_ctx.verify_artifacts or {}),
                **extra_artifacts,
            }
        return result

    def _can_auto_fix(self, stage_result) -> bool:
        """只有真实测试失败或可修复验证失败允许自动 fix。"""
        if int(self._config.max_fix_attempts) <= 0:
            return False
        if stage_result.kind not in ("retriable", "failed"):
            return False
        code = getattr(stage_result, "error_code", "") or ""
        artifacts = stage_result.artifacts if isinstance(stage_result.artifacts, dict) else {}
        status = str(artifacts.get("verification_status", ""))
        if status == "failed":
            return code in ("test_returncode_nonzero", "test_failed_count")
        # 0 测试/输出不可解析属于 unverifiable，不允许让 Agent 盲目修改。
        return False

    def _failure_fingerprint(self, artifacts: dict) -> str:
        """根据命令、rc、失败计数和规范化输出生成稳定失败指纹。"""
        output = str(artifacts.get("test_output_tail", "") or "")
        # 只保留错误/断言行，避免耗时、路径临时后缀导致同失败指纹漂移。
        lines = []
        for line in output.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if any(token in stripped for token in (
                "AssertionError", "FAILED", "ERROR", "Error", "assert",
                "Traceback", "File \"", "E       ",
            )):
                lines.append(stripped)
        normalized = "\n".join(lines[-40:]) or output[-2000:]
        raw = json.dumps({
            "command": self._config.test_command,
            "returncode": artifacts.get("test_returncode"),
            "test_results": artifacts.get("test_results", []),
            "failure_code": artifacts.get("error_code", ""),
            "output": normalized,
        }, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()

    def _is_non_git_mode(self) -> bool:
        """preflight 明确标记 git_available=False 时进入声明式非 Git 模式。"""
        return bool(
            self._baseline
            and self._baseline.get("git_available") is False
        )

    def _workspace_diff_hash(self) -> Optional[str]:
        """采集当前变更路径及内容哈希，用于识别 fix_no_effect。"""
        if self._is_non_git_mode():
            current = self._snapshot_workspace_files(self._current_allowed_paths())
            return hashlib.sha256(
                json.dumps(current, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
        if not self._baseline or not hasattr(self._git_driver, "changed_paths_since"):
            return None
        try:
            changed = self._git_driver.changed_paths_since(
                self._baseline, self._protected_paths
            )
            if not changed.success:
                return None
            path_hashes = changed.metadata.get("path_hashes", {})
            payload = json.dumps(path_hashes, sort_keys=True, default=str)
            return hashlib.sha256(payload.encode("utf-8")).hexdigest()
        except Exception:
            return None

    def _check_changed_paths(self, iter_ctx: IterationContext) -> Optional[IterationResult]:
        """Git 模式比较基线；非 Git 模式只比较声明范围内的文件快照。"""
        if self._is_non_git_mode():
            return self._check_non_git_paths(iter_ctx)
        changed_method = getattr(self._git_driver, "changed_paths_since", None)
        if not self._baseline or not hasattr(changed_method, "__func__"):
            return None
        changed = changed_method(
            self._baseline, protected_paths=self._protected_paths
        )
        if not changed.success:
            return IterationResult(
                kind="failed",
                summary=f"无法采集变更路径：{changed.error_message}",
                error_code=changed.error_code or "changed_paths_failed",
                task_id=iter_ctx.task_id,
                attempt_id=iter_ctx.attempt_id,
            )
        paths = [
            path for path in (changed.metadata.get("changed_paths", []) or [])
            if not self._is_run_evidence_path(path)
        ]
        iter_ctx.metadata["changed_paths"] = paths
        self._last_changed_paths = paths
        self._record_git_evidence(
            "changed_paths", "passed", changed, task_id=iter_ctx.task_id,
            attempt_id=iter_ctx.attempt_id, iter_index=iter_ctx.iter_index,
        )
        effective_allowed = self._effective_allowed_paths(iter_ctx.allowed_paths, paths)
        if iter_ctx.allowed_paths and paths and not effective_allowed:
            # 底层空 allowed_paths 表示旧任务不做范围白名单；这里用户/票据
            # 明确配置了范围但零匹配，绝不能把它误降成“不限制”。
            effective_allowed = ["__ralph_no_allowed_path_match__"]
        ownership = self._git_driver.assert_paths_owned(
            paths,
            allowed_paths=effective_allowed,
            protected_paths=iter_ctx.protected_paths,
        )
        if ownership.success:
            # assert_paths_owned 的 changed_paths 包含证据路径；提交清单
            # 必须使用上面已过滤的 paths，绝不能把 state/evidence 卷入。
            owned_paths = [
                path for path in (ownership.metadata.get("changed_paths", paths) or [])
                if not self._is_run_evidence_path(path)
            ]
            iter_ctx.metadata["owned_changed_paths"] = owned_paths
            iter_ctx.metadata["changed_paths"] = owned_paths
            return None
        code = ownership.error_code or "path_ownership_failed"
        kind = "waiting" if code == "protected_path_modified" else "failed"
        exit_code = 4 if kind == "waiting" else 1
        self._record_git_evidence(
            "ownership", "failed", ownership, error_code=code,
            task_id=iter_ctx.task_id, attempt_id=iter_ctx.attempt_id,
            iter_index=iter_ctx.iter_index,
        )
        return IterationResult(
            kind=kind,
            summary=ownership.error_message,
            error_code=code,
            exit_code=exit_code,
            waiting_reason=ownership.error_message if kind == "waiting" else "",
            changed_paths=paths,
            task_id=iter_ctx.task_id,
            attempt_id=iter_ctx.attempt_id,
        )

    def _snapshot_workspace_files(self, allowed_paths: List[str]) -> Dict[str, str]:
        """对声明路径做轻量内容哈希快照，仅用于非 Git 变更诊断。

        空 allowed_paths 时只快照顶层常见源码/文档后缀，避免扫描整个仓库；
        该模式不能发现未声明写入，报告中必须明确这一限制。
        """
        root = self._project_root
        declarations = [str(path).strip() for path in (allowed_paths or []) if str(path).strip()]
        files: List[Path] = []
        if declarations:
            for raw in declarations:
                candidate = (root / raw).resolve(strict=False)
                try:
                    candidate.relative_to(root)
                except ValueError:
                    continue
                if candidate.is_file():
                    files.append(candidate)
                elif candidate.is_dir():
                    files.extend(p for p in candidate.rglob("*") if p.is_file())
        else:
            extensions = {".py", ".js", ".ts", ".json", ".yaml", ".yml", ".md", ".txt"}
            for path in root.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in extensions:
                    continue
                if any(part in path.parts for part in (
                    ".git", ".gnhf", "node_modules", ".venv", "venv", "__pycache__",
                )):
                    continue
                files.append(path)
        snapshot: Dict[str, str] = {}
        for path in files:
            try:
                rel = path.resolve().relative_to(root).as_posix()
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                snapshot[rel] = digest
            except (OSError, ValueError, RuntimeError):
                continue
        return snapshot

    def _check_non_git_paths(self, iter_ctx: IterationContext) -> Optional[IterationResult]:
        """非 Git 模式只检查声明路径前后变化，不调用 Git diff/ownership。"""
        current = self._snapshot_workspace_files(iter_ctx.allowed_paths)
        before = self._non_git_snapshot or {}
        changed = sorted(
            path for path in set(before) | set(current)
            if before.get(path) != current.get(path)
            and not self._is_run_evidence_path(path)
        )
        iter_ctx.metadata["changed_paths"] = changed
        iter_ctx.metadata["owned_changed_paths"] = changed
        iter_ctx.metadata["non_git_declaration_only"] = True
        self._last_changed_paths = changed
        if iter_ctx.allowed_paths:
            outside = [
                path for path in changed
                if not self._path_matches_any(path, iter_ctx.allowed_paths)
            ]
            if outside:
                return IterationResult(
                    kind="failed",
                    summary="非 Git 声明路径之外检测到变化: " + ", ".join(outside),
                    error_code="paths_outside_allowed",
                    changed_paths=changed,
                    task_id=iter_ctx.task_id,
                    attempt_id=iter_ctx.attempt_id,
                )
        if self._evidence_store is not None:
            self._evidence_store.record_git(
                "non_git_file_snapshot",
                "passed",
                task_id=iter_ctx.task_id,
                attempt_id=iter_ctx.attempt_id,
                iter_index=iter_ctx.iter_index,
                metadata={
                    "changed_paths": changed,
                    "declaration_only": True,
                    "warning": "无法发现声明范围之外且未纳入快照的并发/Agent 写入",
                },
            )
        return None

    @staticmethod
    def _path_matches_any(path: str, declarations: List[str]) -> bool:
        for allowed in declarations:
            prefix = str(allowed).rstrip("/")
            if path == prefix or path.startswith(prefix + "/"):
                return True
        return False

    @staticmethod
    def _effective_allowed_paths(allowed_paths: List[str], changed_paths: List[str]) -> List[str]:
        """把目录形式的授权前缀展开为本次实际变化的精确文件路径。

        GitDriver 的 ``assert_paths_owned`` 使用精确路径集合；TaskItem 的
        allowed_paths 按合同可以是目录前缀。这里不把目录本身或未变化文件
        加入白名单，因此不会扩大 Agent 的实际提交范围。
        """
        if not allowed_paths:
            return []
        effective: List[str] = []
        for changed in changed_paths:
            for allowed in allowed_paths:
                prefix = str(allowed).rstrip("/")
                if changed == prefix or changed.startswith(prefix + "/"):
                    effective.append(changed)
                    break
        return sorted(set(effective))

    def _commit_owned_paths(self, result: IterationResult, iter_index: int):
        """仅提交本轮已通过所有权检查的明确文件路径。"""
        if self._is_non_git_mode():
            from autonomous.git_driver import GitOpResult

            return GitOpResult(
                success=False,
                error_code="non_git_commit_disabled",
                error_message="非 Git 模式禁止 add/commit；现场保留",
            )
        lease_error = self._check_lease()
        if lease_error:
            from autonomous.git_driver import GitOpResult

            return GitOpResult(
                success=False,
                error_code="lease_lost",
                error_message=lease_error,
            )
        paths = [p for p in (result.changed_paths or []) if not self._is_run_evidence_path(p)]
        if not paths:
            return None
        if not callable(getattr(self._git_driver, "commit_paths", None)):
            from autonomous.git_driver import GitOpResult

            return GitOpResult(
                success=False,
                error_code="commit_paths_unavailable",
                error_message="当前 GitDriver 不支持精确提交",
            )
        if self._evidence_store is not None:
            # 关键写操作先留下“意图与精确路径”证据；审计不可写时不得提交。
            try:
                self._evidence_store.record_git(
                    "commit_intent", "passed",
                    task_id=result.task_id, attempt_id=result.attempt_id,
                    iter_index=iter_index,
                    summary="已记录精确提交意图；这不代表 commit 已执行",
                    metadata={
                        "requested_paths": paths,
                        "auto_commit": True,
                        "commit_executed": False,
                    },
                )
            except Exception as exc:
                from autonomous.git_driver import GitOpResult

                return GitOpResult(
                    success=False,
                    error_code="evidence_write_failed",
                    error_message=f"commit 前审计写入失败，已停止提交: {exc}",
                )
        commit_result = self._git_driver.commit_paths(
            f"ralph iter-{iter_index}: {result.summary[:80]}", paths
        )
        status = "passed" if commit_result.success else "failed"
        self._record_git_evidence(
            "commit", status, commit_result,
            error_code="" if commit_result.success else commit_result.error_code,
            task_id=result.task_id, attempt_id=result.attempt_id,
            iter_index=iter_index,
        )
        if commit_result.success:
            result.committed = True
            self._current_head_sha = getattr(commit_result, "head_sha", "") or self._current_head_sha
            result.error_code = ""
        return None if commit_result.success else commit_result

    def _record_git_evidence(
        self,
        operation: str,
        status: str,
        git_result,
        *,
        error_code: str = "",
        task_id: str = "",
        attempt_id: str = "",
        iter_index: int = 0,
    ) -> None:
        """记录 Git 预检/归属/提交；关键审计失败时由调用方 fail closed。"""
        if self._evidence_store is None or git_result is None:
            return
        metadata = dict(getattr(git_result, "metadata", {}) or {})
        metadata.update({
            "error_code": error_code,
            "head_sha": getattr(git_result, "head_sha", ""),
            "protected_paths": list(getattr(git_result, "protected_paths", []) or []),
        })
        self._evidence_store.record_git(
            operation,
            status,
            task_id=task_id,
            attempt_id=attempt_id,
            iter_index=iter_index,
            metadata=metadata,
            returncode=getattr(git_result, "returncode", None),
            stdout=getattr(git_result, "stdout", ""),
            stderr=getattr(git_result, "stderr", "") or getattr(git_result, "error_message", ""),
            error_type=error_code,
        )

    def _is_run_evidence_path(self, path: str) -> bool:
        """仅豁免当前 run_dir 内的控制器证据，不豁免其他 .gnhf/用户路径。"""
        run_dir = self._config.run_dir
        if run_dir is None:
            return False
        try:
            current_run_dir = Path(run_dir).resolve() / self._run_state.state.run_id
            candidate = (self._project_root / str(path)).resolve(strict=False)
            candidate.relative_to(current_run_dir)
            return True
        except (OSError, ValueError, RuntimeError):
            return False

    def _load_approval(self):
        """读取 CLI 传入的审批文件；无文件时为 None，不自动批准 ASK。"""
        path = self._config.approval_file
        if not path:
            return None
        return Path(path).expanduser()

    # ---- TaskList 适配（可选；未提供时使用明确标记的执行 ID） ---- #

    def _claim_next_task(self):
        """若配置 TaskList，则通过 claim_next 领取真实票据。"""
        if self._active_claim is not None:
            return None
        manager = self._tasklist_manager
        tasklist_id = self._config.tasklist_id
        if manager is None or not tasklist_id or not hasattr(manager, "claim_next"):
            return None
        if self._evidence_store is None or not hasattr(self._evidence_store, "verify_task_completion"):
            return IterationResult(
                kind="failed",
                summary="TaskList 执行必须配置带 verify_task_completion 的 EvidenceStore",
                error_code="evidence_store_required",
                exit_code=1,
            )
        try:
            claim = manager.claim_next(
                tasklist_id,
                run_id=self._run_state.state.run_id,
                agent_id="ralph-autonomous",
                lease_seconds=self._config.claim_lease_seconds,
                max_attempts=self._config.task_max_attempts,
                base_sha=self._base_sha,
                evidence_registry=self._evidence_store,
                dependency_evidence_verifier=(
                    self._strict_completion_verifier
                    if self._evidence_store is not None else None
                ),
            )
        except Exception as exc:
            return IterationResult(
                kind="failed",
                summary=f"领取 TaskList 票据失败：{type(exc).__name__}: {exc}",
                error_code=getattr(exc, "error_code", "task_claim_failed"),
            )
        if claim is None:
            return "frontier_classified"
        self._active_claim = claim
        task = claim.task
        self._lease_lost_error = ""
        self._run_state.state.current_task_id = task.task_id
        self._run_state.state.current_attempt_id = claim.attempt_id
        self._run_state.state.tasklist_id = tasklist_id
        self._run_state.persist()
        self._start_lease_heartbeat(claim)
        return None

    def _current_task_id(self) -> str:
        """票据 ID 与 run 派生执行 ID 严格分开。"""
        if self._active_claim is not None:
            return self._active_claim.task_id
        return f"exec-{self._run_state.state.run_id}"

    def _current_attempt_id(self, iter_index: int) -> str:
        if self._active_claim is not None:
            return self._active_claim.attempt_id
        return f"att-{iter_index}-0"

    @staticmethod
    def _next_attempt_id(iter_ctx: IterationContext) -> str:
        """同轮 fix/reverify 生成新的证据目录安全组件。"""
        current = iter_ctx.attempt_id
        prefix, _, suffix = current.rpartition("-")
        try:
            number = int(suffix) + 1
        except ValueError:
            prefix, number = current or "att", 1
        return f"{prefix or 'att'}-{number}"

    def _current_allowed_paths(self) -> List[str]:
        if self._active_claim is not None:
            allowed = list(getattr(self._active_claim.task, "allowed_paths", []) or [])
        else:
            allowed = list(self._config.allowed_paths or [])
        if allowed:
            # 证据目录由控制器写入，不属于 Agent 的代码修改范围；仅从
            # ownership 白名单中排除并不意味着可以提交这些路径。
            allowed = [p for p in allowed if not self._is_run_evidence_path(p)]
        return allowed

    def _complete_active_task(self, result: IterationResult) -> str:
        """在 TaskManager 事务内注入严格 Evidence verifier 后完成票据。"""
        claim = self._active_claim
        if claim is None:
            return ""
        if self._evidence_store is None:
            return "有 TaskList 票据时必须配置 EvidenceStore；禁止仅凭 evidence_refs 字符串完成"
        if not hasattr(self._evidence_store, "verify_task_completion"):
            return "EvidenceStore 缺少 verify_task_completion，拒绝完成票据"
        lease_error = self._check_lease()
        if lease_error:
            return lease_error
        if result.error_code == "verification_required":
            return "本轮没有成功 VERIFY，不能完成票据"
        raw_evidence_refs = getattr(result, "evidence_ids", None) or []
        if not any(str(ref).startswith("ev-") for ref in raw_evidence_refs):
            return "本轮没有真实 Evidence ID，不能完成票据"
        all_evidence_ids = list(dict.fromkeys(
            ref for ref in raw_evidence_refs if str(ref).startswith("ev-")
        ))
        if not all_evidence_ids:
            return "完成票据至少需要一条真实 Evidence ID"
        # 失败的首次 verify/fix 证据必须留在 run 历史中，但不能作为
        # “全部 passed”的完成集合。这里只选择本 attempt 的最终 test
        # passed 记录及成功的 agent/ownership 证据；严格 verifier 仍会
        # 逐条核验 HMAC、输出哈希、rc、统计和 attempt。
        artifacts = self._completion_evidence_ids(all_evidence_ids)
        if not artifacts:
            return "没有可用于完成票据的最终通过证据"
        try:
            ownership_error = self._completion_ownership_error(claim)
            if ownership_error:
                return ownership_error
            # 先在事务外做一次快速校验；complete_task 还会在文件锁内通过
            # evidence_verifier 重读记录并校验 lease/attempt，防止 TOCTOU。
            self._strict_completion_verifier(
                claim.task, artifacts, claim.attempt_id, claim.lease_token
            )
            lease_error = self._check_lease()
            if lease_error:
                return lease_error
            self._tasklist_manager.append_evidence_refs(
                self._config.tasklist_id,
                claim.task_id,
                artifacts,
                lease_token=claim.lease_token,
                run_id=self._run_state.state.run_id,
            )
            lease_error = self._check_lease()
            if lease_error:
                return lease_error
            self._tasklist_manager.complete_task(
                self._config.tasklist_id,
                claim.task_id,
                lease_token=claim.lease_token,
                attempt_id=claim.attempt_id,
                evidence_refs=artifacts,
                evidence_verifier=self._strict_completion_verifier,
                completion_reason="Ralph 真实测试通过、路径归属与 lease 校验完成",
                changed_paths=result.changed_paths,
                head_sha=self._current_head_sha or self._run_state.state.base_sha,
                run_id=self._run_state.state.run_id,
            )
            self._stop_lease_heartbeat()
            self._active_claim = None
            return ""
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"

    def _completion_evidence_ids(self, evidence_ids: List[str]) -> List[str]:
        """筛选可进入 TaskItem 的完成证据，保留失败记录在 run 历史。

        只排除明确失败/错误/等待中的 test 记录；agent、path-ownership
        等其他证据仍需通过 Store 的状态与归属校验。最终 test passed 由
        严格 verifier 强制要求，不能用 agent 记录替代。
        """
        try:
            records = {
                record.evidence_id: record
                for record in self._evidence_store.list_records()
            }
        except Exception:
            # 读取失败交给后续严格 verifier 报 corruption，不在此静默丢弃。
            return list(evidence_ids)
        selected: List[str] = []
        for evidence_id in evidence_ids:
            record = records.get(str(evidence_id))
            if record is None:
                selected.append(str(evidence_id))
                continue
            if record.kind == "test" and record.status != "passed":
                continue
            selected.append(str(evidence_id))
        return selected

    def _strict_completion_verifier(self, task, evidence_refs, attempt_id=None, lease_token=None):
        """EvidenceStore 严格验证 + total 平衡检查，供 TaskManager 事务调用。"""
        self._evidence_store.verify_task_completion(
            task, evidence_refs, attempt_id, lease_token
        )
        selected = set(str(ref) for ref in evidence_refs)
        for record in self._evidence_store.list_records():
            if record.evidence_id not in selected or record.kind != "test":
                continue
            if record.returncode != 0 or record.status != "passed":
                continue
            metadata = record.metadata or {}
            total = metadata.get("total")
            passed = metadata.get("passed")
            failed = metadata.get("failed")
            skipped = metadata.get("skipped", 0)
            if total is None or passed is None or failed is None:
                raise ValueError("测试证据缺少 total/passed/failed，拒绝完成")
            if skipped is None:
                skipped = 0
            if not all(isinstance(value, int) and not isinstance(value, bool)
                       for value in (total, passed, failed, skipped)):
                raise ValueError("测试计数必须是整数，拒绝完成")
            if total <= 0 or passed <= 0 or failed != 0:
                raise ValueError("测试证据不满足 total>0、passed>0、failed=0")
            if total != passed + failed + skipped:
                raise ValueError(
                    f"测试计数不平衡: total={total} != passed+failed+skipped="
                    f"{passed + failed + skipped}"
                )
            return
        raise ValueError("缺少可验证的本 attempt 测试通过证据")

    def _completion_ownership_error(self, claim) -> str:
        """票据完成前按当前现场重新执行路径归属检查。"""
        ctx = IterationContext(
            run_id=self._run_state.state.run_id,
            iter_index=max(1, self._run_state.state.iter_index),
            stage=StageKind.VERIFY,
            current_plan=self._objective,
            notes_snapshot="",
            prev_results=[],
            project_root=self._project_root,
            worktree_path=self._worktree_path,
            task_id=claim.task_id,
            tasklist_id=self._config.tasklist_id,
            attempt_id=claim.attempt_id,
            lease_token=claim.lease_token,
            evidence_store=self._evidence_store,
            tasklist_manager=self._tasklist_manager,
            allowed_paths=self._current_allowed_paths(),
            protected_paths=list(self._protected_paths),
            baseline=self._baseline,
            base_sha=self._base_sha,
        )
        problem = self._check_changed_paths(ctx)
        if problem is None:
            return ""
        return f"{problem.error_code}: {problem.summary}"

    def _mark_active_task_failed(self, result: IterationResult) -> None:
        """把失败写回当前票据；不伪造 completed，失败本身不可覆盖证据。"""
        claim = self._active_claim
        if claim is None:
            return
        try:
            from task_list_manager import TaskStatus

            if result.error_code == "verification_required":
                # DEV-only/缺 VERIFY 不是测试失败，不把票据标记 failed；
                # 保持 IN_PROGRESS 并停止心跳，后续 resume 重新领取/续租。
                self._log("warning", "票据保持 in_progress：缺少成功 VERIFY，不允许完成")
                self._stop_lease_heartbeat()
                self._active_claim = None
                return
            if result.error_code == "lease_lost":
                self._log("error", f"票据 lease 已丢失，停止写回: {result.summary}")
                return
            if result.kind == "waiting":
                self._tasklist_manager.transition_task(
                    self._config.tasklist_id,
                    claim.task_id,
                    TaskStatus.WAITING_FOR_USER,
                    lease_token=claim.lease_token,
                    attempt_id=claim.attempt_id,
                    waiting_reason=result.waiting_reason or result.summary,
                    last_error=result.summary[:1000],
                    run_id=self._run_state.state.run_id,
                )
            elif result.kind == "fatal":
                # 安全红线/协议 fatal 通常需要人工处理，不能自动转为 failed
                # 后被其他 worker 重新领取；先阻塞，保留现场与租约证据。
                self._tasklist_manager.transition_task(
                    self._config.tasklist_id,
                    claim.task_id,
                    TaskStatus.BLOCKED,
                    lease_token=claim.lease_token,
                    attempt_id=claim.attempt_id,
                    last_failure_kind=result.error_code or result.kind,
                    last_error=result.summary[:1000],
                    run_id=self._run_state.state.run_id,
                )
            else:
                self._tasklist_manager.transition_task(
                    self._config.tasklist_id,
                    claim.task_id,
                    TaskStatus.FAILED,
                    lease_token=claim.lease_token,
                    attempt_id=claim.attempt_id,
                    last_failure_kind=result.error_code or result.kind,
                    last_error=result.summary[:1000],
                    run_id=self._run_state.state.run_id,
                )
        except Exception as exc:
            self._log("warn", f"[RalphLoop] 票据失败状态写回失败: {exc}")
        finally:
            self._stop_lease_heartbeat()
            self._active_claim = None

    def _missing_verify_result(
        self,
        iter_ctx: IterationContext,
        evidence_ids: List[str],
        total_token: int,
        reason: str = "",
    ) -> IterationResult:
        """有票据但缺少本轮成功 VERIFY 时返回失败，绝不当作完成。"""
        return IterationResult(
            kind="failed",
            summary=reason or "stage_order 缺少 VERIFY 或 VERIFY handler 不可用，票据不能完成",
            agent_output=iter_ctx.agent_output,
            token_used=total_token,
            error_code="verification_required",
            evidence_ids=evidence_ids,
            changed_paths=list(iter_ctx.metadata.get("changed_paths", [])),
            task_id=iter_ctx.task_id,
            attempt_id=iter_ctx.attempt_id,
        )

    def _lease_lost_iteration_result(
        self, iter_ctx: IterationContext, evidence_ids: List[str]
    ) -> IterationResult:
        """构造 lease_lost 终止结果；不提交、不回滚、不覆盖票据状态。"""
        return IterationResult(
            kind="failed",
            summary=f"lease_lost: {self._lease_lost_error}",
            error_code="lease_lost",
            exit_code=1,
            evidence_ids=evidence_ids,
            changed_paths=list(iter_ctx.metadata.get("changed_paths", [])),
            task_id=iter_ctx.task_id,
            attempt_id=iter_ctx.attempt_id,
        )

    def _start_lease_heartbeat(self, claim) -> None:
        """为当前 claim 启动 daemon 续租线程；间隔为 lease_seconds/3。"""
        self._stop_lease_heartbeat()
        if self._tasklist_manager is None or not self._config.tasklist_id:
            return
        if not callable(getattr(self._tasklist_manager, "renew_lease", None)):
            self._lease_lost_error = "TaskListManager 缺少 renew_lease"
            return
        interval = max(0.05, float(self._config.claim_lease_seconds) / 3.0)
        stop_event = threading.Event()
        self._lease_stop = stop_event

        def renew_loop():
            while not stop_event.wait(interval):
                try:
                    self._tasklist_manager.renew_lease(
                        self._config.tasklist_id,
                        claim.task_id,
                        claim.lease_token,
                        attempt_id=claim.attempt_id,
                        lease_seconds=self._config.claim_lease_seconds,
                    )
                except Exception as exc:
                    self._lease_lost_error = f"{type(exc).__name__}: {exc}"
                    self._log("error", f"[RalphLoop] lease 续约失败: {exc}")
                    return

        thread = threading.Thread(
            target=renew_loop,
            name=f"ralph-lease-{claim.task_id}",
            daemon=True,
        )
        self._lease_thread = thread
        thread.start()

    def _stop_lease_heartbeat(self) -> None:
        """停止当前心跳；daemon 线程不会阻止进程退出。"""
        stop_event = self._lease_stop
        if stop_event is not None:
            stop_event.set()
        thread = self._lease_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._lease_stop = None
        self._lease_thread = None

    def _check_lease(self) -> str:
        """关键写操作前同步核验当前任务/attempt/token 仍为 IN_PROGRESS。"""
        if self._active_claim is None:
            return ""
        if self._lease_lost_error:
            return self._lease_lost_error
        manager = self._tasklist_manager
        claim = self._active_claim
        if manager is None or not callable(getattr(manager, "load_tasklist_checked", None)):
            self._lease_lost_error = "lease checker unavailable"
            return self._lease_lost_error
        try:
            current = manager.load_tasklist_checked(self._config.tasklist_id)
            task = next(item for item in current.tasks if item.task_id == claim.task_id)
            from task_list_manager import TaskStatus

            if task.status != TaskStatus.IN_PROGRESS:
                raise RuntimeError(f"task status={task.status.value}, expected in_progress")
            if task.claim_token != claim.lease_token:
                raise RuntimeError("claim token 已被新 attempt 替换")
            if task.attempt_id and task.attempt_id != claim.attempt_id:
                raise RuntimeError(f"attempt_id={task.attempt_id} != {claim.attempt_id}")
            return ""
        except Exception as exc:
            self._lease_lost_error = f"{type(exc).__name__}: {exc}"
            return self._lease_lost_error

    def _classify_frontier_result(self) -> IterationResult:
        """按 frontier 真实状态决定 0/1/4，不把无 ready 等同于全部完成。"""
        manager = self._tasklist_manager
        tasklist_id = self._config.tasklist_id
        try:
            current = manager.load_tasklist_checked(tasklist_id)
            snapshot = manager.frontier_snapshot(current, require_evidence=True)
        except Exception as exc:
            return IterationResult(
                kind="failed",
                summary=f"frontier 分类失败: {type(exc).__name__}: {exc}",
                error_code="frontier_unverifiable",
                exit_code=1,
            )
        counts = dict(snapshot.get("counts", {}) if isinstance(snapshot, dict) else {})
        if snapshot.waiting or snapshot.needs_info or snapshot.waiting_for_user:
            tasks = list(snapshot.waiting or snapshot.needs_info or snapshot.waiting_for_user)
            reason = "票据等待用户: " + ", ".join(task.task_id for task in tasks[:5])
            return IterationResult(
                kind="waiting",
                summary=reason,
                waiting_reason=reason,
                exit_code=4,
                error_code="frontier_waiting",
            )
        if snapshot.failed or snapshot.blocked or snapshot.in_progress or snapshot.expired_leases:
            groups = []
            for name in ("failed", "blocked", "in_progress", "expired_leases", "evidence_unverified"):
                tasks = getattr(snapshot, name, None) or []
                if tasks:
                    groups.append(f"{name}=" + ",".join(task.task_id for task in tasks[:5]))
            reason = "存在未完成/不可领取票据: " + "; ".join(groups)
            return IterationResult(
                kind="failed",
                summary=reason,
                exit_code=1,
                error_code="frontier_blocked",
            )
        invalid_completed = []
        if self._evidence_store is not None:
            for task in snapshot.completed:
                try:
                    self._strict_completion_verifier(
                        task,
                        list(task.evidence_refs or []),
                        task.attempt_id,
                        None,
                    )
                except Exception as exc:
                    invalid_completed.append((task.task_id, str(exc)))
        else:
            invalid_completed.append(("<evidence-store>", "未配置 EvidenceStore"))
        if invalid_completed:
            details = "; ".join(f"{task_id}: {reason}" for task_id, reason in invalid_completed[:5])
            return IterationResult(
                kind="failed",
                summary=f"completed 票据缺少可验证真实证据: {details}",
                exit_code=1,
                error_code="completed_evidence_invalid",
            )
        total = len(current.tasks)
        finished = len(snapshot.completed) + len(snapshot.cancelled)
        if total > 0 and finished == total and not snapshot.ready and not snapshot.pending:
            return IterationResult(
                kind="success",
                summary=f"全部票据已结束且证据通过（completed+cancelled={finished}/{total}）",
                exit_code=0,
                error_code="frontier_classified",
                goal_completed=True,
            )
        if total == 0:
            return IterationResult(
                kind="failed",
                summary="TaskList 没有任何票据，不能视为目标完成",
                exit_code=1,
                error_code="frontier_empty",
            )
        return IterationResult(
            kind="failed",
            summary=f"无 ready 票据但仍有未结束工作: counts={counts}",
            exit_code=1,
            error_code="frontier_unfinished",
        )

    def _should_stop(self) -> bool:
        """判断是否应停止（短路求值）。

        v2.8.4 新增：连续 retriable 熔断机制（架构师审查 P4.1）。
        当连续 2 次迭代均为 retriable 且原因相似（超时/dispatch 失败）时，
        升级为 fatal 终止循环，避免无限重试浪费资源。
        """
        # 1. max_iterations
        if self._run_state.state.iter_index >= self._config.max_iterations:
            return True
        # 2. max_tokens（0 表示不限制）
        if self._config.max_tokens > 0 and self._run_state.state.cumulative_tokens >= self._config.max_tokens:
            return True
        # 3. stop_when（已通过 _is_stop_when_matched 判断）
        # 4. RunState.status
        if self._run_state.state.status in (
            "completed",
            "aborted",
            "failed",
            "cancelled",
            "waiting_for_user",
        ):
            return True

        # 5. 连续 retriable 熔断（v2.8.4 新增 — 架构师审查 P4.1）
        # 当连续 2 次迭代均为 retriable 且包含超时/dispatch 失败关键词时，终止循环
        # 避免宿主 LLM 不响应时无限重试（每次超时 600 秒，2 次即 20 分钟）
        if len(self._prev_results) >= 2:
            last_two = self._prev_results[-2:]
            if all(r.kind == "retriable" for r in last_two):
                # 检查是否包含超时/dispatch 失败关键词（相同原因判定）
                timeout_keywords = ["timeout", "host_llm_timeout", "dispatch_failed", "无可用 subagent"]
                last_summary = last_two[-1].summary.lower()
                prev_summary = last_two[-2].summary.lower()
                # 两次结果都包含相同类别的超时/dispatch 关键词 → 认为是相同原因
                for kw in timeout_keywords:
                    if kw in last_summary and kw in prev_summary:
                        self._log("error",
                            f"连续 2 次 retriable（关键词={kw}），升级为 fatal 终止循环")
                        return True

        return False

    def _is_stop_when_matched(self) -> bool:
        """检查 stop_when 条件是否匹配。

        简单实现：基于最近 N 次结果的 summary 拼接后做关键词匹配。
        复杂 LLM 评估不在本 Phase 18 范围。
        """
        if not self._config.stop_when:
            return False
        stop_keywords = self._config.stop_when.lower().split()
        if not stop_keywords:
            return False
        # 检查最近 5 次结果的 summary
        recent = self._prev_results[-5:]
        for r in recent:
            summary_lower = r.summary.lower()
            # 所有关键词都需出现
            if all(kw in summary_lower for kw in stop_keywords):
                return True
        return False

    def _backoff_sleep(self, attempt: int) -> None:
        """指数退避 + jitter。"""
        base = self._config.backoff_base_sec
        max_sec = self._config.backoff_max_sec
        sleep_sec = min(max_sec, base * (2 ** max(0, attempt)))
        # ± 10% jitter
        sleep_sec *= random.uniform(0.9, 1.1)
        if sleep_sec > 0.1:
            self._log("info", f"[RalphLoop] 退避 {sleep_sec:.2f}s（attempt={attempt}）")
            time.sleep(sleep_sec)

    def _append_notes_for_iter(self, iter_index: int, result: IterationResult) -> None:
        """把本轮结果追加到 notes.md。"""
        if self._notes_memory is None:
            return
        try:
            from autonomous.notes_memory import NotesSection
            from datetime import datetime, timezone
            section = NotesSection(
                title=f"Iteration {iter_index}: {result.kind}",
                body=(
                    f"## {result.summary}\n\n"
                    f"```\ndiff: +{result.diff_stats[0]} -{result.diff_stats[1]}\n"
                    f"tests: passed={result.test_results[0]} "
                    f"failed={result.test_results[1]} "
                    f"skipped={result.test_results[2]}\n"
                    f"tokens: {result.token_used}\n"
                    f"duration: {result.duration_sec:.2f}s\n"
                    f"committed: {result.committed}\n```"
                ),
                timestamp=datetime.now(timezone.utc).isoformat(),
                iter_index=iter_index,
                tags=[result.kind],
            )
            self._notes_memory.append(section)
        except Exception as e:
            self._log("warn", f"[RalphLoop] append notes 失败: {e}")

    def _build_final_summary(self) -> str:
        """构建最终总结 markdown。"""
        state = self._run_state.state
        success_count = sum(1 for r in self._prev_results if r.kind == "success")
        failed_count = sum(1 for r in self._prev_results if r.kind in ("failed", "retriable"))
        fatal_count = sum(1 for r in self._prev_results if r.kind == "fatal")
        total_tokens = sum(r.token_used for r in self._prev_results)
        total_duration = sum(r.duration_sec for r in self._prev_results)
        return (
            f"## Ralph Run Summary\n\n"
            f"- run_id: {state.run_id}\n"
            f"- status: {state.status}\n"
            f"- iterations: {state.iter_index} (success={success_count}, failed={failed_count}, fatal={fatal_count})\n"
            f"- commits: {state.commits_made}\n"
            f"- tokens: {total_tokens}\n"
            f"- duration: {total_duration:.2f}s\n"
            f"- objective: {state.objective[:200]}\n"
        )


__all__ = [
    "StageKind",
    "LoopConfig",
    "IterationContext",
    "IterationResult",
    "RalphLoopController",
]


def generate_run_id() -> str:
    """生成唯一 run_id（短格式）。"""
    return f"r-{uuid.uuid4().hex[:12]}"
