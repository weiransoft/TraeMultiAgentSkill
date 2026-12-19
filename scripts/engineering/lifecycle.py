#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Real eight-stage project lifecycle executor (minimal vertical slice).

There is deliberately no RalphLoopController here. Stage 6 drains the task
frontier through TaskListManager and one gateway call per task; the outer
WorkflowLoopController owns rollback and iteration limits.
"""

from __future__ import annotations

import hmac
import json
import re
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from engineering.contracts import (
    EXIT_FAILED,
    EXIT_WAITING,
    AgentCallResult,
    normalize_repository_path,
    utc_now,
)
from engineering.gateway import parse_needs_info_output
from engineering.review import ReviewBundleBuilder, ReviewError, ReviewService
from workflow_loop_controller import (
    StageExecutionResult,
    WorkflowStage,
)


_STAGE_AGENTS = {
    WorkflowStage.REQUIREMENTS: "product-manager",
    WorkflowStage.ARCHITECTURE: "architect",
    WorkflowStage.UI_DESIGN: "ui-designer",
    WorkflowStage.TEST_DESIGN: "test-expert",
    WorkflowStage.TASK_BREAKDOWN: "architect",
    WorkflowStage.DEVELOPMENT: "solo-coder",
}

_DIMENSION_PREFIX = {
    "D1": "D1 功能完成度",
    "D2": "D2 集成完整性",
    "D3": "D3 测试正确性",
    "D4": "D4 验收标准",
    "D5": "D5 TODO/FIXME",
    "D6": "D6 文档意图",
}


def parse_test_output(output: str) -> Tuple[int, int, int, int]:
    """Return ``(passed, failed, skipped, total)`` from real test output.

    ``total`` is independently derived. unittest's ``Ran N tests`` is trusted
    only for total count, while failures/errors are parsed conservatively.
    """
    text = str(output or "")
    passed = failed = skipped = 0

    def search(pattern: str) -> int:
        match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        return int(match.group(1)) if match else 0

    passed = search(r"(\d+)\s+(?:passed|passed\b)")
    if passed == 0:
        passed = search(r"passed[=:]\s*(\d+)")
    failed = search(r"(\d+)\s+failed")
    if failed == 0:
        failed = search(r"failed[=:]\s*(\d+)")
    skipped = search(r"(\d+)\s+skipped")
    if skipped == 0:
        skipped = search(r"skipped[=:]\s*(\d+)")
    errors = search(r"(\d+)\s+errors?\b")
    failures = search(r"failures=(\d+)")
    failed = max(failed, errors, failures)

    # "OK (skipped=N)" also contains the standalone OK; parse skip before
    # deriving passed so an all-skipped suite cannot become passed=N.
    ran_total = search(r"Ran\s+(\d+)\s+tests?")
    if ran_total:
        total = ran_total
        if failed == 0 and re.search(r"\bOK\b", text):
            passed = max(0, total - failed - skipped)
        elif failed:
            passed = max(0, total - failed - skipped)
        elif passed:
            # Some custom runners print both Ran N and an explicit passed N.
            # Keep explicit passed only when the counts can balance; callers
            # reject unbalanced totals as unverifiable.
            pass
    else:
        total = passed + failed + skipped
        # pytest may report "1 error" during collection without "failed".
        if errors and not failed:
            total = max(total, errors)
    return passed, failed, skipped, total


from contextlib import contextmanager


@contextmanager
def _heartbeat_scope(heartbeat: "LeaseHeartbeat"):
    try:
        yield heartbeat
    finally:
        heartbeat.stop()


class LeaseHeartbeat:
    """Small daemon lease-renewal loop owned by one task attempt."""

    def __init__(
        self,
        task_manager: Any,
        tasklist_id: str,
        task_id: str,
        lease_token: str,
        attempt_id: str,
        *,
        lease_seconds: float = 1800,
        interval_sec: Optional[float] = None,
        on_lost: Optional[Any] = None,
    ) -> None:
        self.manager = task_manager
        self.tasklist_id = tasklist_id
        self.task_id = task_id
        self.lease_token = lease_token
        self.attempt_id = attempt_id
        self.interval = max(0.01, float(interval_sec or max(1.0, lease_seconds / 3.0)))
        self.on_lost = on_lost
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.lost_error: Optional[BaseException] = None

    def start(self) -> "LeaseHeartbeat":
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="lifecycle-lease-%s" % self.task_id, daemon=True
            )
            self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.manager.renew_lease(
                    self.tasklist_id,
                    self.task_id,
                    self.lease_token,
                    attempt_id=self.attempt_id,
                    lease_seconds=max(60.0, self.interval * 3.0),
                )
            except BaseException as exc:
                self.lost_error = exc
                if self.on_lost is not None:
                    try:
                        self.on_lost(exc)
                    except Exception:
                        pass
                self._stop.set()
                return

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)


class StrictCompletionEvidenceVerifier:
    """Validate real run/task/attempt-scoped passing test evidence.

    Agent output, path ownership and review records are never sufficient.
    Only EvidenceStore records of kind=test, status=passed, rc=0 and positive
    balanced test counts for the same run/task/attempt are accepted.
    """

    def __init__(self, store: Any, run_id: str) -> None:
        self.store = store
        self.run_id = run_id

    def verify(self, task_id: str, attempt_id: str, evidence_refs: Sequence[str]) -> List[str]:
        refs = [str(item) for item in evidence_refs if str(item).strip()]
        if not refs:
            raise ValueError("completion evidence required")
        records = {record.evidence_id: record for record in self.store.list_records()}
        valid: List[str] = []
        passing_tests = 0
        for evidence_id in refs:
            record = records.get(evidence_id)
            if record is None:
                raise ValueError("evidence not found in current run: %s" % evidence_id)
            if record.run_id != self.run_id:
                raise ValueError("evidence run_id mismatch: %s" % evidence_id)
            if record.task_id != task_id or record.attempt_id != attempt_id:
                raise ValueError("evidence task/attempt mismatch: %s" % evidence_id)
            if record.kind != "test":
                # Agent/ownership records may accompany completion evidence;
                # they are scoped above but never count as passing tests.
                continue
            if record.status != "passed" or record.returncode != 0:
                raise ValueError("test evidence is not passing rc=0: %s" % evidence_id)
            metadata = record.metadata or {}
            try:
                passed = int(metadata.get("passed", 0))
                failed = int(metadata.get("failed", 0))
                skipped = int(metadata.get("skipped", 0))
                total = int(metadata.get("total", passed + failed + skipped))
            except (TypeError, ValueError):
                raise ValueError("test evidence counts invalid: %s" % evidence_id)
            if not (
                passed > 0
                and failed == 0
                and total > 0
                and total == passed + failed + skipped
            ):
                raise ValueError("test evidence does not prove positive passed tests: %s" % evidence_id)
            passing_tests += 1
            valid.append(evidence_id)
        if passing_tests == 0:
            raise ValueError("at least one real passing task-scoped test evidence is required")
        return valid


class LifecycleStageExecutor:
    """Execute all eight stages through real gateway/evidence/test services."""

    def __init__(
        self,
        gateway: Any,
        task_manager: Any,
        evidence_store: Any,
        command_authorizer: Any = None,
        test_command: str = "",
        *,
        run_id: str = "",
        run_dir: Optional[Path] = None,
        project_root: Optional[Path] = None,
        doc_paths: Optional[Mapping[str, Path]] = None,
        tasklist_id: str = "",
        tasklist_file: Optional[Path] = None,
        base_sha: str = "",
        objective: str = "",
        spec_doc: Optional[Path] = None,
        standards_doc: Optional[Path] = None,
        spec_na_reason: str = "",
        standards_na_reason: str = "",
        approve_no_tests: str = "",
        approval_file: Optional[Path] = None,
        allow_non_git: bool = False,
        lease_seconds: float = 1800,
        max_task_attempts: int = 3,
        log: Optional[Any] = None,
        max_review_rounds: int = 2,
        git_driver: Any = None,
        git_baseline: Optional[Mapping[str, Any]] = None,
        protected_paths: Optional[Sequence[str]] = None,
        resume_run: bool = False,
        approval_records: Optional[Sequence[Mapping[str, Any]]] = None,
        max_fix_attempts: int = 2,
        review_base: str = "",
    ) -> None:
        self.gateway = gateway.invoke if hasattr(gateway, "invoke") else gateway
        self.task_manager = task_manager
        self.store = evidence_store
        self.run_id = run_id or getattr(evidence_store, "run_id", "")
        self.run_dir = Path(run_dir or getattr(evidence_store, "run_dir", Path.cwd()))
        self.project_root = Path(
            project_root or getattr(evidence_store, "project_root", Path.cwd())
        ).resolve()
        self.command_authorizer = command_authorizer
        self.test_command = str(test_command or "").strip()
        self.doc_paths = dict(doc_paths or {})
        self.tasklist_id = tasklist_id or self.run_id
        self.tasklist_file = Path(tasklist_file).resolve() if tasklist_file else None
        self.base_sha = base_sha
        self.objective = objective
        self.spec_doc = spec_doc
        self.standards_doc = standards_doc
        self.spec_na_reason = spec_na_reason
        self.standards_na_reason = standards_na_reason
        self.approve_no_tests = approve_no_tests
        self.approval_file = approval_file
        self.allow_non_git = allow_non_git
        self.lease_seconds = lease_seconds
        self.max_task_attempts = max_task_attempts
        self.log = log or (lambda level, message: None)
        self.max_review_rounds = max_review_rounds
        self._tasklist_ready = False
        self._last_test: Dict[str, Any] = {}
        self._review_history: Dict[str, Dict[str, Any]] = {}
        self._reopen_requested_iteration = 0
        self._reopen_all_for_stage7_failure = False
        self._last_review_gaps: List[Dict[str, Any]] = []
        self._last_review_findings: List[Dict[str, Any]] = []
        self.git_driver = git_driver
        self.git_baseline = dict(git_baseline or {})
        self.protected_paths = list(protected_paths or [])
        self.resume_run = bool(resume_run)
        self.approval_records = [dict(item) for item in (approval_records or [])]
        self.resume_answers_applied = False
        self.max_fix_attempts = max(0, int(max_fix_attempts))
        self.review_base = str(review_base or "").strip()
        self.completion_verifier = StrictCompletionEvidenceVerifier(self.store, self.run_id)
        self._stage7_failure_evidence: List[str] = []

        # v2.15：生命周期共享状态与外部记忆（<run_dir>/context，位于 .gnhf/runs
        # 下被 gitignore 且被路径归属检查排除）。外部记忆是上下文优化辅助事实源，
        # 证据链与门禁仍以 EvidenceStore 为唯一真源，二者通过 evidence_id 关联。
        self.memory_store = None
        try:
            from external_memory import ExternalMemoryStore

            self.memory_store = ExternalMemoryStore(
                self.run_dir / "context",
                run_id=self.run_id,
                project_root=self.project_root,
            )
        except Exception as exc:
            # 外部记忆不可写不阻断生命周期；但必须留下告警，不得伪装已落盘。
            self.log("WARNING", "外部记忆初始化失败（仅影响上下文优化）：%s" % exc)

    # ------------------------------------------------------------------ #
    # v2.15 外部记忆辅助方法                                              #
    # ------------------------------------------------------------------ #

    def _memory_safe(self, action: str, callback: Any) -> Any:
        """在辅助记忆写入时隔离异常并记录告警，避免影响生命周期主流程。"""
        if self.memory_store is None:
            return None
        try:
            return callback(self.memory_store)
        except Exception as exc:
            self.log("WARNING", "外部记忆%s失败（不影响证据链）：%s" % (action, exc))
            return None

    def _record_agent_memory(
        self,
        stage: WorkflowStage,
        agent_type: str,
        task: str,
        call_context: Mapping[str, Any],
        result: AgentCallResult,
        *,
        evidence_id: str = "",
        task_id: str = "",
        iteration: int = 0,
        kind: str = "agent",
    ) -> str:
        """把单次 Agent 调用结果写入外部记忆，返回 memory_id（失败返回空串）。"""
        def _write(store: Any) -> str:
            summary = (result.error or result.output or result.status or "")[:300]
            record = store.put(
                "agent_result",
                "%s %s 结果" % (stage.value, agent_type),
                {
                    "stage": stage.value,
                    "agent_type": agent_type,
                    "kind": kind,
                    "task_id": task_id,
                    "iteration_index": iteration,
                    "success": result.success,
                    "status": result.status,
                    "output": result.output,
                    "error": result.error,
                    "request_id": result.request_id,
                    "timed_out": result.timed_out,
                    "duration_sec": result.duration_sec,
                    "evidence_id": evidence_id,
                    "task": task[:2000],
                    "context_keys": sorted(str(key) for key in call_context.keys()),
                },
                task_id=task_id,
                summary=summary,
                tags=[stage.value, agent_type, "success" if result.success else "failure"],
                refs=[item for item in (evidence_id, result.request_id) if item],
                metadata={
                    "stage": stage.value,
                    "agent_type": agent_type,
                    "evidence_id": evidence_id,
                    "iteration_index": iteration,
                },
            )
            store.append_scratchpad(
                "%s %s %s：%s"
                % (
                    stage.value,
                    agent_type,
                    "成功" if result.success else "失败",
                    summary[:200],
                ),
                task_id=task_id,
                role=agent_type,
                refs=[record.memory_id] + ([evidence_id] if evidence_id else []),
            )
            store.update_state(
                phase=stage.value,
                current_agent=agent_type,
                last_memory_id=record.memory_id,
                last_agent={
                    "agent_type": agent_type,
                    "stage": stage.value,
                    "success": result.success,
                    "memory_id": record.memory_id,
                    "evidence_id": evidence_id,
                },
            )
            return record.memory_id

        return self._memory_safe("写回 agent 结果", _write) or ""

    def _record_verification_memory(
        self,
        task_id: str,
        command: str,
        result: StageExecutionResult,
        *,
        purpose: str = "",
    ) -> str:
        """把任务级/运行级测试验证结果写入外部记忆并与 evidence_id 关联。"""
        artifacts = result.artifacts if isinstance(result.artifacts, Mapping) else {}
        status = str(
            result.status
            or artifacts.get("test_status")
            or ("passed" if result.success else "failed")
        )
        evidence_ids = list(result.evidence_ids or [])
        summary = str(result.summary or result.error or status)[:300]

        def _write(store: Any) -> str:
            record = store.record_verification(
                task_id or "run",
                command,
                status,
                summary=summary,
                evidence_id=evidence_ids[0] if evidence_ids else "",
                returncode=artifacts.get("returncode"),
                tags=["lifecycle"] + ([purpose] if purpose else []),
                metadata={
                    "run_id": self.run_id,
                    "success": result.success,
                    "evidence_ids": evidence_ids,
                    "test_status": artifacts.get("test_status", ""),
                    "purpose": purpose,
                },
            )
            return record.memory_id

        return self._memory_safe("写回验证结果", _write) or ""

    def _record_planning_memory(
        self,
        stage: WorkflowStage,
        artifacts: Sequence[str],
        summary: str,
        artifact_data: Mapping[str, Any],
        *,
        evidence_id: str = "",
    ) -> None:
        """规划阶段产出文档后记录文件结论（路径 + 摘要 + sha256 + evidence_id）。"""
        if not artifacts:
            return
        sha256_value = str(artifact_data.get("artifact_sha256") or "")

        def _write(store: Any) -> None:
            store.record_file_conclusion(
                str(artifacts[0]),
                summary or "%s 产出文档" % stage.output_name,
                task_id="",
                sha256=sha256_value,
                tags=[stage.value, "planning"],
                metadata={
                    "run_id": self.run_id,
                    "stage": stage.value,
                    "evidence_id": evidence_id,
                    "artifact_paths": list(artifacts),
                },
            )

        self._memory_safe("写回规划文件结论", _write)

    def _record_completion_memory(
        self,
        task: Any,
        summary: str,
        owned_paths: Sequence[str],
        verify_result: StageExecutionResult,
        *,
        iteration: int,
        evidence_ids: Sequence[str],
    ) -> None:
        """任务完成时记录完成事项 + 受影响文件结论。"""
        verification = {
            "status": verify_result.status,
            "success": bool(verify_result.success),
            "evidence_ids": list(verify_result.evidence_ids or []),
        }

        def _write(store: Any) -> None:
            record = store.record_completion(
                task.task_id,
                summary or "任务 %s 已完成" % task.task_id,
                artifacts=list(owned_paths),
                verification=verification,
                agent_type="solo-coder",
                tags=["lifecycle"],
                metadata={
                    "run_id": self.run_id,
                    "iteration_index": iteration,
                    "evidence_ids": list(evidence_ids),
                },
            )
            # 为受影响文件记录结论；sha256 读取失败不影响完成记录。
            import hashlib

            for path in list(owned_paths)[:20]:
                file_sha = ""
                try:
                    full_path = (self.project_root / path).resolve()
                    if full_path.is_file():
                        file_sha = hashlib.sha256(full_path.read_bytes()).hexdigest()
                except (OSError, ValueError):
                    file_sha = ""
                store.record_file_conclusion(
                    path,
                    "任务 %s 修改并通过验证" % task.task_id,
                    task_id=task.task_id,
                    sha256=file_sha,
                    tags=["lifecycle", "development"],
                    metadata={
                        "run_id": self.run_id,
                        "completion_memory_id": record.memory_id,
                        "evidence_ids": list(evidence_ids),
                    },
                )

        self._memory_safe("写回任务完成记录", _write)

    # ------------------------------------------------------------------ #
    # Controller entry and common result helpers
    # ------------------------------------------------------------------ #
    def __call__(
        self, stage: WorkflowStage, context: Dict[str, Any]
    ) -> StageExecutionResult:
        self.run_id = str(context.get("run_id") or self.run_id)
        iteration = int(context.get("iteration_index", 1))
        # 共享状态记录当前阶段（失败不影响主流程）。
        self._memory_safe(
            "更新当前阶段",
            lambda store: store.update_state(phase=stage.value),
        )
        try:
            if stage in _STAGE_AGENTS and stage != WorkflowStage.DEVELOPMENT:
                return self._execute_planning_stage(stage, iteration, context)
            if stage == WorkflowStage.DEVELOPMENT:
                return self._execute_development(iteration, context)
            if stage == WorkflowStage.TEST_VERIFICATION:
                verify_result = self._execute_tests(iteration, context)
                self._record_verification_memory(
                    "", self.test_command, verify_result, purpose="lifecycle-final-test"
                )
                return verify_result
            if stage == WorkflowStage.DOC_CODE_REVIEW:
                return self._execute_review(iteration, context)
        except Exception as exc:
            return self._failed(
                stage,
                "阶段执行异常 %s: %s" % (type(exc).__name__, exc),
                iteration=iteration,
            )
        return self._failed(stage, "未知阶段：%s" % stage, iteration=iteration)

    def _result(
        self,
        stage: WorkflowStage,
        *,
        success: bool,
        summary: str,
        artifacts: Optional[Dict[str, Any]] = None,
        error: str = "",
        status: str = "",
        needs_info: Optional[Sequence[Any]] = None,
        evidence_ids: Optional[Sequence[str]] = None,
        review_status: str = "",
    ) -> StageExecutionResult:
        return StageExecutionResult(
            stage=stage,
            success=success,
            summary=summary,
            artifacts=dict(artifacts or {}),
            error=error,
            status=status or ("completed" if success else "failed"),
            needs_info=list(needs_info or []),
            evidence_ids=list(evidence_ids or []),
            review_status=review_status,
        )

    def _failed(
        self,
        stage: WorkflowStage,
        error: str,
        *,
        iteration: int,
        needs_info: Optional[Sequence[Any]] = None,
        evidence_ids: Optional[Sequence[str]] = None,
        status: str = "failed",
        artifacts: Optional[Dict[str, Any]] = None,
    ) -> StageExecutionResult:
        combined = dict(artifacts or {})
        combined.setdefault("iteration_index", iteration)
        return self._result(
            stage,
            success=False,
            summary=error,
            artifacts=combined,
            error=error,
            status=status,
            needs_info=needs_info or [],
            evidence_ids=evidence_ids,
        )

    def _invoke_agent(
        self,
        stage: WorkflowStage,
        agent_type: str,
        task: str,
        context: Mapping[str, Any],
        *,
        iteration: int,
        kind: str = "agent",
        task_id: str = "",
        attempt_id: str = "",
    ) -> Tuple[Optional[AgentCallResult], Optional[str], Dict[str, Any]]:
        call_context = dict(context)
        call_context.update(
            {
                "run_id": self.run_id,
                "stage": stage.value,
                "stage_number": stage.stage_number,
                "iteration_index": iteration,
                "project_root": str(self.project_root),
                "objective": self.objective,
                "no_commit": True,
                "auto_commit": False,
            }
        )
        # v2.15：向子代理传递共享状态目录；适配器据此生成任务简报、读取当前
        # 任务工作集并把结果回写外部记忆（不再把父上下文历史整体塞进 prompt）。
        if self.memory_store is not None:
            call_context.setdefault("state_dir", str(self.memory_store.root))
        if task_id:
            call_context["task_id"] = task_id
        if attempt_id:
            call_context["attempt_id"] = attempt_id
        if self.base_sha:
            call_context["base_sha"] = self.base_sha
        if self.gateway is None:
            failure = AgentCallResult(
                success=False,
                error="没有可用的 agent gateway，阶段不能视为成功",
                status="error",
            )
            record = self.store.append_agent_result(
                failure,
                stage=stage.value,
                kind=kind,
                task_id=task_id,
                attempt_id=attempt_id,
                iter_index=iteration,
                summary=failure.error,
                metadata={"agent_type": agent_type},
            )
            return failure, record.evidence_id, {}
        try:
            result = self.gateway(agent_type, task, call_context)
            if not isinstance(result, AgentCallResult):
                result = AgentCallResult.from_adapter(result)
        except Exception as exc:
            result = AgentCallResult(
                success=False,
                error="%s: %s" % (type(exc).__name__, exc),
                status="error",
            )
        record = self.store.append_agent_result(
            result,
            stage=stage.value,
            kind=kind,
            task_id=task_id,
            attempt_id=attempt_id,
            iter_index=iteration,
            summary=(result.error or result.output[:300] or result.status),
            metadata={"agent_type": agent_type},
        )
        # v2.15：Agent 结果写入外部记忆；完整输出留在 artifact，父上下文只
        # 保留 memory_id 指针，并更新共享状态 phase/current_agent。
        memory_id = self._record_agent_memory(
            stage,
            agent_type,
            task,
            call_context,
            result,
            evidence_id=record.evidence_id,
            task_id=task_id,
            iteration=iteration,
            kind=kind,
        )
        if memory_id:
            result.metadata["memory_id"] = memory_id
        payload = parse_needs_info_output(result.output)
        return result, record.evidence_id, payload

    @staticmethod
    def _blocking_questions(result: AgentCallResult, payload: Mapping[str, Any]) -> List[Any]:
        status = str(payload.get("status") or "").lower()
        if status in ("needs_info", "waiting_for_user"):
            questions = payload.get("questions") or payload.get("needs_info") or []
            if questions:
                # Preserve question_id/context objects for answers.json; the
                # gateway's flattened result.questions is only a display list.
                return questions if isinstance(questions, list) else [questions]
        if result.questions:
            return list(result.questions)
        return []

    def _input_documents(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for key, path in self.doc_paths.items():
            if not path:
                continue
            resolved = Path(path)
            if not resolved.is_absolute():
                resolved = self.project_root / resolved
            if resolved.is_file():
                try:
                    text = resolved.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                result[key] = {
                    "path": str(resolved),
                    "sha256": self._sha256(text),
                    "content": text[:30000],
                }
        return result

    @staticmethod
    def _sha256(text: str) -> str:
        import hashlib

        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _resolve_project_artifact(self, raw: Any) -> Optional[Path]:
        if not raw:
            return None
        text = str(raw)
        candidate = Path(text)
        if candidate.is_absolute():
            try:
                candidate.resolve().relative_to(self.project_root)
            except (ValueError, OSError):
                return None
        else:
            # Reject traversal and .git even before filesystem access.
            try:
                normalize_repository_path(text)
            except ValueError:
                return None
            candidate = self.project_root / candidate
        try:
            resolved = candidate.resolve()
            resolved.relative_to(self.project_root)
        except (ValueError, OSError):
            return None
        if not resolved.is_file() or resolved.stat().st_size <= 0:
            return None
        return resolved

    def _artifact_candidates(
        self, payload: Mapping[str, Any], expected: Sequence[Path]
    ) -> List[str]:
        raw_values: List[Any] = []
        artifacts = payload.get("artifacts") or payload.get("artifact_paths") or []
        if isinstance(artifacts, (str, Path)):
            raw_values.append(artifacts)
        elif isinstance(artifacts, list):
            for item in artifacts:
                if isinstance(item, Mapping):
                    raw_values.append(item.get("path") or item.get("artifact_path"))
                else:
                    raw_values.append(item)
        raw_values.append(payload.get("artifact_path") or payload.get("output_path"))
        raw_values.extend(str(path) for path in expected)
        resolved: List[str] = []
        for raw in raw_values:
            path = self._resolve_project_artifact(raw)
            if path is not None:
                try:
                    resolved.append(path.relative_to(self.project_root).as_posix())
                except ValueError:
                    resolved.append(str(path))
        return list(dict.fromkeys(resolved))

    # ------------------------------------------------------------------ #
    # Stages 1-5
    # ------------------------------------------------------------------ #
    def _execute_planning_stage(
        self, stage: WorkflowStage, iteration: int, context: Mapping[str, Any]
    ) -> StageExecutionResult:
        agent_type = _STAGE_AGENTS[stage]
        doc_key = {
            WorkflowStage.REQUIREMENTS: "prd",
            WorkflowStage.ARCHITECTURE: "architecture",
            WorkflowStage.UI_DESIGN: "ui_design",
            WorkflowStage.TEST_DESIGN: "test_plan",
        }.get(stage, "")
        expected = [self.doc_paths[doc_key]] if doc_key and self.doc_paths.get(doc_key) else []
        task = self._planning_task(stage)
        call_context = {
            "documents": self._input_documents(),
            "allowed_paths": [
                str(path) for path in self.doc_paths.values() if path
            ],
            "acceptance_criteria": self._acceptance_criteria(),
            "output_protocol": {
                "status": "completed|needs_info|not_applicable",
                "summary": "non-empty summary",
                "artifacts": ["repo-relative non-empty document paths"],
                "questions": ["only for explicit needs_info"],
            },
        }
        if stage == WorkflowStage.TASK_BREAKDOWN and self.tasklist_file is not None:
            try:
                call_context["provided_tasklist"] = json.loads(
                    self.tasklist_file.read_text(encoding="utf-8")
                )
            except (OSError, ValueError) as exc:
                return self._failed(
                    stage,
                    "无法读取 --tasklist-file 供 agent 校验：%s" % exc,
                    iteration=iteration,
                )
        result, evidence_id, payload = self._invoke_agent(
            stage,
            agent_type,
            task,
            call_context,
            iteration=iteration,
            kind="agent-%s" % stage.value,
        )
        if result is None:
            return self._failed(stage, "gateway 未返回结果", iteration=iteration)
        questions = self._blocking_questions(result, payload)
        if questions:
            return self._result(
                stage,
                success=False,
                summary="等待用户补充信息",
                error="agent needs_info",
                status="needs_info",
                needs_info=questions,
                evidence_ids=[evidence_id] if evidence_id else [],
                artifacts={"waiting_reason": "needs_info"},
            )
        if not result.success or result.timed_out:
            return self._failed(
                stage,
                result.error or ("agent 超时" if result.timed_out else "agent 调用失败"),
                iteration=iteration,
                evidence_ids=[evidence_id] if evidence_id else [],
                artifacts={"request_id": result.request_id},
            )
        summary = str(payload.get("summary") or "").strip()
        if not summary:
            # A nonempty textual response is still a structured execution note,
            # but it cannot substitute for a document artifact below.
            summary = result.output.strip()[:500]
        if not summary:
            return self._failed(
                stage,
                "agent 返回空结果，无法确认阶段产出",
                iteration=iteration,
                evidence_ids=[evidence_id] if evidence_id else [],
            )

        if stage == WorkflowStage.TASK_BREAKDOWN:
            return self._import_task_breakdown(
                stage, iteration, result, payload, evidence_id, summary
            )

        na_reason = str(payload.get("na_reason") or payload.get("reason") or "").strip()
        if stage == WorkflowStage.UI_DESIGN and str(payload.get("status")).lower() == "not_applicable":
            if not na_reason:
                return self._failed(
                    stage,
                    "UI 返回 not_applicable 但缺少理由，不能静默跳过",
                    iteration=iteration,
                    evidence_ids=[evidence_id] if evidence_id else [],
                )
            return self._result(
                stage,
                success=True,
                summary="UI 明确不适用：%s" % na_reason,
                status="not_applicable",
                evidence_ids=[evidence_id] if evidence_id else [],
                artifacts={
                    "ui_not_applicable": True,
                    "ui_na_reason": na_reason,
                    "ui_na_source": "agent_with_explicit_reason",
                },
            )

        artifacts = self._artifact_candidates(payload, expected)
        if not artifacts:
            return self._failed(
                stage,
                "%s 未返回或写入非空文档 artifact；仅有既有文件 exists 不足以通过"
                % stage.output_name,
                iteration=iteration,
                evidence_ids=[evidence_id] if evidence_id else [],
                artifacts={"agent_summary": summary},
            )
        key = "%s_path" % doc_key if doc_key else "artifact_paths"
        artifact_data: Dict[str, Any] = {
            key: artifacts[0],
            "artifact_paths": artifacts,
            "agent_summary": summary,
            "artifact_sha256": self._sha256(
                (self.project_root / artifacts[0]).read_text(encoding="utf-8", errors="replace")
            ),
        }
        if doc_key:
            # The conventional PRD may not have existed when paths were
            # discovered. Register the newly produced artifact for D1-D6.
            self.doc_paths[doc_key] = self.project_root / artifacts[0]
        # v2.15：规划产物记录文件结论，后续阶段按需检索而不必重读全量文档。
        self._record_planning_memory(
            stage,
            artifacts,
            summary,
            artifact_data,
            evidence_id=evidence_id or "",
        )
        return self._result(
            stage,
            success=True,
            summary=summary,
            status="completed",
            evidence_ids=[evidence_id] if evidence_id else [],
            artifacts=artifact_data,
        )

    def _agent_reference_context(self, task: Any, limit: int = 8) -> Dict[str, Any]:
        documents = {}
        for key, path in self.doc_paths.items():
            if path:
                documents[key] = str(path)
        evidence_refs = []
        try:
            records = self.store.list_records()[-limit:]
            for record in records:
                output_path = ""
                try:
                    output_path = str(self.store.resolve_record_output(record))
                except Exception:
                    output_path = ""
                evidence_refs.append({
                    "evidence_id": record.evidence_id,
                    "kind": record.kind,
                    "status": record.status,
                    "summary": record.summary[:300],
                    "output_path": output_path,
                })
        except Exception:
            pass
        return {
            "document_paths": documents,
            "prd_path": documents.get("prd", ""),
            "architecture_path": documents.get("architecture", ""),
            "test_plan_path": documents.get("test_plan", ""),
            "spec_path": documents.get("spec", ""),
            "spec_refs": list(getattr(task, "spec_refs", []) or []),
            "requirement_evidence": dict(getattr(task, "requirement_evidence", {}) or {}),
            "recent_evidence": evidence_refs,
        }

    def _planning_task(self, stage: WorkflowStage) -> str:
        base = (
            "执行八阶段生命周期的%s。objective=%s。既有文档只是输入，必须由你"
            "核对完整性、更新或明确确认适用；不得只报告文件存在。只能修改"
            "objective 所需且由上下文允许的文档，禁止 commit/push。"
            % (stage.output_name, self.objective)
        )
        if stage == WorkflowStage.REQUIREMENTS:
            return base + " 输出 PRD 路径、非空摘要和可验收 AC；信息冲突时返回 needs_info/questions。"
        if stage == WorkflowStage.ARCHITECTURE:
            return base + " 输出架构文档路径、模块/集成与允许修改范围。"
        if stage == WorkflowStage.UI_DESIGN:
            return base + " 若无 UI，必须返回 status=not_applicable 和具体需求/架构理由。"
        if stage == WorkflowStage.TEST_DESIGN:
            return base + " 将 AC 映射到真实测试，输出测试计划路径。"
        return base

    def _acceptance_criteria(self) -> List[str]:
        criteria: List[str] = []
        for path in self.doc_paths.values():
            if not path:
                continue
            resolved = Path(path)
            if not resolved.is_absolute():
                resolved = self.project_root / resolved
            if not resolved.is_file():
                continue
            try:
                text = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                if re.search(r"\bAC[-_]?\d{3}\b", line, re.IGNORECASE):
                    criteria.append(line.strip()[:500])
        return list(dict.fromkeys(criteria))[:100]

    def _prepare_tasklist(self) -> None:
        if self._tasklist_ready:
            return
        existing = self.task_manager.load_tasklist(self.tasklist_id)
        if existing is None:
            from task_list_manager import TaskList

            initial = TaskList(
                tasklist_id=self.tasklist_id,
                name="Lifecycle %s" % self.run_id,
                description=self.objective[:1000],
                base_sha=self.base_sha,
                run_id=self.run_id,
            )
            if not self.task_manager.save_tasklist(initial):
                raise RuntimeError("无法初始化任务清单：%s" % self.tasklist_id)
        if self.tasklist_file is not None:
            if not self.tasklist_file.is_file():
                raise ValueError("tasklist-file 不存在：%s" % self.tasklist_file)
            current = self.task_manager.load_tasklist(self.tasklist_id)
            if current is not None and current.tasks:
                # Explicit reuse must not silently duplicate imported IDs.
                self._tasklist_ready = True
                return
            self.task_manager.import_items(
                self.tasklist_id,
                source_file=str(self.tasklist_file),
                source_path=str(self.tasklist_file),
            )
        self._tasklist_ready = True

    def _import_task_breakdown(
        self,
        stage: WorkflowStage,
        iteration: int,
        result: AgentCallResult,
        payload: Mapping[str, Any],
        evidence_id: Optional[str],
        summary: str,
    ) -> StageExecutionResult:
        self._prepare_tasklist()
        current = self.task_manager.load_tasklist(self.tasklist_id)
        existing_count = len(current.tasks) if current else 0
        if existing_count == 0:
            raw_tasks = payload.get("tasks") or payload.get("task_list") or payload.get("items")
            if not isinstance(raw_tasks, list) or not raw_tasks:
                return self._failed(
                    stage,
                    "任务分解缺少可校验的 tasks JSON 数组；不接受随意 Markdown 表格",
                    iteration=iteration,
                    evidence_ids=[evidence_id] if evidence_id else [],
                )
            tasks = self._validate_new_tasks(raw_tasks)
            for task in tasks:
                task.setdefault("run_id", self.run_id)
                task.setdefault("created_by_run_id", self.run_id)
                task.setdefault("base_sha", self.base_sha)
            self.task_manager.import_items(self.tasklist_id, tasks)
        current = self.task_manager.load_tasklist(self.tasklist_id)
        if current is None:
            raise ValueError("任务清单导入后仍无法读取：%s" % self.tasklist_id)
        if not current.tasks:
            return self._failed(
                stage,
                "任务清单为空，不能进入开发",
                iteration=iteration,
                evidence_ids=[evidence_id] if evidence_id else [],
            )
        return self._result(
            stage,
            success=True,
            summary="%s；任务数=%d" % (summary, len(current.tasks)),
            evidence_ids=[evidence_id] if evidence_id else [],
            artifacts={
                "tasklist_id": self.tasklist_id,
                "task_count": len(current.tasks),
                "tasklist_path": str(
                    self.task_manager._get_tasklist_path(self.tasklist_id)
                ),
                "agent_summary": summary,
            },
        )

    def _validate_new_tasks(self, tasks: Sequence[Any]) -> List[Dict[str, Any]]:
        validated: List[Dict[str, Any]] = []
        for position, raw in enumerate(tasks):
            if not isinstance(raw, Mapping):
                raise ValueError("tasks[%d] 必须是 object" % position)
            item = dict(raw)
            task_id = str(item.get("task_id") or item.get("id") or "").strip()
            if not task_id:
                raise ValueError("tasks[%d] 缺少 task_id" % position)
            item["task_id"] = task_id
            ac = item.get("acceptance_criteria") or []
            if not isinstance(ac, list) or not ac or not all(str(x).strip() for x in ac):
                raise ValueError("任务 %s 必须提供非空 acceptance_criteria 数组" % task_id)
            allowed = item.get("allowed_paths")
            if allowed is None:
                allowed = item.get("paths")
            if allowed is None and "allowed_paths" not in item:
                # outputs may serve as an explicit legacy path declaration,
                # but a completely missing ownership field is still rejected.
                allowed = item.get("outputs")
            if not isinstance(allowed, list):
                raise ValueError(
                    "任务 %s 必须提供 allowed_paths 数组；空数组表示旧归因模式"
                    % task_id
                )
            normalized: List[str] = []
            for path in allowed:
                normalized.append(normalize_repository_path(str(path)))
            item["allowed_paths"] = normalized
            reqs = item.get("requirement_ids") or []
            if not isinstance(reqs, list):
                raise ValueError("任务 %s 的 requirement_ids 必须是数组" % task_id)
            reqs = [str(x).strip() for x in reqs if str(x).strip()]
            synthetic = [
                req for req in reqs
                if req.startswith("REQ:%s:" % task_id)
                or req.startswith("REQ-%s-" % task_id)
            ]
            if synthetic:
                raise ValueError(
                    "任务 %s 包含自引用/合成 requirement_ids=%r；必须使用真实 PRD 需求 ID"
                    % (task_id, synthetic)
                )
            # Empty requirement_ids are retained as empty here; the task is
            # transitioned to NEEDS_INFO before claim by
            # _ensure_task_requirement_ids. Never manufacture REQ:<task>:AC.
            if not item.get("assigned_agent"):
                item["assigned_agent"] = "solo-coder"
            validated.append(item)
        return validated

    # ------------------------------------------------------------------ #
    # Stage 6: one real gateway call per claimed task, no nested Ralph
    # ------------------------------------------------------------------ #
    def _execute_development(
        self, iteration: int, context: Mapping[str, Any]
    ) -> StageExecutionResult:
        self._prepare_tasklist()
        requirement_blocks = self._ensure_task_requirement_ids()
        if requirement_blocks:
            questions = []
            for item in requirement_blocks:
                questions.extend(item["questions"])
            return self._result(
                WorkflowStage.DEVELOPMENT,
                success=False,
                summary="任务缺少真实需求映射，等待产品/用户确认",
                status="needs_info",
                needs_info=questions,
                artifacts={"requirement_blocks": requirement_blocks},
            )
        reopened_ids = self._reopen_review_failed_tasks(iteration)
        completed: List[str] = []
        evidence_ids: List[str] = []
        claims = 0
        pending_claim = self._resume_in_progress_claim()
        self._active_heartbeat: Optional[LeaseHeartbeat] = None
        try:
            return self._development_claim_loop(
                iteration, completed, evidence_ids, pending_claim, reopened_ids
            )
        finally:
            if self._active_heartbeat is not None:
                self._active_heartbeat.stop()
                self._active_heartbeat = None

    def _development_claim_loop(
        self,
        iteration: int,
        completed: List[str],
        evidence_ids: List[str],
        pending_claim: Any,
        reopened_ids: List[str],
    ) -> StageExecutionResult:
        return self._development_claim_loop_inner(
            iteration, completed, evidence_ids, pending_claim, reopened_ids
        )

    def _development_claim_loop_inner(
        self,
        iteration: int,
        completed: List[str],
        evidence_ids: List[str],
        pending_claim: Any,
        reopened_ids: List[str],
    ) -> StageExecutionResult:
        heartbeat: Optional[LeaseHeartbeat] = None
        lease_lost: List[BaseException] = []
        claims = 0
        while True:
            if pending_claim is not None:
                claim = pending_claim
                pending_claim = None
            else:
                claim = self.task_manager.claim_next(
                    self.tasklist_id,
                    run_id=self.run_id,
                    agent_id="lifecycle-solo-coder",
                    lease_seconds=self.lease_seconds,
                    max_attempts=self.max_task_attempts,
                    base_sha=self.base_sha,
                )
            if claim is None:
                break
            claims += 1
            task = claim.task
            # v2.15：共享状态标记当前任务，工作集只呈现该任务的记忆指针。
            self._memory_safe(
                "更新当前任务",
                lambda store, tid=task.task_id: store.update_state(
                    current_task_id=tid, phase="development"
                ),
            )
            lease_lost: List[BaseException] = []
            heartbeat = LeaseHeartbeat(
                self.task_manager,
                self.tasklist_id,
                task.task_id,
                claim.lease_token,
                claim.attempt_id,
                lease_seconds=self.lease_seconds,
                on_lost=lambda exc, bucket=lease_lost: bucket.append(exc),
            ).start()
            self._active_heartbeat = heartbeat
            task_context = {
                "task": task.to_dict(),
                "task_id": task.task_id,
                "attempt_id": claim.attempt_id,
                "resume_answers_applied": bool(self.resume_run or self.resume_answers_applied),
                "acceptance_criteria": list(task.acceptance_criteria),
                "requirement_ids": list(task.requirement_ids),
                "allowed_paths": list(task.allowed_paths),
                "changed_paths": list(task.changed_paths),
                "lease_token": claim.lease_token,
                "run_dir": str(self.run_dir),
                **self._agent_reference_context(task),
                "instructions": (
                    "只修改 allowed_paths 内文件；实现全部 AC；运行必要的本地检查；"
                    "禁止 git add/commit/checkout/clean/push；完成后返回非空摘要、"
                    "artifact/changed_paths；需要澄清时返回显式 needs_info JSON。"
                ),
            }
            prompt = (
                "实现任务 %s：%s\n描述：%s\n验收标准：%s\n允许路径：%s\n"
                "不得 commit，不得修改允许范围之外的文件。"
                % (
                    task.task_id,
                    task.title,
                    task.description,
                    json.dumps(task.acceptance_criteria, ensure_ascii=False),
                    ", ".join(task.allowed_paths),
                )
            )
            before_ownership, before_error = self._ownership_snapshot()
            resumed_with_lease = bool(
                self.resume_run and not any(q.get("answer") for q in (task.needs_info or []))
            )
            if before_error:
                self._safe_transition(
                    task.task_id,
                    "failed",
                    claim,
                    last_failure_kind="ownership_baseline_unavailable",
                    last_error=before_error[:1000],
                )
                return self._development_failure(
                    task.task_id, claim, before_error, evidence_ids, iteration
                )
            if resumed_with_lease:
                # Code was already produced before the wait; do not invoke a
                # second developer just to resume the suspended verification.
                result = AgentCallResult(success=True, output="resume existing task attempt")
                evidence_id = ""
                payload = {"summary": "resume existing task attempt"}
            else:
                result, evidence_id, payload = self._invoke_agent(
                    WorkflowStage.DEVELOPMENT,
                    "solo-coder",
                    prompt,
                    task_context,
                    iteration=iteration,
                    kind="agent-development",
                    task_id=task.task_id,
                    attempt_id=claim.attempt_id,
                )
            if evidence_id:
                evidence_ids.append(evidence_id)
            if result is None:
                return self._development_failure(
                    task.task_id, claim, "gateway 未返回结果", evidence_ids, iteration
                )
            questions = self._blocking_questions(result, payload)
            if questions:
                self._transition_waiting(task, claim, questions)
                return self._result(
                    WorkflowStage.DEVELOPMENT,
                    success=False,
                    summary="任务 %s 等待用户信息" % task.task_id,
                    status="needs_info",
                    needs_info=questions,
                    evidence_ids=evidence_ids,
                    artifacts={"task_id": task.task_id, "attempt_id": claim.attempt_id},
                )
            if not result.success or result.timed_out:
                error = result.error or "开发 agent 调用失败/超时"
                self._safe_transition(
                    task.task_id,
                    "failed",
                    claim,
                    last_failure_kind="agent_call_failed",
                    last_error=error[:1000],
                )
                return self._development_failure(
                    task.task_id, claim, error, evidence_ids, iteration
                )
            summary = str(payload.get("summary") or result.output.strip()[:500]).strip()
            if not summary:
                error = "开发 agent 未返回非空结构化结果，不能视为任务完成"
                self._safe_transition(
                    task.task_id,
                    "failed",
                    claim,
                    last_failure_kind="empty_development_result",
                    last_error=error,
                )
                return self._development_failure(
                    task.task_id, claim, error, evidence_ids, iteration
                )
            declared_paths = self._normalize_changed_paths(
                payload.get("changed_paths") or payload.get("artifacts") or task.outputs
            )
            owned_paths, ownership_error, ownership_kind, ownership_meta = self._check_task_ownership(
                task, before_ownership, declared_paths
            )
            if ownership_error:
                conflict_questions = [{
                    "question_id": "path-ownership-%s" % task.task_id,
                    "question": ownership_error,
                    "context": "请恢复/确认路径归属后再续跑；现场未回滚、未提交",
                    "blocking": True,
                }]
                if ownership_kind == "protected_path_modified":
                    self._safe_transition(
                        task.task_id,
                        "waiting_for_user",
                        claim,
                        needs_info=conflict_questions,
                        waiting_reason=ownership_error,
                        changed_paths=owned_paths,
                        last_failure_kind=ownership_kind,
                        last_error=ownership_error[:1000],
                    )
                    status = "needs_info"
                else:
                    self._safe_transition(
                        task.task_id,
                        "waiting_for_user",
                        claim,
                        needs_info=conflict_questions,
                        waiting_reason=ownership_error,
                        changed_paths=owned_paths,
                        last_failure_kind=ownership_kind or "paths_outside_allowed",
                        last_error=ownership_error[:1000],
                    )
                    status = "needs_info"
                ownership_evidence = self._record_ownership(
                    task, claim, iteration, ownership_kind or "ownership_error",
                    ownership_error, owned_paths, ownership_meta,
                )
                if ownership_evidence:
                    evidence_ids.append(ownership_evidence)
                return self._result(
                    WorkflowStage.DEVELOPMENT,
                    success=False,
                    summary=ownership_error,
                    error=ownership_error,
                    status=status,
                    needs_info=conflict_questions,
                    evidence_ids=evidence_ids,
                    artifacts={
                        "task_id": task.task_id,
                        "attempt_id": claim.attempt_id,
                        "changed_paths": owned_paths,
                        "ownership": ownership_meta,
                        "preserved_worktree": True,
                        "rollback_performed": False,
                        "commit_performed": False,
                    },
                )
            ownership_evidence = self._record_ownership(
                task, claim, iteration, "passed", "", owned_paths, ownership_meta
            )
            if ownership_evidence:
                evidence_ids.append(ownership_evidence)
            if lease_lost:
                heartbeat.stop()
                return self._lease_lost_failure(task, claim, lease_lost[0], evidence_ids, iteration)
            verify_result = self._task_verify(iteration, claim)
            if verify_result.evidence_ids:
                evidence_ids.extend(verify_result.evidence_ids)
            fix_attempt = 0
            while not verify_result.success and fix_attempt < self.max_fix_attempts:
                if verify_result.status == "needs_info" or verify_result.needs_info:
                    return self._development_waiting_from_verify(
                        task, claim, verify_result, evidence_ids
                    )
                fix_attempt += 1
                fix_ok, fix_evidence, fix_ownership = self._run_fix_gateway(
                    iteration, claim, verify_result, fix_attempt
                )
                evidence_ids.extend(fix_evidence)
                if not fix_ok:
                    if fix_ownership.get("kind") in (
                        "paths_outside_allowed", "protected_path_modified",
                        "ownership_check_failed",
                    ):
                        return self._ownership_waiting_result(
                            task, claim, iteration, evidence_ids, fix_ownership
                        )
                    self._safe_transition(
                        task.task_id,
                        "failed",
                        claim,
                        last_failure_kind="fix_gateway_failed",
                        last_error=verify_result.error[:1000],
                    )
                    return self._development_failure(
                        task.task_id,
                        claim,
                        "fix gateway 失败，任务未验证完成",
                        evidence_ids,
                        iteration,
                    )
                if fix_ownership.get("owned_paths"):
                    owned_paths = list(dict.fromkeys(owned_paths + fix_ownership["owned_paths"]))
                if lease_lost:
                    heartbeat.stop()
                    return self._lease_lost_failure(task, claim, lease_lost[0], evidence_ids, iteration)
                verify_result = self._task_verify(iteration, claim)
                if verify_result.evidence_ids:
                    evidence_ids.extend(verify_result.evidence_ids)
            if lease_lost:
                heartbeat.stop()
                return self._lease_lost_failure(task, claim, lease_lost[0], evidence_ids, iteration)
            try:
                self._assert_lease_current(claim)
            except Exception as exc:
                heartbeat.stop()
                return self._lease_lost_failure(task, claim, exc, evidence_ids, iteration)
            if not verify_result.success:
                if verify_result.status == "needs_info" or verify_result.needs_info:
                    return self._development_waiting_from_verify(
                        task, claim, verify_result, evidence_ids
                    )
                self._safe_transition(
                    task.task_id,
                    "failed",
                    claim,
                    last_failure_kind="task_verification_failed",
                    last_error=verify_result.error[:1000],
                )
                return self._development_failure(
                    task.task_id,
                    claim,
                    "任务级验证失败/不可验证，未 complete，下游不得解锁：%s"
                    % verify_result.error,
                    evidence_ids,
                    iteration,
                )
            test_evidence_ids = list(verify_result.evidence_ids)
            try:
                verified_test_ids = self.completion_verifier.verify(
                    task.task_id, claim.attempt_id, test_evidence_ids
                )
            except ValueError as exc:
                self._safe_transition(
                    task.task_id,
                    "failed",
                    claim,
                    last_failure_kind="completion_evidence_invalid",
                    last_error=str(exc)[:1000],
                )
                return self._development_failure(
                    task.task_id,
                    claim,
                    "完成证据核验失败：%s" % exc,
                    evidence_ids,
                    iteration,
                )
            try:
                self._assert_lease_current(claim)
            except Exception as exc:
                heartbeat.stop()
                return self._lease_lost_failure(task, claim, exc, evidence_ids, iteration)
            # Final ownership check immediately before completion.
            final_paths, final_error, final_kind, final_meta = self._check_task_ownership(
                task, before_ownership, owned_paths
            )
            if final_error:
                heartbeat.stop()
                final_meta["owned_paths"] = final_paths
                return self._ownership_waiting_result(
                    task, claim, iteration, evidence_ids,
                    {"error": final_error, "kind": final_kind, **final_meta},
                )
            owned_paths = list(dict.fromkeys(owned_paths + final_paths))
            completion_refs = [
                x for x in (evidence_id, ownership_evidence, *verified_test_ids) if x
            ]
            complete_kwargs: Dict[str, Any] = {}
            try:
                import inspect

                if "evidence_verifier" in inspect.signature(
                    self.task_manager.complete_task
                ).parameters:
                    def _evidence_verifier(task_obj: Any, refs: Any, attempt_id: Any, lease: Any):
                        self.completion_verifier.verify(
                            task_obj.task_id,
                            attempt_id or claim.attempt_id,
                            list(refs or []),
                        )

                    complete_kwargs["evidence_verifier"] = _evidence_verifier
            except (TypeError, ValueError):
                pass
            self.task_manager.complete_task(
                self.tasklist_id,
                task.task_id,
                lease_token=claim.lease_token,
                attempt_id=claim.attempt_id,
                evidence_refs=completion_refs,
                completion_reason="real task-scoped tests passed + path ownership evidence",
                changed_paths=owned_paths,
                outputs=owned_paths,
                run_id=self.run_id,
                **complete_kwargs,
            )
            # v2.15：任务完成写入外部记忆（完成事项 + 验证摘要 + 文件结论）。
            self._record_completion_memory(
                task,
                summary,
                owned_paths,
                verify_result,
                iteration=iteration,
                evidence_ids=completion_refs,
            )
            completed.append(task.task_id)
        current = self.task_manager.load_tasklist(self.tasklist_id)
        incomplete = [
            {"task_id": task.task_id, "status": task.status.value, "last_error": task.last_error}
            for task in (current.tasks if current else [])
            if task.status.value != "completed"
        ]
        if incomplete:
            return self._failed(
                WorkflowStage.DEVELOPMENT,
                "frontier 未排空，不能声称代码已就绪：%s"
                % json.dumps(incomplete, ensure_ascii=False)[:1500],
                iteration=iteration,
                evidence_ids=evidence_ids,
                artifacts={"incomplete_tasks": incomplete, "executed_task_ids": completed},
            )
        return self._result(
            WorkflowStage.DEVELOPMENT,
            success=True,
            summary="本轮领取并完成 %d 个任务；累计完成 %s"
            % (len(completed), ", ".join(completed) or "无待领取任务"),
            evidence_ids=evidence_ids,
            artifacts={
                "executed_task_ids": completed,
                "reopened_task_ids": reopened_ids,
                "previous_test_failure_evidence": list(self._stage7_failure_evidence),
                "claim_count": claims,
                "tasklist_id": self.tasklist_id,
                "development_completed": bool(completed) or self._all_tasks_completed(),
                "no_commit": True,
            },
        )

    def _resume_in_progress_claim(self) -> Any:
        """Reconstruct a still-leased claim only when it is safe to resume.

        NEEDS_INFO/WAITING_FOR_USER answers move the ticket back to PENDING
        and clear its token, so those are claimed normally. An IN_PROGRESS
        ticket may resume verification only with an unexpired lease.
        """
        if not self.resume_run:
            return None
        current = self.task_manager.load_tasklist(self.tasklist_id)
        if current is None:
            return None
        for task in current.tasks:
            if task.status.value != "in_progress" or not task.claim_token:
                continue
            if any(q.get("answer") for q in (task.needs_info or [])):
                # A question was answered in this attempt. Re-run development
                # with the answer rather than treating the old attempt as a
                # command-only suspension.
                continue
            if task.lease_expires_at:
                from datetime import datetime, timezone

                try:
                    expires = datetime.fromisoformat(task.lease_expires_at.replace("Z", "+00:00"))
                    if expires.tzinfo is None:
                        expires = expires.replace(tzinfo=timezone.utc)
                    if expires <= datetime.now(timezone.utc):
                        self.task_manager.recover_expired_leases(self.tasklist_id)
                        return None
                except ValueError:
                    return None
            from task_list_manager import ClaimResult

            return ClaimResult(
                task=task,
                attempt_id=task.attempt_id,
                lease_token=task.claim_token,
                revision=current.revision,
            )
        return None

    def _assert_lease_current(self, claim: Any) -> None:
        current = self.task_manager.load_tasklist_checked(self.tasklist_id)
        task = next(item for item in current.tasks if item.task_id == claim.task_id)
        if task.status.value != "in_progress":
            raise RuntimeError("task status is no longer in_progress: %s" % task.status.value)
        if task.attempt_id != claim.attempt_id:
            raise RuntimeError("task attempt changed; old worker cannot complete")
        if not hmac.compare_digest(task.claim_token or "", claim.lease_token or ""):
            raise RuntimeError("lease token changed or lost")

    def _lease_lost_failure(
        self, task: Any, claim: Any, exc: BaseException, evidence_ids: List[str], iteration: int
    ) -> StageExecutionResult:
        return self._failed(
            WorkflowStage.DEVELOPMENT,
            "lease_lost，停止后续 verify/complete，未 commit/rollback：%s" % exc,
            iteration=iteration,
            evidence_ids=evidence_ids,
            artifacts={
                "task_id": task.task_id,
                "attempt_id": claim.attempt_id,
                "error_code": "lease_held",
                "lease_lost": True,
            },
        )

    def _ownership_snapshot(self) -> Tuple[Dict[str, Any], str]:
        """Capture pre-attempt content hashes without using Git history as diff."""
        if self.git_driver is None:
            return {"non_git": True}, ""
        result = self.git_driver.changed_paths_since(
            self.git_baseline or self.run_dir / "preflight_baseline.json",
            self.protected_paths,
        )
        if not result.success:
            return {}, result.error_message or result.error_code or "无法读取归属基线"
        return {
            "path_hashes": dict(result.metadata.get("path_hashes", {})),
            "changed_before": list(result.metadata.get("changed_paths", [])),
            "protected_changes_before": list(result.metadata.get("protected_changes", [])),
            "head_changed": bool(result.metadata.get("head_changed")),
            "index_changed": bool(result.metadata.get("index_changed")),
            "current_head": str(result.metadata.get("current_head") or ""),
            "current_index_hash": str(result.metadata.get("current_index_hash") or ""),
        }, ""

    def _check_task_ownership(
        self,
        task: Any,
        before: Mapping[str, Any],
        declared_paths: List[str],
    ) -> Tuple[List[str], str, str, Dict[str, Any]]:
        """Return owned paths / error / stable error code / audit metadata.

        Git mode compares current hashes with the immediately preceding
        attempt snapshot, so planning documents and earlier task changes are
        not reclassified. Non-Git mode can only validate agent declarations.
        """
        allowed = list(task.allowed_paths or [])
        previously_owned = list(task.changed_paths or [])
        if self.git_driver is None or self.allow_non_git:
            meta = {
                "mode": "non_git_declaration_only",
                "declared_paths": declared_paths,
                "allowed_paths": allowed,
                "warning": "非 Git 模式无法发现 agent 未声明的实际文件写入",
            }
            if self.git_driver is not None and getattr(
                self.git_driver, "is_git_repo", lambda: False
            )() and not self.allow_non_git:
                return (
                    list(dict.fromkeys(previously_owned + declared_paths)),
                    "Git 归属驱动器不可用，fail closed",
                    "ownership_check_failed",
                    meta,
                )
            protected_hits = sorted(set(declared_paths) & set(self.protected_paths))
            if protected_hits:
                return (
                    list(dict.fromkeys(previously_owned + declared_paths)),
                    "声明修改了受保护路径：%s" % ", ".join(protected_hits),
                    "protected_path_modified",
                    {**meta, "protected_conflicts": protected_hits},
                )
            outside = sorted(set(declared_paths) - set(allowed)) if allowed else []
            if outside:
                return (
                    list(dict.fromkeys(previously_owned + declared_paths)),
                    "声明修改了 allowed_paths 之外路径：%s" % ", ".join(outside),
                    "paths_outside_allowed",
                    {**meta, "outside_paths": outside},
                )
            owned = list(dict.fromkeys(previously_owned + declared_paths))
            return owned, "", "", meta

        after, error = self._ownership_snapshot()
        if error:
            return (
                list(dict.fromkeys(previously_owned + declared_paths)),
                error,
                "ownership_check_failed",
                {"mode": "git", "error": error},
            )
        before_hashes = dict(before.get("path_hashes", {}))
        after_hashes = dict(after.get("path_hashes", {}))
        candidate_paths = set(before_hashes) | set(after_hashes)
        attempt_changed = sorted(
            path for path in candidate_paths
            if before_hashes.get(path) != after_hashes.get(path)
        )
        attempt_changed = [
            path for path in attempt_changed
            if not path.startswith(".gnhf/runs/")
        ]
        head_changed = (
            before.get("current_head") != after.get("current_head")
            if before.get("current_head")
            else bool(after.get("head_changed"))
        )
        index_changed = (
            before.get("current_index_hash") != after.get("current_index_hash")
            if before.get("current_index_hash")
            else bool(after.get("index_changed"))
        )
        audit = {
            "mode": "git",
            "declared_paths": declared_paths,
            "attempt_changed_paths": attempt_changed,
            "allowed_paths": allowed,
            "previously_owned_paths": previously_owned,
            "effective_allowed_paths": allowed or [],
            "protected_paths": self.protected_paths,
            "head_changed": head_changed,
            "index_changed": index_changed,
        }
        if head_changed or index_changed:
            # A commit/index mutation cannot be attributed safely from the
            # worktree hash diff. Treat it as an ownership violation instead
            # of claiming no modified paths.
            error = "检测到本 attempt 内 HEAD/index 被修改；lifecycle 默认禁止 commit/staging"
            return (
                list(dict.fromkeys(previously_owned + attempt_changed + declared_paths)),
                error,
                "git_history_or_index_modified",
                {**audit, "outside_paths": [], "protected_conflicts": []},
            )
        # Empty allowed_paths is the legacy attribution mode: new non-protected
        # changes in this attempt may be registered as owned, while protected
        # paths remain hard boundaries. A non-empty list is a strict whitelist.
        current_protected_changes = []
        baseline_hashes = dict(self.git_baseline.get("path_hashes", {}) or {})
        for path in self.protected_paths:
            if path in after_hashes and after_hashes.get(path) != baseline_hashes.get(path):
                current_protected_changes.append(path)
        if current_protected_changes:
            checked = self.git_driver.assert_paths_owned(
                current_protected_changes, [], self.protected_paths
            )
        else:
            checked = self.git_driver.assert_paths_owned(attempt_changed, allowed, [])
        meta = {**audit, **checked.metadata}
        owned = list(dict.fromkeys(previously_owned + attempt_changed + declared_paths))
        if not checked.success:
            return owned, checked.error_message, checked.error_code, meta
        return owned, "", "", meta

    def _record_ownership(
        self,
        task: Any,
        claim: Any,
        iteration: int,
        status: str,
        error: str,
        paths: List[str],
        metadata: Mapping[str, Any],
    ) -> str:
        record = self.store.append_agent_result(
            AgentCallResult(
                success=status == "passed",
                output=json.dumps(metadata, ensure_ascii=False, default=str),
                error=error,
                status="completed" if status == "passed" else "needs_info",
            ),
            stage="development",
            kind="path-ownership",
            task_id=task.task_id,
            attempt_id=claim.attempt_id,
            iter_index=iteration,
            summary="path ownership %s: %s" % (status, ", ".join(paths)),
            status="passed" if status == "passed" else "needs_info",
            metadata={"ownership_status": status, **dict(metadata)},
        )
        return record.evidence_id

    def _ensure_task_requirement_ids(self) -> List[Dict[str, Any]]:
        """Block tasks lacking real requirement IDs before claim.

        AC text remains available for verification but is not promoted to a
        PRD requirement identifier.
        """
        current = self.task_manager.load_tasklist(self.tasklist_id)
        if current is None:
            return []
        blocks: List[Dict[str, Any]] = []
        for task in current.tasks:
            if task.requirement_ids or task.status.value != "pending":
                continue
            questions = [{
                "question_id": "requirements-%s" % task.task_id,
                "question": "请提供真实 PRD requirement_ids；AC 不能自动冒充需求 ID",
                "context": "acceptance_criteria=%s" % json.dumps(task.acceptance_criteria, ensure_ascii=False),
                "blocking": True,
            }]
            self.task_manager.transition_task(
                self.tasklist_id,
                task.task_id,
                "needs_info",
                question="任务缺少真实 requirement_ids，需要产品/用户确认需求映射",
                needs_info=questions,
            )
            blocks.append({"task_id": task.task_id, "questions": questions})
        return blocks

    def _reopen_review_failed_tasks(self, iteration: int) -> List[str]:
        """Reopen only tasks implicated by the previous review rollback.

        COMPLETED -> PENDING is not in the strict state machine. The compatible
        ``update_task_status`` legacy API is therefore used only for this
        controlled review-reopen transition, then normal claim/lease/fencing
        applies again. Unrelated completed tickets stay completed.
        """
        stage7_failure = self._reopen_all_for_stage7_failure
        if not stage7_failure and (
            self._reopen_requested_iteration < 1 or iteration > self.max_review_rounds
        ):
            return []
        if stage7_failure:
            self._reopen_all_for_stage7_failure = False
        current = self.task_manager.load_tasklist(self.tasklist_id)
        if current is None:
            return []
        task_ids = {
            str(item.get("task_id") or "")
            for item in self._last_review_gaps
            if item.get("task_id")
        }
        # ReviewVerdict.gaps for agent findings uses "gap" rather than the
        # original title and may omit task_id; findings retain the full ticket
        # association, so use the last verdict findings as authoritative input.
        for finding in getattr(self, "_last_review_findings", []):
            if isinstance(finding, Mapping) and finding.get("task_id"):
                task_ids.add(str(finding["task_id"]))
        if stage7_failure:
            # Run-level verification cannot reliably localize the broken
            # ticket. Reopen all completed tasks so each is reverified before
            # downstream completion; this is conservative, not selective.
            task_ids = {task.task_id for task in current.tasks}
        if not task_ids:
            # Deterministic D1-D6 gaps may not carry ticket IDs. Reopen tasks
            # owning the files named by blocking findings; if no location can
            # be mapped, reopen the run's tasks as the conservative minimal
            # rollback scope rather than skipping the repair call.
            files = {
                str(item.get("file") or "")
                for item in self._last_review_gaps
                if item.get("file")
            }
            for finding in getattr(self, "_last_review_findings", []):
                if isinstance(finding, Mapping) and finding.get("file"):
                    files.add(str(finding["file"]))
            for task in current.tasks:
                if files and not (files & set(task.changed_paths or [])):
                    continue
                task_ids.add(task.task_id)
        reopened: List[str] = []
        for task in current.tasks:
            if task.task_id not in task_ids or task.status.value != "completed":
                continue
            # COMPLETED 保留最后一次 claim_token 供幂等完成校验。这里显式
            # 提供该 token（不提供旧 attempt_id）通过 fencing；随后 claim
            # 会签发全新 attempt/token，旧凭据不能再次完成任务。
            if self.task_manager.update_task_status(
                self.tasklist_id,
                task.task_id,
                "pending",
                lease_token=task.claim_token or None,
            ):
                reopened.append(task.task_id)
        self._reopen_requested_iteration = 0
        return reopened

    def _normalize_changed_paths(self, raw: Any) -> List[str]:
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            return []
        paths: List[str] = []
        for item in raw:
            if isinstance(item, Mapping):
                item = item.get("path")
            try:
                paths.append(normalize_repository_path(str(item)))
            except ValueError:
                continue
        return list(dict.fromkeys(paths))

    def _all_tasks_completed(self) -> bool:
        current = self.task_manager.load_tasklist(self.tasklist_id)
        return bool(current and current.tasks) and all(
            task.status.value == "completed" for task in current.tasks
        )

    def _safe_transition(self, task_id: str, status: str, claim: Any, **updates: Any) -> None:
        from task_list_manager import TaskStatus

        try:
            self.task_manager.transition_task(
                self.tasklist_id,
                task_id,
                TaskStatus(status),
                lease_token=claim.lease_token,
                attempt_id=claim.attempt_id,
                **updates,
            )
        except Exception as exc:
            self.log("WARN", "任务 %s 状态迁移失败：%s" % (task_id, exc))

    def _transition_waiting(self, task: Any, claim: Any, questions: List[Any]) -> None:
        normalized = []
        for question in questions:
            if isinstance(question, Mapping):
                normalized.append(dict(question))
            else:
                normalized.append({"question": str(question), "blocking": True})
        self._safe_transition(
            task.task_id,
            "needs_info",
            claim,
            needs_info=normalized,
            waiting_reason="agent_needs_info",
        )

    def _ownership_waiting_result(
        self,
        task: Any,
        claim: Any,
        iteration: int,
        evidence_ids: List[str],
        ownership: Mapping[str, Any],
    ) -> StageExecutionResult:
        error = str(ownership.get("error") or "FIX 修改路径未通过归属检查")
        owned = list(ownership.get("owned_paths") or [])
        questions = [{
            "question_id": "path-ownership-%s" % task.task_id,
            "question": error,
            "context": "FIX 后归属检查失败；现场保留，未 rollback/commit",
            "blocking": True,
        }]
        self._safe_transition(
            task.task_id,
            "waiting_for_user",
            claim,
            needs_info=questions,
            waiting_reason=error,
            changed_paths=owned,
            last_failure_kind=str(ownership.get("kind") or "paths_outside_allowed"),
            last_error=error[:1000],
        )
        return self._result(
            WorkflowStage.DEVELOPMENT,
            success=False,
            summary=error,
            error=error,
            status="needs_info",
            needs_info=questions,
            evidence_ids=evidence_ids,
            artifacts={
                "task_id": task.task_id,
                "attempt_id": claim.attempt_id,
                "changed_paths": owned,
                "ownership": dict(ownership),
                "preserved_worktree": True,
                "rollback_performed": False,
                "commit_performed": False,
            },
        )

    def _development_waiting_from_verify(
        self,
        task: Any,
        claim: Any,
        verify_result: StageExecutionResult,
        evidence_ids: List[str],
    ) -> StageExecutionResult:
        if verify_result.needs_info:
            questions = verify_result.needs_info
        else:
            questions = [verify_result.summary or "测试命令等待用户批准"]
        return self._result(
            WorkflowStage.DEVELOPMENT,
            success=False,
            summary=verify_result.summary,
            error=verify_result.error,
            status="needs_info",
            needs_info=questions,
            evidence_ids=evidence_ids,
            artifacts={"task_id": task.task_id, "attempt_id": claim.attempt_id},
        )

    def _development_failure(
        self,
        task_id: str,
        claim: Any,
        error: str,
        evidence_ids: List[str],
        iteration: int,
    ) -> StageExecutionResult:
        return self._failed(
            WorkflowStage.DEVELOPMENT,
            "任务 %s 开发失败：%s" % (task_id, error),
            iteration=iteration,
            evidence_ids=evidence_ids,
            artifacts={"task_id": task_id, "attempt_id": claim.attempt_id},
        )

    # ------------------------------------------------------------------ #
    # Stage 7: real authorized test process
    # ------------------------------------------------------------------ #
    def _execute_tests(
        self,
        iteration: int,
        context: Mapping[str, Any],
        *,
        claim: Any = None,
        purpose: str = "lifecycle-final-test",
    ) -> StageExecutionResult:
        task_id = claim.task_id if claim is not None else ""
        attempt_id = claim.attempt_id if claim is not None else ""
        lease_token = claim.lease_token if claim is not None else ""
        command = self.test_command
        if not command:
            return self._no_tests_result(
                iteration, "", {"reason": "test_command_empty", "total": 0}, claim=claim
            )
        authorizer = self.command_authorizer
        confirmation = None
        if authorizer is not None:
            try:
                confirmation = authorizer.authorize_execution(
                    command,
                    purpose=purpose,
                    noninteractive=True,
                    run_id=self.run_id,
                    task_id=task_id,
                    cwd=str(self.project_root),
                )
            except Exception as exc:
                return self._test_error(iteration, command, "命令授权异常：%s" % exc)
            decision = getattr(confirmation.decision, "value", str(confirmation.decision))
            audit = confirmation.to_audit_dict() if hasattr(confirmation, "to_audit_dict") else {}
            if decision == "deny":
                self.store.record_test(
                    "error",
                    task_id=task_id,
                    attempt_id=attempt_id,
                    lease_token=lease_token,
                    command=command,
                    iter_index=iteration,
                    summary="测试命令被拒绝：%s" % confirmation.reason,
                    error_type="command_denied",
                    metadata={"authorization": audit, "total": 0},
                )
                return self._failed(
                    WorkflowStage.TEST_VERIFICATION,
                    "测试命令被安全策略拒绝：%s" % confirmation.reason,
                    iteration=iteration,
                    artifacts={"test_command": command, "authorization": audit},
                )
            selected_approval = None
            if self.approval_records:
                from autonomous.smart_confirmation import validate_approval

                for candidate in self.approval_records:
                    valid, _ = validate_approval(
                        candidate,
                        command,
                        run_id=self.run_id,
                        task_id=task_id,
                        cwd=str(self.project_root),
                        purpose=purpose,
                    )
                    if valid:
                        selected_approval = candidate
                        break
            has_approval = selected_approval is not None or (
                not self.approval_records
                and self.approval_file
                and self.approval_file.is_file()
            )
            if decision == "ask" and not has_approval:
                record = self.store.record_test(
                    "needs_info",
                    task_id=task_id,
                    attempt_id=attempt_id,
                    lease_token=lease_token,
                    command=command,
                    iter_index=iteration,
                    summary="测试命令等待显式批准：%s" % confirmation.reason,
                    metadata={
                        "authorization": audit,
                        "command_sha256": confirmation.command_sha256,
                        "total": 0,
                    },
                )
                return self._result(
                    WorkflowStage.TEST_VERIFICATION,
                    success=False,
                    summary="测试命令需要用户批准",
                    status="needs_info",
                    needs_info=[
                        "请批准命令 %s（sha256=%s）：%s"
                        % (command, confirmation.command_sha256, confirmation.reason)
                    ],
                    evidence_ids=[record.evidence_id],
                    artifacts={
                        "waiting_reason": "command_approval_required",
                        "command_sha256": confirmation.command_sha256,
                        "test_command": command,
                    },
                )
        if authorizer is None or not hasattr(authorizer, "run_authorized"):
            return self._test_error(iteration, command, "没有命令执行授权器，fail closed")
        started = utc_now()
        if self.approval_records and selected_approval is None:
                return self._test_error(
                    iteration,
                    command,
                    "approvals.json 中没有匹配当前命令/run/cwd 的有效审批",
                    authorization=audit,
                )
        try:
            executed = authorizer.run_authorized(
                command,
                cwd=str(self.project_root),
                purpose=purpose,
                noninteractive=True,
                run_id=self.run_id,
                task_id=task_id,
                approval=(
                    selected_approval
                    if selected_approval is not None
                    else str(self.approval_file)
                    if self.approval_file and self.approval_file.is_file()
                    else None
                ),
                timeout=600,
            )
        except Exception as exc:
            return self._test_error(iteration, command, "测试执行异常：%s" % exc)
        output = "%s\n%s" % (executed.stdout or "", executed.stderr or "")
        audit = {}
        if executed.confirmation is not None and hasattr(executed.confirmation, "to_audit_dict"):
            audit = executed.confirmation.to_audit_dict()
        if not executed.started:
            if executed.waiting_for_user:
                record = self.store.record_test(
                    "needs_info",
                    command=command,
                    iter_index=iteration,
                    summary=executed.error_message or "测试命令等待批准",
                    metadata={"authorization": audit, "total": 0},
                )
                return self._result(
                    WorkflowStage.TEST_VERIFICATION,
                    success=False,
                    summary="测试命令等待用户批准",
                    status="needs_info",
                    needs_info=[executed.error_message or "需要显式命令批准"],
                    evidence_ids=[record.evidence_id],
                )
            return self._test_error(
                iteration,
                command,
                executed.error_message or "测试进程未启动",
                output=output,
                authorization=audit,
            )

        returncode = executed.returncode
        passed, failed, skipped, total = parse_test_output(output)
        stats = {
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "total": total,
            "returncode": returncode,
            "cwd": str(self.project_root),
        }
        inconsistent = returncode == 0 and failed > 0
        pytest_empty_collection = (
            returncode == 5
            and failed == 0
            and total == 0
            and bool(re.search(r"no tests (?:ran|collected)", output, re.IGNORECASE))
        )
        if total == 0 and failed == 0 and (returncode == 0 or pytest_empty_collection):
            return self._no_tests_result(
                iteration,
                command,
                stats,
                output=output,
                returncode=returncode,
                authorization=audit,
                claim=claim,
            )
        if returncode != 0:
            status = "failed"
            error = "测试进程返回 rc=%s" % returncode
        elif inconsistent:
            status = "failed"
            error = "returncode=0 但输出包含 failed=%d，按保守失败处理" % failed
        elif (
            failed == 0
            and passed > 0
            and total > 0
            and total == passed + failed + skipped
        ):
            status = "passed"
            error = ""
        else:
            status = "unverifiable"
            error = "测试结果不可验证（0 passed、全 skip 或统计不平）：%s" % json.dumps(stats, ensure_ascii=False)
        record_status = "failed" if status == "failed" else (
            "error" if status == "unverifiable" else status
        )
        record = self.store.record_test(
            record_status,
            task_id=task_id,
            attempt_id=attempt_id,
            lease_token=lease_token,
            command=command,
            returncode=returncode,
            stdout=executed.stdout or "",
            stderr=executed.stderr or "",
            iter_index=iteration,
            summary=error or "真实测试通过：%s" % json.dumps(stats, ensure_ascii=False),
            error_type=(
                "test_failed" if status == "failed"
                else "test_result_unverifiable" if status == "unverifiable"
                else ""
            ),
            metadata={**stats, "authorization": audit, "started_at": started},
        )
        self._last_test = {
            **stats,
            "status": status,
            "evidence_ids": [record.evidence_id],
            "output_tail": output[-8000:],
        }
        artifacts = {
            **stats,
            "test_status": status,
            "test_evidence_ids": [record.evidence_id],
            "test_output_tail": output[-4000:],
            "cwd": str(self.project_root),
            "gap_list": [
                {
                    "dimension": "D3 测试正确性",
                    "description": error or "测试失败",
                    "priority": "P0",
                    "suggestion": "修复失败测试或实现后重新执行阶段 7",
                }
            ]
            if status == "failed"
            else [],
        }
        if status in ("failed", "unverifiable"):
            if claim is None:
                self._reopen_all_for_stage7_failure = True
                self._stage7_failure_evidence.append(record.evidence_id)
            result_factory = self._failed
            return result_factory(
                WorkflowStage.TEST_VERIFICATION,
                error,
                iteration=iteration,
                evidence_ids=[record.evidence_id],
                artifacts=artifacts,
                status="failed" if status == "failed" else "unverifiable",
            )
        return self._result(
            WorkflowStage.TEST_VERIFICATION,
            success=True,
            summary="测试通过：%s" % json.dumps(stats, ensure_ascii=False),
            status="passed",
            evidence_ids=[record.evidence_id],
            artifacts=artifacts,
        )

    def _task_verify(self, iteration: int, claim: Any) -> StageExecutionResult:
        result = self._execute_tests(
            iteration,
            {},
            claim=claim,
            purpose="lifecycle-task-verify",
        )
        # v2.15：任务级验证结果落盘外部记忆，方便后续 fix/续跑按需检索。
        self._record_verification_memory(
            claim.task_id,
            self.test_command,
            result,
            purpose="lifecycle-task-verify",
        )
        return result

    def _run_fix_gateway(
        self,
        iteration: int,
        claim: Any,
        failed: StageExecutionResult,
        attempt_no: int,
    ) -> Tuple[bool, List[str], Dict[str, Any]]:
        """One bounded fix call; returns (call_ok, evidence_ids, ownership)."""
        task = claim.task
        failure_text = (
            failed.artifacts.get("test_output_tail")
            or failed.error
            or failed.summary
        )
        prompt = (
            "修复任务 %s 的真实测试失败（fix attempt %d）。保留 allowed_paths 边界，"
            "不得 commit/staging；不得修改测试来掩盖失败，除非失败测试本身确有错误"
            "并说明理由。失败证据：%s"
            % (task.task_id, attempt_no, str(failure_text)[-6000:])
        )
        before_ownership, ownership_error = self._ownership_snapshot()
        if ownership_error:
            return False, [evidence_id] if evidence_id else [], {
                "error": ownership_error, "kind": "ownership_check_failed"
            }
        result, evidence_id, payload = self._invoke_agent(
            WorkflowStage.DEVELOPMENT,
            "solo-coder",
            prompt,
            {
                "task_id": task.task_id,
                "attempt_id": claim.attempt_id,
                "lease_token": claim.lease_token,
                "fix_attempt": attempt_no,
                "failure_evidence_ids": failed.evidence_ids,
                "test_output_tail": str(failure_text)[-6000:],
                "allowed_paths": list(task.allowed_paths),
                **self._agent_reference_context(task),
                "no_commit": True,
            },
            iteration=iteration,
            kind="agent-fix",
            task_id=task.task_id,
            attempt_id=claim.attempt_id,
        )
        evidence = [evidence_id] if evidence_id else []
        if result is None or not result.success or result.timed_out:
            return False, evidence, {"error": "fix gateway failed", "kind": "fix_gateway_failed"}
        questions = self._blocking_questions(result, payload)
        if questions:
            self._transition_waiting(task, claim, questions)
            return False, evidence, {"error": "fix needs_info", "kind": "needs_info", "questions": questions}
        declared = self._normalize_changed_paths(
            payload.get("changed_paths") or payload.get("artifacts") or task.outputs
        )
        owned, error, kind, metadata = self._check_task_ownership(task, before_ownership, declared)
        metadata = dict(metadata)
        metadata.update({"owned_paths": owned, "declared_paths": declared})
        ownership_evidence = self._record_ownership(
            task, claim, 1, kind or "passed", error, owned, metadata
        )
        if ownership_evidence:
            evidence.append(ownership_evidence)
        if error:
            return False, evidence, {"error": error, "kind": kind, **metadata}
        return True, evidence, {"error": "", "kind": "", **metadata}

    def _test_error(
        self,
        iteration: int,
        command: str,
        error: str,
        *,
        output: str = "",
        authorization: Optional[Dict[str, Any]] = None,
        claim: Any = None,
    ) -> StageExecutionResult:
        record = self.store.record_test(
            "error",
            task_id=claim.task_id if claim is not None else "",
            attempt_id=claim.attempt_id if claim is not None else "",
            lease_token=claim.lease_token if claim is not None else "",
            command=command,
            iter_index=iteration,
            stdout=output,
            summary=error,
            error_type="test_process_error",
            metadata={"authorization": authorization or {}, "total": 0},
        )
        return self._failed(
            WorkflowStage.TEST_VERIFICATION,
            error,
            iteration=iteration,
            evidence_ids=[record.evidence_id],
            artifacts={"test_command": command, "test_status": "error"},
        )

    def _no_tests_result(
        self,
        iteration: int,
        command: str,
        stats: Dict[str, Any],
        *,
        output: str = "",
        returncode: Optional[int] = None,
        authorization: Optional[Dict[str, Any]] = None,
        claim: Any = None,
    ) -> StageExecutionResult:
        reason = str(stats.get("reason") or "真实执行后未发现任何测试")
        if claim is not None:
            # Task completion cannot use a run-level no-tests N/A: every
            # ticket needs real passing task-scoped evidence.
            record = self.store.record_test(
                "error",
                task_id=claim.task_id,
                attempt_id=claim.attempt_id,
                lease_token=claim.lease_token,
                command=command,
                returncode=returncode,
                stdout=output,
                iter_index=iteration,
                summary="任务级验证没有执行到测试，不能完成票据",
                error_type="task_no_tests",
                metadata={**stats, "authorization": authorization or {}},
            )
            return self._result(
                WorkflowStage.TEST_VERIFICATION,
                success=False,
                summary="任务级未执行到测试；请提供能覆盖本任务的测试命令",
                error="task_no_tests",
                status="needs_info",
                needs_info=["请提供可真实运行且包含本任务测试的命令；不能用无测试 N/A 完成票据"],
                evidence_ids=[record.evidence_id],
                artifacts={"test_status": "needs_info", **stats},
            )
        if self.approve_no_tests.strip():
            record = self.store.record_test(
                "skipped",
                command=command,
                returncode=returncode,
                stdout=output,
                iter_index=iteration,
                summary="用户显式批准无测试 N/A：%s" % self.approve_no_tests,
                skip_reason=self.approve_no_tests,
                metadata={**stats, "authorization": authorization or {}},
            )
            self._last_test = {
                **stats,
                "status": "skipped",
                "evidence_ids": [record.evidence_id],
            }
            return self._result(
                WorkflowStage.TEST_VERIFICATION,
                success=True,
                summary="无测试，已按用户显式理由批准 N/A：%s" % self.approve_no_tests,
                status="skipped",
                evidence_ids=[record.evidence_id],
                artifacts={
                    **stats,
                    "test_status": "skipped",
                    "test_evidence_ids": [record.evidence_id],
                    "test_na_reason": self.approve_no_tests,
                },
            )
        record = self.store.record_test(
            "needs_info",
            command=command,
            returncode=returncode,
            stdout=output,
            iter_index=iteration,
            summary="0 测试/空命令，默认等待用户批准：%s" % reason,
            metadata={**stats, "authorization": authorization or {}},
        )
        return self._result(
            WorkflowStage.TEST_VERIFICATION,
            success=False,
            summary="未执行到任何测试，不能视为通过",
            status="needs_info",
            needs_info=[
                "请提供可执行测试命令，或用 --approve-no-tests <理由> 显式批准无测试 N/A"
            ],
            evidence_ids=[record.evidence_id],
            artifacts={
                **stats,
                "test_status": "needs_info",
                "test_evidence_ids": [record.evidence_id],
                "waiting_reason": "no_tests",
            },
        )

    # ------------------------------------------------------------------ #
    # Stage 8: real bundle + deterministic D1-D6 + two independent axes
    # ------------------------------------------------------------------ #
    def _committed_paths_since(self, base: str) -> List[str]:
        """Read base..HEAD committed file paths without shell or writes."""
        import subprocess

        try:
            result = subprocess.run(
                ["git", "--no-pager", "diff", "--name-only", "-z", base, "HEAD", "--"],
                cwd=str(self.project_root),
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if result.returncode != 0:
            return []
        paths = []
        for raw in result.stdout.split(b"\0"):
            if not raw:
                continue
            try:
                paths.append(normalize_repository_path(raw.decode("utf-8")))
            except (UnicodeDecodeError, ValueError):
                continue
        return paths

    def _execute_review(self, iteration: int, context: Mapping[str, Any]) -> StageExecutionResult:
        task_ids: List[str] = []
        if self.tasklist_id:
            current = self.task_manager.load_tasklist(self.tasklist_id)
            if current:
                task_ids = [task.task_id for task in current.tasks]
        try:
            changed_paths: List[str] = []
            current = self.task_manager.load_tasklist(self.tasklist_id)
            if current:
                for task in current.tasks:
                    changed_paths.extend(task.changed_paths)
            review_base = self.review_base or self.base_sha
            # ReviewBundleBuilder now merges base→HEAD committed paths by
            # default (include_committed_paths=True); only task-owned worktree
            # paths need to be supplied here.
            builder = ReviewBundleBuilder(
                self.project_root,
                self.run_dir,
                base_sha=review_base,
                task_ids=task_ids,
                changed_paths=list(dict.fromkeys(changed_paths)) or None,
                round_no=iteration,
                run_id=self.run_id,
                allow_non_git=self.allow_non_git,
            )
            bundle = builder.build()
        except Exception as exc:
            return self._failed(
                WorkflowStage.DOC_CODE_REVIEW,
                "review bundle 构建失败：%s: %s" % (type(exc).__name__, exc),
                iteration=iteration,
                artifacts={"error_code": "review_bundle_error"},
            )

        dimensions, dimension_evidence = self._deterministic_dimensions(bundle, iteration)
        test_artifacts = context.get("accumulated_artifacts", {})
        # accumulated_artifacts is keyed by arbitrary artifact names; the
        # latest test values are also retained directly on this executor.
        test_status = self._last_test.get("status") or test_artifacts.get("test_status")
        test_ids = self._last_test.get("evidence_ids") or test_artifacts.get("test_evidence_ids") or []
        spec_path = self.spec_doc or self.doc_paths.get("spec")
        standards_path = self.standards_doc
        if standards_path is None:
            conventional = self.project_root / "docs" / "spec" / "CONSTITUTION.md"
            standards_path = conventional if conventional.is_file() else None
        service = ReviewService(self.gateway, self.store)
        try:
            verdict = service.review(
                bundle,
                spec_doc=spec_path,
                standards_doc=standards_path,
                objective=self.objective,
                acceptance_criteria=self._acceptance_criteria(),
                project_constraints=[
                    "no commit/push",
                    "only task allowed_paths",
                    "same run_id across stages",
                ],
                document_paths=[
                    str(path)
                    for path in self.doc_paths.values()
                    if path and Path(path).exists()
                ],
                dimension_results=dimensions,
                test_status=test_status,
                test_evidence_ids=test_ids,
                test_na_reason=self.approve_no_tests,
                spec_na_reason=self.spec_na_reason,
                standards_na_reason=self.standards_na_reason,
                task_ids=task_ids,
                iter_index=iteration,
                reuse=True,
            )
        except Exception as exc:
            return self._failed(
                WorkflowStage.DOC_CODE_REVIEW,
                "ReviewService 执行失败：%s: %s" % (type(exc).__name__, exc),
                iteration=iteration,
                evidence_ids=dimension_evidence,
                artifacts={"bundle_id": bundle.bundle_id},
            )
        verdict_data = verdict.to_dict()
        self._last_review_gaps = [dict(item) for item in verdict.gaps]
        self._last_review_findings = [dict(item) for item in verdict.findings]
        if verdict.gaps and not verdict.overall_passed:
            if iteration >= self.max_review_rounds:
                # 达到审查轮次上限后不再制造一轮无界修复；控制器仍按既有
                # max_iterations 决定最终退出码，本轮保留真实 gaps/verdict。
                self.log(
                    "WARN",
                    "达到 max_review_rounds=%d，停止安排新的修复轮次"
                    % self.max_review_rounds,
                )
            else:
                self._reopen_requested_iteration = iteration
        gaps = [self._verdict_gap(item) for item in verdict.gaps]
        evidence_ids = list(dict.fromkeys(dimension_evidence + verdict.evidence_ids))
        artifacts = {
            **verdict_data,
            "overall_passed": verdict.overall_passed,
            "gap_list": gaps,
            "gaps": gaps,
            "review_status": verdict.status,
            "status": verdict.status,
            "bundle_id": bundle.bundle_id,
            "evidence_ids": evidence_ids,
            "review_report_path": str(
                self.run_dir / "evidence" / "review" / bundle.bundle_id / "verdict.json"
            ),
            "stop_after_failed_review": bool(
                not verdict.overall_passed and iteration >= self.max_review_rounds
            ),
        }
        if verdict.status == "waiting_for_user":
            questions = self._waiting_questions(verdict)
            return self._result(
                WorkflowStage.DOC_CODE_REVIEW,
                success=False,
                summary=verdict.summary,
                error="review inputs waiting for user",
                status="needs_info",
                review_status=verdict.status,
                needs_info=questions,
                evidence_ids=evidence_ids,
                artifacts=artifacts,
            )
        if verdict.status in ("unverifiable", "failed") and verdict.error_code in (
            "review_unverifiable",
            "review_schema_or_gateway_error",
        ):
            return self._result(
                WorkflowStage.DOC_CODE_REVIEW,
                success=False,
                summary=verdict.summary,
                error=verdict.error_code or verdict.status,
                status="failed",
                review_status=verdict.status,
                evidence_ids=evidence_ids,
                artifacts=artifacts,
            )
        # A failed verdict is a valid review outcome: success=True lets the
        # outer controller apply D1-D6 rollback rather than abort immediately.
        return self._result(
            WorkflowStage.DOC_CODE_REVIEW,
            success=True,
            summary=verdict.summary,
            status=verdict.status,
            review_status=verdict.status,
            evidence_ids=evidence_ids,
            artifacts=artifacts,
            error="" if verdict.overall_passed else verdict.summary,
        )

    def _waiting_questions(self, verdict: Any) -> List[str]:
        questions: List[str] = []
        for axis in ("spec", "standards"):
            data = verdict.axes.get(axis) or {}
            if data.get("status") == "na_pending":
                questions.append(
                    "请提供 %s 文档，或显式给出 --%s-na-reason 与用户批准"
                    % (axis, axis)
                )
        if verdict.test.get("status") in ("missing", "skipped", "needs_info"):
            questions.append("请提供真实测试命令，或显式批准 --approve-no-tests")
        return questions or ["审查等待用户补充必要输入或批准"]

    def _verdict_gap(self, item: Mapping[str, Any]) -> Dict[str, Any]:
        dimension = str(item.get("dimension") or "")
        if dimension in _DIMENSION_PREFIX:
            dimension_name = _DIMENSION_PREFIX[dimension]
        elif dimension == "tests":
            dimension_name = "D3 测试正确性"
        else:
            dimension_name = dimension or "D6 文档意图"
        return {
            "dimension": dimension_name,
            "description": item.get("description") or item.get("gap") or dimension_name,
            "feature_id": "",
            "requirement_ids": item.get("requirement_ids", []),
            "acceptance_criterion": item.get("acceptance_criterion", ""),
            "priority": item.get("severity") or "P1",
            "suggestion": item.get("suggested_fix") or item.get("gap") or "修复后重审",
            "rollback_target": item.get("rollback_target", ""),
            "evidence_refs": item.get("evidence_refs", []),
        }

    def _deterministic_dimensions(
        self, bundle: Any, iteration: int
    ) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Run D1-D6 checks without allowing the legacy checker to execute tests.

        Missing parseable evidence becomes unverifiable. In particular, zero
        parsed features/AC/integration relations is not reported as a pass.
        """
        docs: Dict[str, Path] = {}
        for key, raw in self.doc_paths.items():
            if not raw:
                continue
            path = Path(raw)
            if not path.is_absolute():
                path = self.project_root / path
            if path.is_file():
                docs[key] = path
        for key, path in (("spec", self.spec_doc), ("standards", self.standards_doc)):
            if path:
                resolved = Path(path)
                if not resolved.is_absolute():
                    resolved = self.project_root / resolved
                if resolved.is_file():
                    docs[key] = resolved
        dimensions: List[Dict[str, Any]] = []
        evidence_ids: List[str] = []
        report = None
        checker_error = ""
        if docs:
            try:
                from doc_code_consistency_checker import DocCodeConsistencyChecker

                checker = DocCodeConsistencyChecker(
                    project_root=self.project_root,
                    doc_paths=docs,
                    test_command="",  # stage 7 is the sole real test executor
                    test_timeout_sec=600,
                )
                report = checker.check_all()
            except Exception as exc:
                checker_error = "%s: %s" % (type(exc).__name__, exc)

        changed = set(bundle.changed_paths or [])

        def add(
            dim: str,
            status: str,
            gap: str,
            *,
            critical: bool = True,
            requirement_ids: Optional[List[str]] = None,
        ) -> None:
            payload = {
                "id": dim,
                "status": status,
                "critical": critical,
                "gap": gap,
                "requirement_ids": requirement_ids or [],
                "evidence_refs": [],
                "rollback_target": "TEST_VERIFICATION" if dim == "D3" else "DEVELOPMENT",
            }
            evidence_status = {
                "pass": "passed",
                "fail": "failed",
                "unverifiable": "skipped",
            }[status]
            result = AgentCallResult(
                success=status == "pass",
                output=json.dumps(payload, ensure_ascii=False),
                status="completed" if status == "pass" else status,
                error="" if status != "fail" else gap,
            )
            record = self.store.append_agent_result(
                result,
                stage="review",
                kind="deterministic-%s" % dim.lower(),
                iter_index=iteration,
                summary="%s=%s %s" % (dim, status, gap),
                status=evidence_status,
                skip_reason=gap if status == "unverifiable" else "",
                error_type="deterministic_check_failed" if status == "fail" else "",
                metadata={"dimension": dim, "checker": "DocCodeConsistencyChecker"},
            )
            payload["evidence_refs"] = [record.evidence_id]
            dimensions.append(payload)
            evidence_ids.append(record.evidence_id)

        if checker_error:
            for dim in _DIMENSION_PREFIX:
                add(dim, "unverifiable", checker_error, critical=True)
            return dimensions, evidence_ids

        assert report is not None
        missing_features = [x for x in report.feature_checks if x.status != "implemented"]
        if not report.feature_checks:
            add("D1", "unverifiable", "未从文档解析到功能点，无法证明功能完整")
        elif missing_features:
            add("D1", "fail", "；".join(x.feature_id for x in missing_features[:10]) + " 未实现")
        else:
            add("D1", "pass", "已解析功能点均找到代码证据")

        missing_integrations = [x for x in report.integration_checks if x.status != "connected"]
        if not report.integration_checks:
            add("D2", "unverifiable", "未解析到模块/集成关系；不伪造集成通过", critical=False)
        elif missing_integrations:
            add("D2", "fail", "；".join(x.integration_desc for x in missing_integrations[:10]) + " 未连通")
        else:
            add("D2", "pass", "已解析集成关系均找到代码证据", critical=False)

        test_status = self._last_test.get("status")
        if test_status == "passed":
            uncovered = getattr(report.test_result, "uncovered_features", []) if report.test_result else []
            if uncovered:
                add("D3", "fail", "功能缺少测试覆盖：%s" % ", ".join(uncovered[:10]))
            elif report.feature_checks:
                add("D3", "pass", "阶段 7 真实测试通过，且功能/需求映射均有测试证据")
            else:
                add(
                    "D3",
                    "unverifiable",
                    "测试进程通过，但没有可解析的功能/AC 映射，不能证明需求覆盖",
                )
        elif test_status == "skipped" and self.approve_no_tests:
            add("D3", "unverifiable", "测试经用户批准为 N/A，D3 不作已验证通过", critical=False)
        else:
            add("D3", "fail", "阶段 7 没有有效通过证据")

        unsatisfied_ac = [x for x in report.acceptance_checks if x.status != "satisfied"]
        if not report.acceptance_checks:
            add("D4", "unverifiable", "未解析到验收标准，无法证明 AC 满足")
        elif unsatisfied_ac:
            add("D4", "fail", "；".join(x.criteria_id for x in unsatisfied_ac[:10]) + " 未满足")
        else:
            add("D4", "pass", "已解析 AC 均找到代码或测试证据")

        owned_todos = [
            item for item in report.todo_items
            if not changed or item.file_path.replace("\\", "/") in changed
        ]
        unresolved_todos = [item for item in owned_todos if not item.has_implementation]
        if unresolved_todos:
            add(
                "D5",
                "fail",
                "本次变更仍有未实现 TODO/FIXME：%s"
                % ", ".join("%s:%s" % (x.file_path, x.line_number) for x in unresolved_todos[:10]),
            )
        else:
            add("D5", "pass", "本次 owned/changed 代码未发现未实现 TODO/FIXME")

        if not docs:
            add("D6", "unverifiable", "没有可用于意图对照的文档")
        elif report.deviation_items:
            add(
                "D6",
                "fail",
                "；".join(
                    "%s: %s" % (x.dimension, x.doc_intent)
                    for x in report.deviation_items[:10]
                ),
            )
        elif report.integration_checks or getattr(report, "feature_checks", []):
            add("D6", "pass", "确定性关键词检查未发现文档意图偏离")
        else:
            add(
                "D6",
                "unverifiable",
                "文档未提供检查器可判定的技术栈/模块/功能意图；未伪造 D6 pass",
            )
        return dimensions, evidence_ids


def resolve_input_path(project_root: Path, value: Any) -> Optional[Path]:
    """Resolve a user supplied document path relative to project_root."""
    if value is None or not str(value).strip():
        return None
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = Path(project_root) / path
    return path.resolve()


def discover_doc_paths(project_root: Path, args: Any) -> Dict[str, Path]:
    """Collect explicit and conventional *input* documents for agent review."""
    root = Path(project_root).resolve()
    docs: Dict[str, Path] = {}
    explicit = {
        "prd": getattr(args, "prd_path", None),
        "architecture": getattr(args, "architecture_path", None),
        "spec": getattr(args, "spec_path", None) or getattr(args, "spec_doc", None),
        "test_plan": getattr(args, "test_plan_path", None),
        "ui_design": getattr(args, "ui_design_path", None),
        "task_breakdown": getattr(args, "task_breakdown_path", None),
    }
    for key, value in explicit.items():
        path = resolve_input_path(root, value)
        if path is not None:
            docs[key] = path
    conventional = {
        "prd": ("docs/PRD.md", "docs/prd.md"),
        "architecture": ("docs/ARCHITECTURE.md", "docs/architecture.md"),
        "test_plan": ("docs/TEST_PLAN.md", "docs/test_plan.md"),
        "ui_design": ("docs/UI_DESIGN.md", "docs/ui_design.md"),
    }
    for key, candidates in conventional.items():
        if key in docs:
            continue
        for relative in candidates:
            candidate = root / relative
            if candidate.is_file():
                docs[key] = candidate.resolve()
                break
    return docs


def test_command_from_args(args: Any) -> str:
    """Prefer the lifecycle-specific value, then existing autonomous flag."""
    for name in ("lifecycle_test_command", "test_command", "auto_test_command"):
        value = str(getattr(args, name, "") or "").strip()
        if value:
            return value
    return ""


__all__ = [
    "LifecycleStageExecutor",
    "StrictCompletionEvidenceVerifier",
    "parse_test_output",
    "resolve_input_path",
    "discover_doc_paths",
    "test_command_from_args",
]
