"""``--project-full-lifecycle`` V3 plugin (priority 6)."""

from __future__ import annotations

import argparse
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Set

from dispatcher.plugin_context import PluginContext
from plugins.base import GoalCommandPlugin


class ProjectLifecyclePlugin(GoalCommandPlugin):
    """Eight-stage WorkflowLoopController entry with real engineering services."""

    @property
    def name(self) -> str:
        return "project-full-lifecycle"

    @property
    def priority(self) -> int:
        return 6

    @property
    def mutex_with(self) -> Set[str]:
        return {
            "goal-cancel",
            "goal-graph",
            "goal-resume",
            "multi-goal",
            "loop",
            "loop-engineering",
            "autonomous",
        }

    @property
    def requires_task(self) -> bool:
        return False

    def matches(self, args: argparse.Namespace) -> bool:
        return bool(getattr(args, "project_full_lifecycle", False))

    def execute(self, args: argparse.Namespace, ctx: PluginContext) -> bool:
        if getattr(ctx, "dry_run", False):
            ctx.extra["exit_code"] = 0
            ctx.extra["final_status"] = "dry_run"
            ctx.log(
                "project-full-lifecycle dry-run：未创建 run、未调用 agent、未执行测试",
                "WARNING",
            )
            return True
        try:
            exit_code = self.run(args, ctx)
        except Exception as exc:
            ctx.log(
                "[ProjectLifecycle] 未捕获异常 %s: %s" % (type(exc).__name__, exc),
                "ERROR",
            )
            exit_code = 1
        ctx.extra["exit_code"] = exit_code
        return exit_code == 0

    # ------------------------------------------------------------------ #
    def run(self, args: argparse.Namespace, ctx: PluginContext) -> int:
        from engineering.contracts import EXIT_FAILED, EXIT_OK, EXIT_USAGE, EXIT_WAITING
        from engineering.evidence import EvidenceStore
        from engineering.gateway import ClaudeCodeGateway
        from engineering.lifecycle import (
            LifecycleStageExecutor,
            discover_doc_paths,
            resolve_input_path,
            test_command_from_args,
        )
        from autonomous.run_state import RunState
        from autonomous.smart_confirmation import SmartConfirmation
        from engineering.contracts import AgentCallResult
        from task_list_manager import TaskListManager, TaskStatus
        from workflow_loop_controller import WorkflowLoopController

        root = Path(ctx.project_root).expanduser().resolve()
        requested_run_id = str(
            ctx.extra.get("resume_run_id")
            or getattr(args, "resume_run_id", "")
            or getattr(args, "auto_resume", "")
            or ""
        )
        if requested_run_id:
            # Validate before objective/state path access or run_dir creation.
            from engineering.contracts import safe_component

            try:
                safe_component(requested_run_id, "resume_run_id")
            except ValueError as exc:
                ctx.log(str(exc), "ERROR")
                ctx.extra["exit_code"] = EXIT_USAGE
                return EXIT_USAGE
        objective = self._resolve_objective(args, root)
        if not objective and requested_run_id:
            # 恢复时原始目标以持久化 RunState 为准；先定位 run_dir，避免
            # 要求用户再次粘贴可能很长的 PRD/任务描述。
            run_root_value = str(getattr(args, "lifecycle_run_dir", "") or ".gnhf/runs")
            run_root = resolve_input_path(root, run_root_value)
            candidate = Path(run_root) / requested_run_id
            state_path = candidate / "state.json"
            try:
                state_data = json.loads(state_path.read_text(encoding="utf-8"))
                objective = str((state_data.get("state") or {}).get("objective") or "")
            except (OSError, ValueError, TypeError):
                objective = ""
        if not objective:
            ctx.log(
                "新 lifecycle run 需要 --task、--task-file 或可用的既有 PRD",
                "ERROR",
            )
            ctx.extra["exit_code"] = EXIT_USAGE
            return EXIT_USAGE

        run_root_value = str(getattr(args, "lifecycle_run_dir", "") or ".gnhf/runs")
        run_root = resolve_input_path(root, run_root_value)
        assert run_root is not None
        existing_run_id = requested_run_id
        resume_run = bool(existing_run_id)
        if existing_run_id:
            run_id = existing_run_id
            run_dir = run_root / run_id
            if not run_dir.is_dir():
                ctx.log("resume run 不存在：%s" % run_dir, "ERROR")
                return EXIT_USAGE
        else:
            run_id = "r-%s" % uuid.uuid4().hex[:12]
            run_dir = run_root / run_id

        from autonomous.git_driver import GitDriver

        git_driver = GitDriver(
            root,
            run_id,
            run_dir=run_dir,
            author_name="Project Lifecycle",
            author_email="lifecycle@trae-multi-agent.local",
        )
        original_baseline: Dict[str, Any] = {}
        original_baseline_path = run_dir / "preflight_baseline.json"
        if resume_run and original_baseline_path.is_file():
            try:
                original_baseline = json.loads(
                    original_baseline_path.read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                original_baseline = {}
        allow_dirty = bool(getattr(args, "allow_dirty", False)) or resume_run
        allow_non_git = bool(getattr(args, "allow_non_git", False))
        preflight = git_driver.preflight(
            allow_dirty=allow_dirty, allow_non_git=allow_non_git
        )
        if not preflight.success:
            if not resume_run and run_dir.is_dir():
                # A rejected preflight must not leave a apparent run directory.
                # Remove only the empty directory this invocation may have
                # created; never recursively delete evidence or user files.
                try:
                    run_dir.rmdir()
                except OSError:
                    pass
            ctx.log("Git preflight 拒绝：%s" % preflight.error_message, "ERROR")
            ctx.extra["exit_code"] = EXIT_USAGE
            ctx.extra["error_code"] = preflight.error_code or "git_preflight_rejected"
            return EXIT_USAGE
        current_baseline = dict(preflight.metadata.get("baseline") or {})
        if resume_run and original_baseline:
            # git_driver.preflight has just written a fresh snapshot. Preserve
            # the original protected set for ownership decisions and retain
            # the resume snapshot separately for audit.
            self._write_baseline(
                run_dir / "preflight_resume_baseline.json", current_baseline
            )
            self._write_baseline(original_baseline_path, original_baseline)
            baseline = original_baseline
            protected = list(original_baseline.get("protected_paths", []) or [])
            base_sha = str(original_baseline.get("head", "") or "")
        else:
            baseline = current_baseline
            protected = list(preflight.protected_paths or baseline.get("protected_paths", []))
            base_sha = str(baseline.get("head", "") or "")

        store = EvidenceStore(run_dir=run_dir, run_id=run_id)
        if not store.verify_run_id(run_id):
            ctx.log("证据 run_id 完整性校验失败，拒绝继续", "ERROR")
            return EXIT_FAILED
        run_state = self._load_validated_run_state(
            run_dir=run_dir,
            run_id=run_id,
            objective=objective,
            resume=resume_run,
        )
        run_state.state.objective = objective
        if not run_state.state.tasklist_id:
            run_state.state.tasklist_id = str(getattr(args, "tasklist_id", "") or ("tl-" + run_id))
        run_state.state.base_sha = base_sha
        if hasattr(run_state.state, "metadata"):
            run_state.state.metadata["external_agent_shell_ungated"] = True
        else:
            # RunStateSchema currently has no metadata field; persist the
            # boundary through the state's extension-neutral history entry
            # and report/ctx below rather than silently dropping it.
            setattr(run_state.state, "external_agent_shell_ungated", True)
        run_state.mark_running()

        tasklist_store = resolve_input_path(
            root, getattr(args, "tasklist_store", ".gnhf/tasklists")
        )
        task_manager = TaskListManager(str(tasklist_store))
        tasklist_id = str(
            ctx.extra.get("tasklist_id")
            or getattr(args, "tasklist_id", "")
            or run_state.state.tasklist_id
            or ("tl-" + run_id)
        )
        run_state.state.tasklist_id = tasklist_id
        tasklist_file = resolve_input_path(root, getattr(args, "tasklist_file", None))
        if resume_run:
            self._prepare_tasklist_for_resume(task_manager, tasklist_id, tasklist_file)
            unknown_dirty = self._unknown_resume_paths(
                git_driver=git_driver,
                baseline=baseline,
                task_manager=task_manager,
                tasklist_id=tasklist_id,
                run_dir=run_dir,
                project_root=root,
                run_state=run_state,
            )
            if unknown_dirty:
                run_state.mark_waiting_for_user(
                    "resume 出现无法归因的新脏路径：%s" % ", ".join(unknown_dirty[:20]),
                    error_code="unknown_resume_dirty_paths",
                    needs_info=[{
                        "question_id": "resume-dirty-paths",
                        "question": "请确认/恢复这些路径后再续跑：%s" % ", ".join(unknown_dirty),
                        "blocking": True,
                    }],
                )
                ctx.extra["exit_code"] = EXIT_WAITING
                ctx.extra["final_status"] = "waiting_for_user"
                ctx.extra["needs_info"] = unknown_dirty
                return EXIT_WAITING
        approval_records = self._load_approval_records(run_dir) if resume_run else []
        answers_applied = 0
        if resume_run:
            answers_applied = self._apply_resume_answers(
                run_dir=run_dir,
                run_id=run_id,
                store=store,
                task_manager=task_manager,
                tasklist_id=tasklist_id,
                run_state=run_state,
                approval_records=approval_records,
            )
        doc_paths = self._discover_doc_paths(root, args)
        spec_doc = resolve_input_path(root, getattr(args, "spec_doc", None)) or doc_paths.get("spec")
        standards_doc = resolve_input_path(root, getattr(args, "standards_doc", None))
        approval_file = resolve_input_path(root, getattr(args, "approval_file", None))
        test_command = test_command_from_args(args)
        if resume_run and not test_command:
            # Resume must not lose the previous run's verification command
            # merely because the facade reconstructed a partial Namespace.
            previous_result = run_dir / "workflow-result.json"
            if previous_result.is_file():
                try:
                    previous = json.loads(previous_result.read_text(encoding="utf-8"))
                    for iteration in reversed(previous.get("iterations", [])):
                        for stage in reversed(iteration.get("stages", [])):
                            candidate = stage.get("artifacts", {}).get("test_command")
                            if candidate:
                                test_command = str(candidate)
                                break
                        if test_command:
                            break
                except (OSError, ValueError, TypeError):
                    pass

        gateway = ctx.extra.get("gateway") or ClaudeCodeGateway(root)
        executor = LifecycleStageExecutor(
            gateway=gateway,
            task_manager=task_manager,
            evidence_store=store,
            run_id=run_id,
            run_dir=run_dir,
            project_root=root,
            command_authorizer=ctx.extra.get("command_authorizer") or SmartConfirmation(),
            test_command=test_command,
            doc_paths=doc_paths,
            tasklist_id=tasklist_id,
            tasklist_file=tasklist_file,
            base_sha=base_sha,
            objective=objective,
            spec_doc=spec_doc,
            standards_doc=standards_doc,
            spec_na_reason=str(getattr(args, "spec_na_reason", "") or ""),
            standards_na_reason=str(getattr(args, "standards_na_reason", "") or ""),
            approve_no_tests=str(getattr(args, "approve_no_tests", "") or ""),
            approval_file=approval_file,
            allow_non_git=allow_non_git,
            lease_seconds=float(getattr(args, "claim_lease_seconds", 1800)),
            max_task_attempts=int(getattr(args, "task_max_attempts", 3)),
            max_review_rounds=int(getattr(args, "max_review_rounds", 2)),
            max_fix_attempts=int(getattr(args, "max_fix_attempts", 2)),
            review_base=str(getattr(args, "review_base", "") or ""),
            git_driver=git_driver,
            git_baseline=baseline,
            protected_paths=protected,
            resume_run=resume_run,
            approval_records=approval_records,
            log=lambda level, message: ctx.log(message, level),
        )
        executor.resume_answers_applied = bool(
            answers_applied or run_state.state.current_task_id
        )

        def exit_callback(code: int, result: Any) -> None:
            ctx.extra["run_id"] = run_id
            ctx.extra["exit_code"] = code
            ctx.extra["final_status"] = result.final_status
            ctx.extra["needs_info"] = result.needs_info
            self._persist_result(run_dir, run_id, result)
            if code == EXIT_OK:
                run_state.mark_complete()
                self._archive_resume_inputs(run_dir, "answers.json")
                # Keep approvals through the whole run: task verify and run
                # verify intentionally use different task/purpose bindings.
                self._archive_resume_inputs(run_dir, "approvals.json")
            elif code == EXIT_WAITING:
                run_state.mark_waiting_for_user(
                    "；".join(str(x) for x in result.needs_info)[:2000],
                    needs_info=[
                        item if isinstance(item, dict) else {"question": str(item)}
                        for item in result.needs_info
                    ],
                    exit_code=EXIT_WAITING,
                )
            else:
                run_state.mark_failed(result.error or "lifecycle failed")
                self._archive_resume_inputs(run_dir, "answers.json")
                self._archive_resume_inputs(run_dir, "approvals.json")

        controller = WorkflowLoopController(
            project_root=root,
            stage_executor=executor,
            max_iterations=int(getattr(args, "lifecycle_max_iterations", 3)),
            doc_paths=doc_paths,
            test_command=test_command,
            log=lambda level, message: ctx.log(message, level),
            run_id=run_id,
            run_state=run_state,
            tasklist_manager=task_manager,
            evidence_store=store,
            exit_callback=exit_callback,
            extra_context={"objective": objective},
        )
        ctx.extra["run_id"] = run_id
        ctx.extra["external_agent_shell_ungated"] = True
        ctx.log(
            "WARNING: external_agent_shell_ungated=true；外层测试命令门禁不等于"
            "对 agent 自身 shell/子进程的完整管控",
            "WARNING",
        )
        ctx.log("project-full-lifecycle run_id=%s base=%s" % (run_id, base_sha or "<non-git>"), "INFO")
        result = controller.run()
        self._write_report(root, run_dir, result)
        return int(result.exit_code)

    @staticmethod
    def _load_validated_run_state(
        *, run_dir: Path, run_id: str, objective: str, resume: bool = True
    ) -> Any:
        from autonomous.run_state import RunState

        state_path = run_dir / "state.json"
        if resume and state_path.exists():
            probe = RunState(run_dir=run_dir, run_id=run_id, objective=objective)
            if not probe.verify_integrity() or probe.state.run_id != run_id:
                raise ValueError(
                    "RunState 损坏或 run_id 不匹配，拒绝静默重置；"
                    "请检查 state.json 与 state.json.bak，人工恢复后再续跑"
                )
            return probe
        state = RunState(run_dir=run_dir, run_id=run_id, objective=objective)
        if state.state.run_id != run_id:
            raise ValueError("RunState run_id 与请求不一致，拒绝继续")
        return state

    @staticmethod
    def _write_baseline(path: Path, data: Dict[str, Any]) -> None:
        from engineering.evidence import write_json_atomic

        write_json_atomic(path, data)

    @staticmethod
    def _prepare_tasklist_for_resume(task_manager: Any, tasklist_id: str, tasklist_file: Any) -> None:
        current = task_manager.load_tasklist(tasklist_id)
        if current is not None or tasklist_file is None:
            return
        task_manager.import_items(
            tasklist_id,
            source_file=str(tasklist_file),
            source_path=str(tasklist_file),
        )

    @staticmethod
    def _unknown_resume_paths(
        *,
        git_driver: Any,
        baseline: Dict[str, Any],
        task_manager: Any,
        tasklist_id: str,
        run_dir: Path,
        project_root: Path,
        run_state: Any = None,
    ) -> list:
        if not baseline.get("git_available", True):
            return []
        result = git_driver.changed_paths_since(baseline)
        if not result.success:
            # Unable to establish ownership is itself a waiting condition;
            # callers treat nonempty as blocking.
            return ["<baseline-unreadable:%s>" % (result.error_code or "error")]
        known = set(baseline.get("protected_paths", []) or [])
        current = task_manager.load_tasklist(tasklist_id)
        if current:
            for task in current.tasks:
                known.update(task.changed_paths or [])
                known.update(task.outputs or [])
                extra = getattr(task, "extra", {})
                known.update(
                    item for item in (extra.get("approved_paths", []) if isinstance(extra, dict) else [])
                    if isinstance(item, str)
                )
        if run_state is not None:
            known.update(
                str(item) for item in getattr(run_state.state, "approved_paths", []) or []
            )
            # A current task wait explains changes owned by that task; it does
            # not whitelist unrelated new user paths.
            current_task_id = getattr(run_state.state, "current_task_id", "")
            if current_task_id and current:
                waiting_task = next(
                    (item for item in current.tasks if item.task_id == current_task_id), None
                )
                if waiting_task is not None:
                    known.update(waiting_task.changed_paths or [])
                    known.update(waiting_task.outputs or [])
                    known.update(waiting_task.allowed_paths or [])
        # Lifecycle planning/report artifacts produced by this run are known;
        # only unrelated newly dirty user paths are rejected below.
        for relative in (
            "docs/PRD.md", "docs/ARCHITECTURE.md", "docs/TEST_PLAN.md",
            "docs/UI_DESIGN.md", "docs/TASKS.md",
        ):
            if (project_root / relative).is_file():
                known.add(relative)
        reports_dir = project_root / "docs" / "reports"
        if reports_dir.is_dir():
            for report in reports_dir.glob("*WORKFLOW-LIFECYCLE-RESULT.json"):
                try:
                    known.add(report.relative_to(project_root).as_posix())
                except ValueError:
                    pass
        try:
            evidence_prefix = run_dir.resolve().relative_to(project_root.resolve()).as_posix() + "/"
        except ValueError:
            evidence_prefix = ""
        # TaskList JSON、flock 锁和原子写临时文件是本 run 的正常持久化
        # 产物，不是用户脏修改。只豁免当前 tasklist 的精确文件及该 store
        # 下的临时文件，不能放开整个 .gnhf 或其他 tasklist。
        tasklist_known_prefixes = set()
        try:
            tasklists_dir = Path(task_manager.tasklists_dir).resolve()
            tasklist_file = (tasklists_dir / (tasklist_id + ".json")).resolve()
            tasklist_lock = (tasklists_dir / (tasklist_id + ".lock")).resolve()
            for candidate in (tasklist_file, tasklist_lock):
                known.add(candidate.relative_to(project_root.resolve()).as_posix())
            tasklist_known_prefixes.add(
                tasklist_file.relative_to(project_root.resolve()).as_posix() + "."
            )
        except (OSError, ValueError, AttributeError):
            pass
        changed = set(result.metadata.get("changed_paths", []) or [])
        unknown = sorted(
            path for path in changed
            if path not in known
            and not (evidence_prefix and path.startswith(evidence_prefix))
            and not any(path.startswith(prefix) for prefix in tasklist_known_prefixes)
        )
        return unknown

    @staticmethod
    def _load_approval_records(run_dir: Path) -> list:
        path = run_dir / "approvals.json"
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(data, dict) and isinstance(data.get("approvals"), list):
            return [item for item in data["approvals"] if isinstance(item, dict)]
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            return [data]
        return []

    @classmethod
    def _apply_resume_answers(
        cls,
        *,
        run_dir: Path,
        run_id: str,
        store: Any,
        task_manager: Any,
        tasklist_id: str,
        run_state: Any,
        approval_records: Optional[list] = None,
    ) -> int:
        path = run_dir / "answers.json"
        if not path.is_file():
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("answers.json 无法读取：%s" % exc)
        from engineering.contracts import AgentCallResult
        from task_list_manager import TaskStatus

        entries = data if isinstance(data, list) else [data]
        applied = 0
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("answers 每项必须是 object")
            task_id = str(entry.get("task_id") or run_state.state.current_task_id or "").strip()
            if not task_id:
                raise ValueError("answers 缺少 task_id，且 RunState 无 current_task_id")
            answer = entry.get("answers", entry.get("answer"))
            current = task_manager.load_tasklist_checked(tasklist_id)
            task = next((item for item in current.tasks if item.task_id == task_id), None)
            if task is None:
                raise ValueError("answers 对应任务不存在：%s" % task_id)
            if task.status not in (TaskStatus.NEEDS_INFO, TaskStatus.WAITING_FOR_USER):
                continue
            if task.status == TaskStatus.WAITING_FOR_USER:
                cls._require_matching_waiting_approval(
                    task=task,
                    run_id=run_id,
                    approval_records=approval_records or [],
                )
            normalized_answers = cls._normalize_question_answers(task, answer)
            if not normalized_answers:
                continue
            unanswered_after = [
                question for question in task.needs_info
                if not question.get("answer")
                and (question.get("question_id") or question.get("question"))
                not in normalized_answers
            ]
            if unanswered_after and task.status == TaskStatus.NEEDS_INFO:
                # Persist partial answers but remain NEEDS_INFO. The same
                # answers file is archived so it cannot be replayed; a later
                # resume must provide only the remaining answers.
                def _save_partial_answer(current: Any):
                    target = next(item for item in current.tasks if item.task_id == task_id)
                    task_manager._apply_answers(target, normalized_answers)
                    return target

                task_manager.transact(tasklist_id, _save_partial_answer, run_id=run_id)
                cls._archive_resume_inputs(run_dir, "answers.json")
                path = run_dir / "answers.json"
                continue
            updates: Dict[str, Any] = {
                "answers": normalized_answers,
                "run_id": run_id,
            }
            if task.status == TaskStatus.WAITING_FOR_USER:
                updates["approval_ref"] = "approvals.json:explicit"
            task_manager.transition_task(
                tasklist_id,
                task_id,
                TaskStatus.PENDING,
                **updates,
            )
            store.append_agent_result(
                AgentCallResult(
                    success=True,
                    output=json.dumps(entry, ensure_ascii=False),
                    status="completed",
                ),
                stage="resume",
                kind="user-answers",
                task_id=task_id,
                attempt_id=task.attempt_id,
                summary="应用用户答案并恢复 pending",
                status="passed",
                metadata={"source": "answers.json", "answers": entry},
            )
            applied += 1
            # Consume immediately, even if another question in the same task
            # remains unanswered. A later resume supplies a fresh answers file.
            cls._archive_resume_inputs(run_dir, "answers.json")
            path = run_dir / "answers.json"
        return applied

    @staticmethod
    def _normalize_question_answers(task: Any, answer: Any) -> Dict[str, str]:
        """Bind answers only to currently unanswered qid/question text."""
        if not isinstance(answer, dict):
            if isinstance(answer, str) and len(task.needs_info) == 1:
                answer = {
                    task.needs_info[0].get("question_id")
                    or task.needs_info[0].get("question"): answer
                }
            elif isinstance(answer, list):
                answer = {
                    str(index): value for index, value in enumerate(answer)
                }
            else:
                raise ValueError("answers 必须是 {question_id: answer} 或单问题字符串")
        by_key: Dict[str, str] = {}
        normalized_text = lambda value: " ".join(str(value or "").split()).strip()
        for question in task.needs_info:
            if question.get("answer"):
                continue
            qid = str(question.get("question_id") or "").strip()
            qtext = normalized_text(question.get("question") or question.get("text"))
            candidates = []
            if qid:
                candidates.append(qid)
            if qtext:
                candidates.extend([qtext, normalized_text(qtext)])
            for key in candidates:
                if key in answer and str(answer[key]).strip():
                    by_key[qid or qtext] = str(answer[key]).strip()
                    break
        return by_key

    @staticmethod
    def _require_matching_waiting_approval(
        *, task: Any, run_id: str, approval_records: list
    ) -> None:
        """Require an explicit approved record bound to task and action/command."""
        import hashlib

        pending = [
            item for item in task.needs_info
            if not item.get("answer")
        ]
        for approval in approval_records:
            decision = str(approval.get("decision") or "").lower()
            if decision not in ("approved", "approve", "allow"):
                continue
            if str(approval.get("run_id") or "") != run_id:
                continue
            if str(approval.get("task_id") or "") not in ("", task.task_id):
                continue
            action = str(approval.get("action") or approval.get("action_id") or "")
            supplied_hash = str(
                approval.get("action_sha256")
                or approval.get("command_sha256")
                or ""
            ).lower()
            for question in pending:
                qid = str(question.get("question_id") or "")
                qtext = str(question.get("question") or "")
                expected = hashlib.sha256(
                    (qid + ":" + qtext).encode("utf-8")
                ).hexdigest()
                if action and action in (qid, qtext):
                    return
                if supplied_hash and supplied_hash == expected:
                    return
                if not supplied_hash and qid and str(approval.get("question_id") or "") == qid:
                    return
        raise PermissionError(
            "WAITING_FOR_USER 恢复需要 approvals.json 中 decision=approved "
            "且绑定 run/task/action/command hash 的记录，answers 本身不够"
        )

    @staticmethod
    def _archive_resume_inputs(run_dir: Path, filename: str) -> None:
        path = run_dir / filename
        if not path.is_file():
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = run_dir / ("%s.applied-%s%s" % (path.stem, stamp, path.suffix))
        os.replace(str(path), str(target))

    @staticmethod
    def _discover_doc_paths(root: Path, args: argparse.Namespace) -> Dict[str, Path]:
        """收集生命周期输入，并补齐主 CLI 的显式 UI 设计路径。"""
        from engineering.lifecycle import discover_doc_paths, resolve_input_path

        doc_paths = discover_doc_paths(root, args)
        ui_design_path = resolve_input_path(
            root, getattr(args, "ui_design_path", None)
        )
        if ui_design_path is not None:
            doc_paths["ui_design"] = ui_design_path
        return doc_paths

    @staticmethod
    def _resolve_objective(args: argparse.Namespace, root: Path) -> str:
        task = str(getattr(args, "task", "") or "").strip()
        if task:
            return task
        task_file = getattr(args, "task_file", None)
        if task_file:
            path = Path(str(task_file)).expanduser()
            if not path.is_absolute():
                path = root / path
            try:
                text = path.read_text(encoding="utf-8").strip()
            except OSError:
                return ""
            if text:
                return text
        # Existing PRD is a legitimate objective source for resume-like runs.
        for relative in ("docs/PRD.md", "docs/prd.md"):
            path = root / relative
            if path.is_file():
                try:
                    text = path.read_text(encoding="utf-8").strip()
                except OSError:
                    continue
                if text:
                    return "根据现有 PRD 完成并验证项目：\n" + text[:12000]
        return ""

    @staticmethod
    def _git_preflight(root: Path, *, allow_dirty: bool, allow_non_git: bool):
        def git(*args: str):
            return subprocess.run(
                ["git", "--no-pager", *args],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

        inside = git("rev-parse", "--is-inside-work-tree")
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            if not allow_non_git:
                return False, "", "非 Git 仓库；只有显式 --allow-non-git 才能继续"
            return True, "", "non_git"
        head = git("rev-parse", "HEAD")
        base_sha = head.stdout.strip() if head.returncode == 0 else ""
        status = git("status", "--porcelain=v1", "--untracked-files=all")
        if status.returncode != 0:
            return False, base_sha, "git status 失败：%s" % (status.stderr or status.stdout)
        dirty = bool(status.stdout.strip())
        if dirty and not allow_dirty:
            return (
                False,
                base_sha,
                "工作区已有改动；默认拒绝以避免覆盖/卷入用户修改。"
                "确认归属后使用 --allow-dirty",
            )
        return True, base_sha, ""

    @staticmethod
    def _result_data(result: Any) -> Dict[str, Any]:
        return {
            "run_id": result.run_id,
            "external_agent_shell_ungated": True,
            "project_name": result.project_name,
            "overall_success": result.overall_success,
            "final_status": result.final_status,
            "exit_code": result.exit_code,
            "needs_info": result.needs_info,
            "error": result.error,
            "total_iterations": result.total_iterations,
            "max_iterations": result.max_iterations,
            "reached_iteration_limit": result.reached_iteration_limit,
            "final_gaps": [
                {
                    "dimension": gap.dimension,
                    "description": gap.description,
                    "feature_id": gap.feature_id,
                    "priority": gap.priority,
                    "suggestion": gap.suggestion,
                }
                for gap in result.final_gaps
            ],
            "iterations": [
                {
                    "iteration_index": iteration.iteration_index,
                    "review_passed": iteration.review_passed,
                    "rollback_to": iteration.rollback_to.value if iteration.rollback_to else None,
                    "gaps": [gap.__dict__ for gap in iteration.gaps],
                    "stages": [
                        {
                            "stage": stage.stage.value,
                            "success": stage.success,
                            "status": stage.status,
                            "review_status": stage.review_status,
                            "summary": stage.summary,
                            "error": stage.error,
                            "needs_info": stage.needs_info,
                            "evidence_ids": stage.evidence_ids,
                            "artifacts": _json_safe(stage.artifacts),
                        }
                        for stage in iteration.stages
                    ],
                }
                for iteration in result.iterations
            ],
        }

    def _persist_result(self, run_dir: Path, run_id: str, result: Any) -> None:
        from engineering.evidence import write_json_atomic

        data = self._result_data(result)
        data["run_id"] = run_id
        write_json_atomic(run_dir / "workflow-result.json", data)

    def _write_report(self, root: Path, run_dir: Path, result: Any) -> None:
        try:
            report_dir = root / "docs" / "reports"
            report_dir.mkdir(parents=True, exist_ok=True)
            path = report_dir / ("%s-WORKFLOW-LIFECYCLE-RESULT.json" % run_dir.name)
            path.write_text(
                json.dumps(self._result_data(result), ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
        except OSError:
            # The authoritative run_dir result/evidence remains available.
            pass


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


__all__ = ["ProjectLifecyclePlugin"]
