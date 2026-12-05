"""Ralph autonomous 与 Git/Evidence/TaskList 安全合同的融合测试。

这些测试使用真实 GitDriver、真实 EvidenceStore 和临时仓库；Agent 与测试
子进程通过受控适配器结果替换，但不会绕过 preflight、路径归属、授权判定、
rc/计数解析、max_fix_attempts 或精确提交等本次核心安全行为。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from autonomous.git_driver import GitDriver
from autonomous.handlers.base import StageResult
from autonomous.handlers.dev_handler import DevHandler
from autonomous.handlers.fix_handler import FixHandler
from autonomous.handlers.verify_handler import VerifyHandler, VerifyStageResult
from autonomous.loop_controller import LoopConfig, RalphLoopController, StageKind
from autonomous.run_state import RunState
from autonomous.smart_confirmation import (
    ConfirmationDecision,
    ConfirmationResult,
    RiskLevel,
    SafeCommandResult,
    SmartConfirmation,
)
from engineering.evidence import EvidenceStore
from plugins.autonomous import RalphAutonomousPlugin
from task_list_manager import TaskListManager, TaskStatus


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True,
        check=False, env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"},
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def _init_repo() -> Path:
    root = Path(tempfile.mkdtemp(prefix="ralph-fusion-"))
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")
    (root / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "tracked.txt")
    _git(root, "commit", "-m", "init")
    return root


def _safe_result(
    *,
    rc=0,
    stdout="Ran 1 test in 0.01s\n\nOK\n",
    started=True,
    waiting=False,
    decision=ConfirmationDecision.AUTO,
):
    confirmation = ConfirmationResult(
        decision=decision, reason="controlled test", risk_level=RiskLevel.LOW,
        risk_score=0,
    )
    return SafeCommandResult(
        started=started,
        confirmation=confirmation,
        returncode=rc if started else None,
        stdout=stdout,
        stderr="",
        waiting_for_user=waiting,
        error_message="approval required" if waiting else "",
    )


def _agent(success=True, output="changed"):
    return {
        "success": success,
        "output": output if success else "",
        "error": "" if success else "agent failed",
        "timed_out": False,
    }


class FusionControllerTestBase:
    def setUp(self):
        self.root = _init_repo()
        self.run_id = "r-fusion-001"
        self.run_dir = self.root / ".gnhf" / "runs" / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        # 模拟插件新 run：preflight 前不写 state.json，避免自身证据成为脏路径。
        self.state = RunState(self.run_dir, self.run_id, "objective")
        self.driver = GitDriver(self.root, self.run_id, run_dir=self.run_dir)
        self.evidence = EvidenceStore(self.run_dir, self.run_id)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _controller(self, config=None, handlers=None):
        config = config or LoopConfig(
            max_iterations=1,
            consecutive_failure_abort=5,
            test_command="python3 -m unittest discover",
            allow_non_git=True,
            run_dir=self.root / ".gnhf" / "runs",
        )
        return RalphLoopController(
            config=config,
            project_root=self.root,
            git_driver=self.driver,
            notes_memory=None,
            auto_skill_loader=None,
            smart_confirmation=SmartConfirmation(),
            run_state=self.state,
            dispatcher_adapter=None,
            stage_handlers=handlers or {},
            objective="objective",
            log=lambda *_: None,
            evidence_store=self.evidence,
        )

    def _real_handlers(self, verify_result=None, fix_result=None):
        dev = DevHandler(project_root=str(self.root))
        verify = VerifyHandler(
            git_driver=self.driver,
            test_command="python3 -m unittest discover",
            project_root=str(self.root),
            smart_confirmation=SmartConfirmation(),
            evidence_store=self.evidence,
        )
        fix = FixHandler(project_root=str(self.root))
        return {
            StageKind.PLAN: MagicMock(handle=MagicMock(return_value=StageResult(summary="plan"))),
            StageKind.DEV: dev,
            StageKind.VERIFY: verify,
            StageKind.FIX: fix,
        }

class FusionControllerTestCase(FusionControllerTestBase, unittest.TestCase):
    def test_dirty_and_non_git_preflight_block_before_dev_or_tests(self):
        (self.root / "user.txt").write_text("dirty\n", encoding="utf-8")
        handlers = self._real_handlers()
        with patch("dispatch.legacy._invoke_claude_code_detailed") as agent, patch.object(
            SmartConfirmation, "run_authorized"
        ) as runner:
            rc = self._controller(handlers=handlers).run()
        self.assertEqual(rc, 2)
        self.assertEqual(self.state.state.last_error_code, "dirty_worktree")
        agent.assert_not_called()
        runner.assert_not_called()

        non_git = Path(tempfile.mkdtemp(prefix="ralph-nongit-"))
        try:
            run_dir = non_git / ".gnhf" / "runs" / self.run_id
            run_dir.mkdir(parents=True)
            state = RunState(run_dir, self.run_id, "x")
            driver = GitDriver(non_git, self.run_id, run_dir=run_dir)
            controller = RalphLoopController(
                config=LoopConfig(run_dir=non_git / ".gnhf" / "runs"),
                project_root=non_git, git_driver=driver, notes_memory=None,
                auto_skill_loader=None, smart_confirmation=SmartConfirmation(),
                run_state=state, dispatcher_adapter=None, stage_handlers={},
            )
            with patch("dispatch.legacy._invoke_claude_code_detailed") as agent:
                self.assertEqual(controller.run(), 2)
            agent.assert_not_called()
            self.assertEqual(state.state.last_error_code, "non_git_not_allowed")
        finally:
            shutil.rmtree(non_git, ignore_errors=True)

    def test_default_success_does_not_stage_or_commit(self):
        handlers = self._real_handlers()

        def change_file(*_args, **kwargs):
            (self.root / "agent.txt").write_text("agent\n", encoding="utf-8")
            return _agent()

        with patch("dispatch.legacy._invoke_claude_code_detailed", side_effect=change_file), patch.object(
            SmartConfirmation, "run_authorized", return_value=_safe_result()
        ):
            rc = self._controller(handlers=handlers).run()
        self.assertEqual(rc, 0, self.state.state.last_error)
        self.assertEqual(_git(self.root, "diff", "--cached", "--name-only"), "")
        self.assertIn("agent.txt", _git(self.root, "status", "--porcelain"))
        self.assertEqual(self.state.state.commits_made, 0)
        records = self.evidence.list_records()
        self.assertTrue(any(r.kind == "test" and r.returncode == 0 for r in records))
        self.assertTrue(any(r.kind == "git" and r.metadata.get("git_operation") == "preflight" for r in records))

    def test_auto_commit_uses_only_explicit_changed_paths(self):
        handlers = self._real_handlers()
        config = LoopConfig(
            max_iterations=1, auto_commit=True,
            test_command="python3 -m unittest discover",
            run_dir=self.root / ".gnhf" / "runs",
        )

        def change_file(*_args, **kwargs):
            (self.root / "agent.txt").write_text("agent\n", encoding="utf-8")
            return _agent()

        with patch("dispatch.legacy._invoke_claude_code_detailed", side_effect=change_file), patch.object(
            SmartConfirmation, "run_authorized", return_value=_safe_result()
        ):
            rc = self._controller(config=config, handlers=handlers).run()
        self.assertEqual(rc, 0, self.state.state.last_error)
        self.assertEqual(_git(self.root, "log", "-1", "--format=%s").startswith("ralph iter-1"), True)
        self.assertEqual(_git(self.root, "show", "--name-only", "--format="), "agent.txt")
        self.assertEqual(self.state.state.commits_made, 1)

    def test_protected_path_conflict_waits_and_does_not_rollback_or_commit(self):
        (self.root / "user.txt").write_text("user\n", encoding="utf-8")
        config = LoopConfig(
            max_iterations=1, allow_dirty=True,
            test_command="python3 -m unittest discover",
            allowed_paths=["agent.txt"],
            run_dir=self.root / ".gnhf" / "runs",
        )
        handlers = self._real_handlers()

        def change_protected(*_args, **kwargs):
            (self.root / "user.txt").write_text("agent overwrite\n", encoding="utf-8")
            return _agent()

        with patch("dispatch.legacy._invoke_claude_code_detailed", side_effect=change_protected), patch.object(
            SmartConfirmation, "run_authorized"
        ) as runner:
            controller = self._controller(config=config, handlers=handlers)
            controller._git_driver.rollback = MagicMock()
            rc = controller.run()
        self.assertEqual(rc, 4)
        self.assertEqual(self.state.state.status, "waiting_for_user")
        self.assertEqual(self.state.state.last_error_code, "protected_path_modified")
        self.assertIn("agent overwrite", (self.root / "user.txt").read_text(encoding="utf-8"))
        runner.assert_not_called()
        controller._git_driver.rollback.assert_not_called()

    def test_outside_allowed_paths_fails_without_rollback(self):
        config = LoopConfig(
            max_iterations=1, allowed_paths=["agent.txt"],
            test_command="python3 -m unittest discover",
            run_dir=self.root / ".gnhf" / "runs",
        )
        handlers = self._real_handlers()

        def change_outside(*_args, **kwargs):
            (self.root / "outside.txt").write_text("outside\n", encoding="utf-8")
            return _agent()

        with patch("dispatch.legacy._invoke_claude_code_detailed", side_effect=change_outside), patch.object(
            SmartConfirmation, "run_authorized"
        ) as runner:
            controller = self._controller(config=config, handlers=handlers)
            controller._git_driver.rollback = MagicMock()
            rc = controller.run()
        self.assertEqual(rc, 1)
        self.assertEqual(self.state.state.last_error_code, "paths_outside_allowed")
        runner.assert_not_called()
        controller._git_driver.rollback.assert_not_called()

    def test_ask_without_approval_waits_and_deny_fails(self):
        verify = VerifyHandler(test_command="custom-test", evidence_store=self.evidence)
        ctx = MagicMock()
        ctx.run_id = self.run_id
        ctx.task_id = "exec-test"
        ctx.attempt_id = "att-1-0"
        ctx.tasklist_id = ""
        ctx.iter_index = 1
        ctx.worktree_path = self.root
        ctx.approval = None
        ctx.verify_artifacts = {}
        ctx.agent_output = "ok"
        with patch.object(SmartConfirmation, "run_authorized", return_value=_safe_result(
            started=False, waiting=True, decision=ConfirmationDecision.ASK,
        )):
            result = verify.do_handle(ctx)
        self.assertEqual(result.kind, "waiting")
        self.assertEqual(result.error_code, "test_approval_required")

        with patch.object(SmartConfirmation, "run_authorized", return_value=_safe_result(
            started=False, waiting=False, decision=ConfirmationDecision.DENY,
        )):
            result = verify.do_handle(ctx)
        self.assertEqual(result.kind, "fatal")
        self.assertEqual(result.error_code, "test_denied")

    def test_fix_reverify_bounded_and_fix_failure_not_reverified(self):
        config = LoopConfig(
            max_iterations=1, max_fix_attempts=1,
            test_command="python3 -m unittest discover",
            run_dir=self.root / ".gnhf" / "runs",
        )
        verify_results = [
            VerifyStageResult(kind="retriable", summary="failed", error_code="test_returncode_nonzero",
                        artifacts={"verification_status": "failed", "test_returncode": 1,
                                   "test_results": [0, 1, 0], "test_output_tail": "AssertionError: x"}),
            VerifyStageResult(kind="retriable", summary="still failed", error_code="test_returncode_nonzero",
                        artifacts={"verification_status": "failed", "test_returncode": 1,
                                   "test_results": [0, 1, 0], "test_output_tail": "AssertionError: x"}),
        ]
        verify = MagicMock()
        verify.handle.side_effect = verify_results
        fix = MagicMock()
        fix.handle.return_value = StageResult(kind="success", artifacts={})
        handlers = {
            StageKind.PLAN: MagicMock(handle=MagicMock(return_value=StageResult())),
            StageKind.DEV: MagicMock(handle=MagicMock(return_value=StageResult(artifacts={}))),
            StageKind.VERIFY: verify,
            StageKind.FIX: fix,
        }
        controller = self._controller(config=config, handlers=handlers)
        with patch.object(controller, "_workspace_diff_hash", side_effect=["before", "after"]):
            result = controller.run_one_iteration(1)
        self.assertEqual(result.kind, "failed")
        self.assertEqual(result.error_code, "fix_exhausted")
        self.assertEqual(verify.handle.call_count, 2)
        self.assertEqual(fix.handle.call_count, 1)

        # 相同失败且 FIX 前后无 diff：不得再次运行同一测试。
        verify = MagicMock()
        verify.handle.return_value = verify_results[0]
        fix = MagicMock()
        fix.handle.return_value = StageResult(kind="success", artifacts={})
        handlers[StageKind.VERIFY] = verify
        handlers[StageKind.FIX] = fix
        controller = self._controller(config=config, handlers=handlers)
        result = controller.run_one_iteration(1)
        self.assertEqual(result.error_code, "fix_no_effect")
        self.assertEqual(verify.handle.call_count, 1)
        self.assertEqual(fix.handle.call_count, 1)

        verify = MagicMock()
        verify.handle.return_value = verify_results[0]
        fix = MagicMock()
        fix.handle.return_value = StageResult(kind="retriable", summary="fix failed")
        handlers[StageKind.VERIFY] = verify
        handlers[StageKind.FIX] = fix
        controller = self._controller(config=config, handlers=handlers)
        result = controller.run_one_iteration(1)
        self.assertEqual(result.kind, "retriable")
        self.assertEqual(verify.handle.call_count, 1)

    def test_dev_and_fix_context_separate_run_and_execution_ids(self):
        dev = DevHandler(project_root=str(self.root))
        ctx = MagicMock()
        ctx.run_id = self.run_id
        ctx.task_id = f"exec-{self.run_id}"
        ctx.tasklist_id = ""
        ctx.attempt_id = "att-1-0"
        ctx.iter_index = 1
        ctx.current_plan = "plan"
        ctx.objective = "objective"
        ctx.project_root = self.root
        ctx.allowed_paths = ["agent.txt"]
        ctx.protected_paths = ["user.txt"]
        ctx.base_sha = "abc123"
        ctx.failure_fingerprints = []
        ctx.verify_artifacts = {}
        ctx.evidence_store = None
        with patch("dispatch.legacy._invoke_claude_code_detailed", return_value=_agent()) as dispatch:
            result = dev.do_handle(ctx)
        self.assertEqual(result.kind, "success")
        kwargs = dispatch.call_args.kwargs
        extra = kwargs["extra_context"]
        self.assertEqual(extra["run_id"], self.run_id)
        self.assertEqual(extra["task_id"], f"exec-{self.run_id}")
        self.assertEqual(extra["attempt_id"], "att-1-0")
        self.assertFalse(extra["is_ticket_id"])
        self.assertTrue(extra["no_commit"] and extra["no_push"])
        self.assertIn("plan", extra)

        fix = FixHandler(project_root=str(self.root))
        ctx.verify_artifacts = {
            "test_results": [0, 1, 0],
            "security_issues": [],
            "test_output_tail": "AssertionError: boom",
        }
        ctx.failure_fingerprints = ["fp1"]
        with patch("dispatch.legacy._invoke_claude_code_detailed", return_value=_agent()) as fix_dispatch:
            result = fix.do_handle(ctx)
        self.assertEqual(result.kind, "success")
        fix_extra = fix_dispatch.call_args.kwargs["extra_context"]
        self.assertEqual(fix_extra["run_id"], self.run_id)
        self.assertEqual(fix_extra["task_id"], f"exec-{self.run_id}")
        self.assertIn("verify_failures", fix_extra)
        self.assertEqual(fix_extra["failure_fingerprint"], "fp1")

    def test_run_state_v1_migration_and_waiting_resume(self):
        path = self.run_dir / "state.json"
        self.state.persist()
        old = json.loads(path.read_text(encoding="utf-8"))
        old["schema_version"] = 1
        path.write_text(json.dumps(old), encoding="utf-8")
        migrated = RunState(self.run_dir, self.run_id)
        self.assertEqual(migrated.state.base_sha, "")
        self.assertEqual(migrated.state.exit_code, 0)
        self.assertTrue(migrated.verify_integrity())
        migrated.mark_waiting_for_user("需要批准")
        self.assertEqual(migrated.state.status, "waiting_for_user")
        self.assertEqual(migrated.state.exit_code, 4)
        self.assertTrue(migrated.get_resume_context().can_resume)

    def test_plugin_passes_safety_args_and_precise_exit_code(self):
        args = argparse.Namespace(
            task="x", task_file=None, project_root=str(self.root),
            auto_stage_order="plan,dev,verify,fix", auto_max_iterations=1,
            auto_max_tokens=0, auto_stop_when="", auto_backoff_base=0.0,
            auto_backoff_max=0.0, auto_failure_abort=3,
            auto_git_author_name="a", auto_git_author_email="a@b",
            auto_test_command="", auto_security_analyzer="builtin",
            auto_run_dir=".gnhf/runs", auto_notes_path="notes.md",
            auto_max_size_kb=1024, auto_trim_keep_last_n=20,
            auto_no_caffeinate=True, auto_resume=None, auto_resume_latest=False,
            auto_commit=False, auto_no_commit=False, allow_dirty=False,
            allow_non_git=False, max_fix_attempts=0, approve_no_tests="approved",
            allowed_paths=["agent.txt"], approval_file="approvals.json",
            tasklist_id="", tasklist_store=".gnhf/tasklists",
            tasklist_file=None, task_max_attempts=3, claim_lease_seconds=60,
        )
        plugin = RalphAutonomousPlugin()
        config = plugin._build_loop_config(args, project_root=self.root)
        self.assertFalse(config.auto_commit)
        self.assertEqual(config.max_fix_attempts, 0)
        self.assertEqual(config.approve_no_tests, "approved")
        self.assertEqual(config.allowed_paths, ["agent.txt"])
        self.assertEqual(config.approval_file, Path("approvals.json"))

        args.auto_commit = True
        args.auto_no_commit = True
        self.assertFalse(plugin._build_loop_config(args, self.root).auto_commit)

        ctx = MagicMock()
        ctx.project_root = self.root
        ctx.dry_run = False
        ctx.extra = {}
        ctx.log = lambda *_: None
        with patch.object(plugin, "_build_loop_config", return_value=config), patch.object(
            plugin, "_init_or_load_run_state", return_value=(self.state, self.run_dir)
        ), patch.object(plugin, "_build_components", return_value={
            "git_driver": self.driver, "notes_memory": None,
            "auto_skill_loader": None, "smart_confirmation": SmartConfirmation(),
            "dispatcher_adapter": None, "sleep_guard": MagicMock(),
            "sleep_guard_enabled": False, "evidence_store": self.evidence,
            "tasklist_manager": None, "ponytail_engine": None,
            "ponytail_mode": None, "debt_collector": None,
        }), patch.object(plugin, "_build_stage_handlers", return_value={}), patch(
            "autonomous.loop_controller.RalphLoopController"
        ) as loop_cls:
            loop_cls.return_value.run.return_value = 4
            result = plugin.execute(args, ctx)
        self.assertFalse(result)
        self.assertEqual(ctx.extra["exit_code"], 4)
        self.assertEqual(ctx.extra["run_id"], self.run_id)


class TaskListFusionTestCase(FusionControllerTestBase, unittest.TestCase):
    """真实 TaskManager + EvidenceStore 的票据完成/frontier/lease 回归。"""

    def setUp(self):
        super().setUp()
        self.store_root = self.root / ".gnhf" / "tasklists"
        self.manager = TaskListManager(storage_path=str(self.store_root))
        self.list_obj = self.manager.create_tasklist("fusion")
        self.tasklist_id = self.list_obj.tasklist_id

    def _add_task(self, **kwargs):
        acceptance = kwargs.pop("acceptance_criteria", ["AC-1"])
        spec_refs = kwargs.pop("spec_refs", ["spec.md"])
        requirement_ids = kwargs.pop("requirement_ids", ["REQ-1"])
        allowed_paths = kwargs.pop("allowed_paths", ["agent.txt"])
        from task_list_manager import TaskItem

        item = TaskItem(
            task_id=f"task-{uuid.uuid4().hex[:10]}",
            title=kwargs.pop("title", "task"),
            description="desc",
            requirement_ids=requirement_ids,
            allowed_paths=allowed_paths,
            acceptance_criteria=acceptance,
            spec_refs=spec_refs,
            **kwargs,
        )
        self.manager.import_items(self.tasklist_id, [item])
        return item

    def _claimed_task(self, lease_seconds=60):
        task = self._add_task()
        claim = self.manager.claim_next(
            self.tasklist_id,
            run_id=self.run_id,
            agent_id="test",
            lease_seconds=lease_seconds,
            evidence_registry=self.evidence,
        )
        return task, claim

    def _controller(self, config=None, handlers=None, lease_seconds=60):
        config = config or LoopConfig(
            max_iterations=1,
            consecutive_failure_abort=5,
            test_command="python3 -m unittest discover",
            run_dir=self.root / ".gnhf" / "runs",
            tasklist_id=self.tasklist_id,
            tasklist_store=self.store_root,
            claim_lease_seconds=lease_seconds,
            allowed_paths=["agent.txt"],
            # TaskList 存储位于 .gnhf 下，属于控制器自身产物；测试仓库
            # 用显式 allow_dirty 让 preflight 继续检查其他用户路径。
            allow_dirty=True,
        )
        return RalphLoopController(
            config=config,
            project_root=self.root,
            git_driver=self.driver,
            notes_memory=None,
            auto_skill_loader=None,
            smart_confirmation=SmartConfirmation(),
            run_state=self.state,
            dispatcher_adapter=None,
            stage_handlers=handlers or {},
            objective="objective",
            log=lambda *_: None,
            evidence_store=self.evidence,
            tasklist_manager=self.manager,
        )

    def _success_handlers(self):
        return {
            StageKind.PLAN: MagicMock(handle=MagicMock(return_value=StageResult())),
            StageKind.DEV: MagicMock(handle=MagicMock(return_value=StageResult(
                artifacts={"evidence_ids": []}
            ))),
            StageKind.VERIFY: MagicMock(handle=MagicMock(return_value=StageResult(
                artifacts={
                    "test_results": [1, 0, 0],
                    "test_returncode": 0,
                    "verification_status": "passed",
                    "evidence_ids": [],
                }
            ))),
            StageKind.FIX: MagicMock(handle=MagicMock(return_value=StageResult())),
        }

    def test_dev_only_does_not_complete_and_returns_nonzero(self):
        task, claim = self._claimed_task()
        handlers = self._success_handlers()
        config = LoopConfig(
            max_iterations=1, stage_order=[StageKind.DEV], allow_dirty=True,
            tasklist_id=self.tasklist_id, run_dir=self.root / ".gnhf" / "runs",
        )
        controller = self._controller(config=config, handlers=handlers)
        self.assertIsNone(controller._run_preflight())
        controller._active_claim = claim
        result = controller._run_one_iteration(1)
        self.assertEqual(result.kind, "failed")
        self.assertEqual(result.error_code, "verification_required")
        # 新 controller 走完整 claim/run 路径，验证不是仅公开 API 层失败。
        rc = self._controller(config=config, handlers=handlers).run()
        self.assertNotEqual(rc, 0)
        current = self.manager.load_tasklist_checked(self.tasklist_id)
        self.assertEqual(current.tasks[0].status, TaskStatus.IN_PROGRESS)

    def test_run_level_no_tests_approval_does_not_complete_ac_ticket(self):
        task, claim = self._claimed_task()
        handlers = self._success_handlers()
        handlers[StageKind.VERIFY].handle.return_value = StageResult(
            artifacts={"verification_status": "not_applicable", "evidence_ids": []}
        )
        config = LoopConfig(
            max_iterations=1,
            tasklist_id=self.tasklist_id,
            run_dir=self.root / ".gnhf" / "runs",
            approve_no_tests="用户批准整个 run 无测试",
            allow_dirty=True,
        )
        controller = self._controller(config=config, handlers=handlers)
        self.assertIsNone(controller._run_preflight())
        controller._active_claim = claim
        result = controller._run_one_iteration(1)
        self.assertEqual(result.error_code, "verification_required")
        self.assertIn("逐票", result.summary)
        current = self.manager.load_tasklist_checked(self.tasklist_id)
        self.assertEqual(current.tasks[0].status, TaskStatus.IN_PROGRESS)

    def test_only_failed_task_frontier_returns_1_not_success(self):
        task, claim = self._claimed_task()
        self.manager.transition_task(
            self.tasklist_id, task.task_id, TaskStatus.FAILED,
            lease_token=claim.lease_token, attempt_id=claim.attempt_id,
            last_error="real test failure",
        )
        result = self._controller()._classify_frontier_result()
        self.assertEqual(result.exit_code, 1)
        self.assertNotEqual(result.kind, "success")

    def test_waiting_frontier_returns_4(self):
        task, claim = self._claimed_task()
        self.manager.transition_task(
            self.tasklist_id, task.task_id, TaskStatus.WAITING_FOR_USER,
            lease_token=claim.lease_token, attempt_id=claim.attempt_id,
            waiting_reason="need approval",
        )
        result = self._controller()._classify_frontier_result()
        self.assertEqual(result.exit_code, 4)
        self.assertEqual(result.kind, "waiting")

    def test_forged_evidence_cannot_complete_task(self):
        task, claim = self._claimed_task()
        result = type("R", (), {
            "evidence_ids": ["ev-999999"],
            "error_code": "",
            "changed_paths": [],
        })()
        controller = self._controller()
        controller._active_claim = claim
        error = controller._complete_active_task(result)
        self.assertIn("ev-999999", error)
        current = self.manager.load_tasklist_checked(self.tasklist_id)
        self.assertNotEqual(current.tasks[0].status, TaskStatus.COMPLETED)

    def test_lease_heartbeat_renews_and_old_token_rejected(self):
        task, claim = self._claimed_task(lease_seconds=0.3)
        controller = self._controller(lease_seconds=0.3)
        controller._active_claim = claim
        before = self.manager.load_tasklist_checked(self.tasklist_id).tasks[0].leased_until
        controller._start_lease_heartbeat(claim)
        time.sleep(0.16)
        after = self.manager.load_tasklist_checked(self.tasklist_id).tasks[0].leased_until
        self.assertNotEqual(before, after)
        controller._stop_lease_heartbeat()
        self.assertEqual(controller._check_lease(), "")

        # 新 attempt 接管后，旧 token 必须立即失效。
        self.manager.release_lease(
            self.tasklist_id, task.task_id, claim.lease_token,
            attempt_id=claim.attempt_id,
        )
        new_claim = self.manager.claim_next(
            self.tasklist_id, run_id=self.run_id, agent_id="new", lease_seconds=60,
        )
        self.assertIsNotNone(new_claim)
        self.assertTrue(controller._check_lease())
        self.assertEqual(controller._lease_lost_error.split(":", 1)[0], "RuntimeError")

    def test_real_passed_evidence_completes_and_agent_success_alone_does_not(self):
        task, claim = self._claimed_task()
        verify = VerifyHandler(
            git_driver=self.driver,
            test_command="python3 -m unittest discover",
            project_root=str(self.root),
            smart_confirmation=SmartConfirmation(),
            evidence_store=self.evidence,
            tasklist_id=self.tasklist_id,
        )
        ctx = MagicMock()
        ctx.run_id = self.run_id
        ctx.task_id = task.task_id
        ctx.tasklist_id = self.tasklist_id
        ctx.attempt_id = claim.attempt_id
        ctx.iter_index = 1
        ctx.worktree_path = self.root
        ctx.approval = None
        ctx.lease_checker = None
        ctx.evidence_store = self.evidence
        ctx.metadata = {}
        with patch.object(SmartConfirmation, "run_authorized", return_value=_safe_result()):
            result = verify.do_handle(ctx)
        self.assertEqual(result.kind, "success")
        evidence_id = result.artifacts["evidence_ids"][0]
        self.assertTrue(str(evidence_id).startswith("ev-"))
        success_result = type("R", (), {
            "evidence_ids": [evidence_id],
            "error_code": "",
            "changed_paths": [],
        })()
        controller = self._controller()
        controller._active_claim = claim
        error = controller._complete_active_task(success_result)
        self.assertEqual(error, "")
        current = self.manager.load_tasklist_checked(self.tasklist_id)
        self.assertEqual(current.tasks[0].status, TaskStatus.COMPLETED)
        self.assertIn(evidence_id, current.tasks[0].evidence_refs)

    def test_failed_first_verify_evidence_is_replaced_by_passed_completion_set(self):
        """失败历史保留，但完成校验只接受最终通过证据。"""
        task, claim = self._claimed_task()
        ctx = MagicMock()
        ctx.run_id = self.run_id
        ctx.task_id = task.task_id
        ctx.tasklist_id = self.tasklist_id
        ctx.attempt_id = claim.attempt_id
        ctx.iter_index = 1
        ctx.worktree_path = self.root
        ctx.approval = None
        ctx.lease_checker = None
        ctx.evidence_store = self.evidence
        ctx.metadata = {}
        verify = VerifyHandler(
            git_driver=self.driver,
            test_command="python3 -m unittest discover",
            project_root=str(self.root),
            smart_confirmation=SmartConfirmation(),
            evidence_store=self.evidence,
            tasklist_id=self.tasklist_id,
        )
        with patch.object(SmartConfirmation, "run_authorized") as run_authorized:
            run_authorized.side_effect = [
                _safe_result(rc=1, stdout="Ran 1 test\nFAILED (failures=1)"),
                _safe_result(rc=0, stdout="Ran 1 test in 0.01s\n\nOK"),
            ]
            first = verify.do_handle(ctx)
            second = verify.do_handle(ctx)
        self.assertNotEqual(first.kind, "success")
        self.assertEqual(second.kind, "success")
        failed_id = first.artifacts["evidence_ids"][0]
        passed_id = second.artifacts["evidence_ids"][0]
        result = type("R", (), {
            "evidence_ids": [failed_id, passed_id],
            "error_code": "",
            "changed_paths": [],
        })()
        controller = self._controller()
        controller._active_claim = claim
        error = controller._complete_active_task(result)
        self.assertEqual(error, "")
        completed = self.manager.load_tasklist_checked(self.tasklist_id).tasks[0]
        self.assertEqual(completed.status, TaskStatus.COMPLETED)
        self.assertIn(passed_id, completed.evidence_refs)
        # 失败记录仍在 run 证据历史中，没有被删除或改写。
        all_records = {r.evidence_id: r for r in self.evidence.list_records()}
        self.assertEqual(all_records[failed_id].status, "failed")

    def test_dev_and_fix_receive_acceptance_requirements_and_failure_rc(self):
        task, claim = self._claimed_task()
        controller = self._controller()
        controller._active_claim = claim
        iter_ctx = self._make_ticket_iter_ctx(task, claim)
        dev = DevHandler(project_root=str(self.root))
        with patch("dispatch.legacy._invoke_claude_code_detailed", return_value=_agent()) as dispatch:
            result = dev.do_handle(iter_ctx)
        self.assertEqual(result.kind, "success")
        extra = dispatch.call_args.kwargs["extra_context"]
        self.assertEqual(extra["requirement_ids"], ["REQ-1"])
        self.assertEqual(extra["acceptance_criteria"], ["AC-1"])
        self.assertEqual(extra["spec_refs"], ["spec.md"])
        self.assertIn("AC-1", dispatch.call_args.kwargs["task"] + json.dumps(extra))

        fix = FixHandler(project_root=str(self.root))
        iter_ctx.verify_artifacts = {
            "test_results": [0, 1, 0],
            "test_returncode": 17,
            "verification_status": "failed",
            "test_output_tail": "AssertionError: expected AC-1",
            "security_issues": [],
        }
        with patch("dispatch.legacy._invoke_claude_code_detailed", return_value=_agent()) as dispatch:
            result = fix.do_handle(iter_ctx)
        self.assertEqual(result.kind, "success")
        kwargs = dispatch.call_args.kwargs
        self.assertEqual(kwargs["extra_context"]["verify_failures"]["returncode"], 17)
        self.assertEqual(kwargs["extra_context"]["acceptance_criteria"], ["AC-1"])
        self.assertIn("returncode: 17", kwargs["task"])
        self.assertIn("AC-1", kwargs["task"])

    def _make_ticket_iter_ctx(self, task, claim):
        from autonomous.loop_controller import IterationContext

        return IterationContext(
            run_id=self.run_id,
            iter_index=1,
            stage=StageKind.DEV,
            current_plan="plan",
            notes_snapshot="",
            prev_results=[],
            project_root=self.root,
            worktree_path=self.root,
            objective="objective",
            task_id=task.task_id,
            tasklist_id=self.tasklist_id,
            attempt_id=claim.attempt_id,
            lease_token=claim.lease_token,
            evidence_store=self.evidence,
            tasklist_manager=self.manager,
            allowed_paths=["agent.txt"],
            requirement_ids=task.requirement_ids,
            acceptance_criteria=task.acceptance_criteria,
            spec_refs=task.spec_refs,
            previous_evidence_ids=task.evidence_refs,
        )

    def test_non_git_mode_runs_without_changed_paths_since(self):
        non_git = Path(tempfile.mkdtemp(prefix="ralph-nongit-run-"))
        try:
            run_dir = non_git / ".gnhf" / "runs" / self.run_id
            run_dir.mkdir(parents=True)
            state = RunState(run_dir, self.run_id, "x")
            driver = GitDriver(non_git, self.run_id, run_dir=run_dir)
            evidence = EvidenceStore(run_dir, self.run_id)
            config = LoopConfig(
                max_iterations=1, allow_non_git=True,
                test_command="python3 -m unittest discover",
                run_dir=non_git / ".gnhf" / "runs",
            )
            controller = RalphLoopController(
                config=config, project_root=non_git, git_driver=driver,
                notes_memory=None, auto_skill_loader=None,
                smart_confirmation=SmartConfirmation(), run_state=state,
                dispatcher_adapter=None, stage_handlers={}, evidence_store=evidence,
            )
            self.assertEqual(controller._run_preflight(), None)
            self.assertTrue(controller._is_non_git_mode())
            controller._git_driver.changed_paths_since = MagicMock(
                side_effect=AssertionError("non-Git must not call changed_paths_since")
            )
            ctx = MagicMock()
            ctx.task_id = "exec-test"
            ctx.attempt_id = "att-1-0"
            ctx.tasklist_id = ""
            ctx.iter_index = 1
            ctx.allowed_paths = []
            ctx.metadata = {}
            ctx.project_root = non_git
            ctx.worktree_path = non_git
            self.assertIsNone(controller._check_changed_paths(ctx))
            self.assertTrue(ctx.metadata["non_git_declaration_only"])
        finally:
            shutil.rmtree(non_git, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
