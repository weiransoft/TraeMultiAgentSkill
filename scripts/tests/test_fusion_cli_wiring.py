"""Engineering Fusion CLI 止血回归测试。

重点：
- 真实 main_compat -> facade -> GoalDispatcher 退出码映射；
- 预检错误 2、插件 ctx.extra['exit_code'] 优先、旧 bool 插件兼容；
- 新 parser 参数默认值/范围校验；
- Goal 高级参数与 LoopEngineering stop_when/run_id 真实接线。
"""

import argparse
import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import facade
from cli.parser import (
    parse_arguments,
    validate_auto_stage_order,
    validate_fusion_args,
)
from dispatcher.plugin_context import PluginContext
from loop_engineering.config_loader import build_loop_config
from loop_engineering.kernel import LoopKernel
from loop_engineering.models import LoopEngineeringConfig, LoopEventType
from loop_goal import GoalRegistry
from plugins.multi_goal import MultiGoalPlugin
from plugins.resume import GoalResumePlugin


def _parse(argv):
    with patch.object(sys, "argv", ["test"] + argv):
        return parse_arguments()


class _ControlledExitPlugin:
    """仅替换 BUILTIN_PLUGINS 的最小测试插件；不 mock facade 退出码逻辑。"""

    @property
    def name(self):
        return "fusion-controlled"

    @property
    def priority(self):
        return 99

    @property
    def mutex_with(self):
        return set()

    @property
    def requires_task(self):
        return False

    def matches(self, args):
        return (
            getattr(args, "multi_goal", None) is not None
            or getattr(args, "project_full_lifecycle", False)
        )

    def execute(self, args, ctx):
        task = getattr(args, "task", "") or ""
        if not task:
            ctx.extra["exit_code"] = 0
            return True
        if task.startswith("BOOL"):
            return task.endswith("0")
        code = int(task.rsplit(":", 1)[1])
        ctx.extra["exit_code"] = code
        return code in (0, 3)

    def cleanup(self, ctx, exc):
        return None


class TestMainCompatExitCodes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fusion_cli_"))
        self.root = self.tmp / "project"
        self.root.mkdir()
        self._argv = sys.argv

    def tearDown(self):
        sys.argv = self._argv
        shutil.rmtree(self.tmp, ignore_errors=True)
        with facade._watcher_tracking_lock:
            facade._watcher_refs.clear()

    def _main(self, argv):
        sys.argv = ["prog", "--project-root", str(self.root), "--no-hot-reload"] + argv
        with patch("plugins.BUILTIN_PLUGINS", [_ControlledExitPlugin()]):
            with contextlib.redirect_stdout(io.StringIO()):
                return facade.main_compat()

    def test_exit_codes_0_1_2_4_pass_through_main_compat(self):
        for code in (0, 1, 2, 4):
            with self.subTest(code=code):
                self.assertEqual(
                    self._main(["--multi-goal", "root", "--task", f"EXIT:{code}"]),
                    code,
                )

    def test_legacy_bool_result_maps_0_and_1(self):
        self.assertEqual(
            self._main(["--multi-goal", "root", "--task", "BOOL0"]), 0
        )
        self.assertEqual(
            self._main(["--multi-goal", "root", "--task", "BOOL1"]), 1
        )

    def test_lifecycle_task_exemption_reaches_plugin(self):
        self.assertEqual(
            self._main(["--project-full-lifecycle", "--task", "EXIT:0"]), 0
        )
        # 无 task 也应豁免 facade 必填检查，由生命周期插件内部校验 objective。
        self.assertEqual(self._main(["--project-full-lifecycle"]), 0)

    def test_missing_task_is_precheck_2(self):
        self.assertEqual(self._main([]), 2)

    def test_lifecycle_conflict_is_precheck_2(self):
        self.assertEqual(
            self._main(["--project-full-lifecycle", "--autonomous"]), 2
        )

    def test_lifecycle_resume_does_not_activate_autonomous_mutex(self):
        captured = {}

        class CaptureLifecycle(_ControlledExitPlugin):
            def execute(self, args, ctx):
                captured["lifecycle"] = args.project_full_lifecycle
                captured["autonomous"] = args.autonomous
                captured["test_command"] = getattr(args, "test_command", None)
                captured["auto_test_command"] = args.auto_test_command
                ctx.extra["exit_code"] = 0
                return True

        sys.argv = [
            "prog", "--project-root", str(self.root), "--no-hot-reload",
            "--lifecycle-resume", "r-test-run", "--test-command", "pytest -q",
        ]
        with patch("plugins.BUILTIN_PLUGINS", [CaptureLifecycle()]):
            with contextlib.redirect_stdout(io.StringIO()):
                code = facade.main_compat()
        self.assertEqual(code, 0)
        self.assertTrue(captured["lifecycle"])
        self.assertFalse(captured["autonomous"])
        self.assertEqual(captured["test_command"], "pytest -q")
        self.assertEqual(captured["auto_test_command"], "pytest -q")

    def test_lifecycle_resume_missing_run_returns_2_from_real_plugin(self):
        sys.argv = [
            "prog",
            "--project-root", str(self.root),
            "--no-hot-reload",
            "--lifecycle-resume", "r-does-not-exist",
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = facade.main_compat()
        self.assertEqual(code, 2, output.getvalue())

    def test_auto_review_appends_review_stage(self):
        captured = {}

        class CapturePlugin(_ControlledExitPlugin):
            @property
            def name(self):
                return "autonomous"

            @property
            def priority(self):
                return 5

            @property
            def mutex_with(self):
                return set()

            def matches(self, args):
                return bool(getattr(args, "autonomous", False))

            def execute(self, args, ctx):
                captured["stage_order"] = args.auto_stage_order
                captured["confirm_mode"] = args.auto_confirm_mode
                ctx.extra["exit_code"] = 0
                return True

        sys.argv = [
            "prog", "--project-root", str(self.root), "--no-hot-reload",
            "--autonomous", "--task", "hello", "--auto-review",
            "--auto-stage-order", "plan,dev,verify,fix",
        ]
        with patch("plugins.BUILTIN_PLUGINS", [CapturePlugin()]):
            with contextlib.redirect_stdout(io.StringIO()):
                code = facade.main_compat()
        self.assertEqual(code, 0)
        self.assertEqual(captured["stage_order"], "plan,dev,verify,fix,review")

    def test_unsupported_confirm_mode_returns_2(self):
        for mode in ("whitelist-only", "blacklist-only"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    self._main([
                        "--autonomous", "--task", "hello",
                        "--auto-confirm-mode", mode,
                    ]),
                    2,
                )

    def test_lifecycle_doc_flags_outside_lifecycle_are_rejected(self):
        self.assertEqual(
            self._main(["--task", "hello", "--prd-path", "docs/PRD.md"]),
            2,
        )

    def test_invalid_auto_stage_order_returns_1(self):
        self.assertEqual(
            self._main([
                "--autonomous",
                "--task", "EXIT:0",
                "--auto-stage-order", "plan,bogus,verify",
            ]),
            1,
        )

    def test_invalid_review_base_returns_1(self):
        self.assertEqual(
            self._main([
                "--task", "hello",
                "--review-base", "definitely-not-a-valid-ref-fusion",
            ]),
            1,
        )


class TestWorkflowMissingInputs(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fusion_docs_"))
        self.root = self.tmp / "project"
        self.root.mkdir()
        self._argv = sys.argv

    def tearDown(self):
        sys.argv = self._argv
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rc(self, argv):
        sys.argv = ["prog", "--project-root", str(self.root), "--no-hot-reload"] + argv
        with contextlib.redirect_stdout(io.StringIO()):
            return facade.main_compat()

    def test_missing_proposal_doc_returns_2(self):
        self.assertEqual(
            self._rc([
                "--proposal-review-only",
                "--proposal-doc",
                "missing-proposal.md",
            ]),
            2,
        )

    def test_missing_business_analysis_report_returns_2(self):
        self.assertEqual(
            self._rc([
                "--business-flow-design-only",
                "--analysis-report",
                "missing-flow.md",
            ]),
            2,
        )

    def test_missing_browser_plan_dir_returns_2(self):
        self.assertEqual(
            self._rc([
                "--browser-test-exec-only",
                "--test-plan-dir",
                "missing-plan",
                "--target-url",
                "http://127.0.0.1:9",
            ]),
            2,
        )

    def test_browser_plan_missing_required_files_returns_2(self):
        plan = self.root / "plan"
        plan.mkdir()
        self.assertEqual(
            self._rc([
                "--browser-test-exec-only",
                "--test-plan-dir",
                "plan",
                "--target-url",
                "http://127.0.0.1:9",
            ]),
            2,
        )

    def test_missing_spec_outside_lifecycle_still_returns_2(self):
        self.assertEqual(
            self._rc(["--task", "hello", "--spec-doc", "missing-spec.md"]),
            2,
        )

    def test_valid_proposal_doc_normal_path_still_returns_0(self):
        doc = self.root / "proposal.md"
        doc.write_text("# proposal", encoding="utf-8")
        self.assertEqual(
            self._rc(["--proposal-review-only", "--proposal-doc", "proposal.md"]),
            0,
        )


class TestLifecycleMissingSpecMainCompat(unittest.TestCase):
    """缺失显式 Spec 必须穿过真实 ReviewService 形成 waiting/4，而非预检 2。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fusion_lifecycle_spec_"))
        self.root = self.tmp / "project"
        self.root.mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tests" / ".gitkeep").write_text("", encoding="utf-8")
        (self.root / ".gitignore").write_text(".gnhf/\n__pycache__/\n", encoding="utf-8")
        (self.root / "README.md").write_text("seed\n", encoding="utf-8")
        self._git("init", "-q")
        self._git("config", "user.email", "fusion-cli@example.com")
        self._git("config", "user.name", "Fusion CLI Test")
        self._git("add", ".gitignore", "README.md", "tests/.gitkeep")
        self._git("commit", "-qm", "initial")
        self._argv = sys.argv

    def tearDown(self):
        sys.argv = self._argv
        shutil.rmtree(self.tmp, ignore_errors=True)
        with facade._watcher_tracking_lock:
            facade._watcher_refs.clear()

    def _git(self, *args):
        import subprocess

        result = subprocess.run(
            ["git", "--no-pager", *args],
            cwd=str(self.root),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
        return result.stdout.strip()

    def _assert_missing_spec_waits_without_review_agent(
        self, spec_doc="does-not-exist-spec.md"
    ):
        from tests.test_fusion_lifecycle_integration import FakeAdapter

        FakeAdapter.reset()
        sys.argv = [
            "prog",
            "--project-root", str(self.root),
            "--no-hot-reload",
            "--project-full-lifecycle",
            "--task", "missing explicit spec must wait",
            "--spec-doc", spec_doc,
            "--standards-doc", "does-not-exist-standards.md",
            "--auto-test-command", "python3 -m unittest discover -s tests",
        ]
        output = io.StringIO()
        with patch(
            "claude_code_subagent_adapter.ClaudeCodeSubAgentAdapter", FakeAdapter
        ):
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = facade.main_compat()

        self.assertEqual(code, 4, output.getvalue())
        review_calls = [
            call for call in FakeAdapter.calls
            if call["context"].get("review_type") in ("spec", "standards")
        ]
        self.assertEqual(review_calls, [], "na_pending 不应调用任何 review agent")

        run_dirs = sorted((self.root / ".gnhf" / "runs").glob("r-*"))
        self.assertEqual(len(run_dirs), 1)
        verdict_files = list((run_dirs[0] / "evidence" / "review").glob("*/verdict.json"))
        self.assertTrue(verdict_files)
        import json

        verdict = json.loads(verdict_files[-1].read_text(encoding="utf-8"))
        self.assertEqual(verdict["status"], "waiting_for_user")
        self.assertEqual(verdict["axes"]["spec"]["status"], "na_pending")
        self.assertEqual(verdict["axes"]["spec"]["attempts"], 0)
        self.assertEqual(verdict["axes"]["standards"]["status"], "na_pending")
        result = json.loads(
            (run_dirs[0] / "workflow-result.json").read_text(encoding="utf-8")
        )
        self.assertEqual(result["exit_code"], 4)
        self.assertEqual(result["final_status"], "waiting_for_user")

    def test_missing_explicit_spec_returns_4_without_review_agent(self):
        self._assert_missing_spec_waits_without_review_agent()

    def test_empty_explicit_spec_returns_4_without_review_agent(self):
        empty_spec = self.root / "empty-spec.md"
        empty_spec.write_text("  \n", encoding="utf-8")
        # 纳入测试基线，避免脏区预检先于 ReviewService 返回 2。
        self._git("add", "empty-spec.md")
        self._git("commit", "-qm", "empty spec fixture")
        # 空文件与缺失文件都由 ReviewService 归一为 present=False/na_pending。
        self._assert_missing_spec_waits_without_review_agent("empty-spec.md")


class TestFusionParser(unittest.TestCase):
    def test_defaults_match_architecture(self):
        args = _parse([])
        self.assertIsNone(args.tasklist_file)
        self.assertIsNone(args.tasklist_id)
        self.assertEqual(args.tasklist_store, ".gnhf/tasklists")
        self.assertEqual(args.claim_lease_seconds, 1800)
        self.assertEqual(args.task_max_attempts, 3)
        self.assertEqual(args.max_fix_attempts, 2)
        self.assertEqual(args.max_review_rounds, 2)
        self.assertIsNone(args.review_base)
        self.assertIsNone(args.spec_doc)
        self.assertIsNone(args.prd_path)
        self.assertIsNone(args.architecture_path)
        self.assertIsNone(args.ui_design_path)
        self.assertIsNone(args.test_plan_path)
        self.assertIsNone(args.spec_path)
        self.assertIsNone(args.test_command)
        self.assertIsNone(args.standards_doc)
        self.assertIsNone(args.spec_na_reason)
        self.assertIsNone(args.standards_na_reason)
        self.assertIsNone(args.approve_no_tests)
        self.assertIsNone(args.resume_run_id)
        self.assertIsNone(args.approval_file)
        self.assertFalse(args.auto_review)
        self.assertEqual(args.lifecycle_max_iterations, 3)
        self.assertFalse(args.allow_dirty)
        self.assertFalse(args.allow_non_git)
        self.assertFalse(args.auto_commit)
        self.assertTrue(args.auto_no_commit is False)
        self.assertEqual(args.auto_confirm_mode, "smart")

    def test_new_values_parse_and_max_iterations_alias(self):
        args = _parse([
            "--tasklist-id", "tl-1",
            "--claim-lease-seconds", "60",
            "--task-max-attempts", "20",
            "--max-fix-attempts", "0",
            "--max-review-rounds", "5",
            "--review-base", "HEAD",
            "--spec-doc", "spec.md",
            "--standards-doc", "standards.md",
            "--spec-na-reason", "no spec",
            "--standards-na-reason", "",
            "--approve-no-tests", "no tests in library",
            "--auto-review",
            "--lifecycle-max-iterations", "10",
            "--allow-dirty",
            "--allow-non-git",
            "--auto-commit",
        ])
        self.assertEqual(args.tasklist_id, "tl-1")
        self.assertEqual(args.claim_lease_seconds, 60)
        self.assertEqual(args.task_max_attempts, 20)
        self.assertEqual(args.max_fix_attempts, 0)
        self.assertEqual(args.max_review_rounds, 5)
        self.assertEqual(args.review_base, "HEAD")
        self.assertEqual(args.lifecycle_max_iterations, 10)
        self.assertTrue(args.auto_review)
        self.assertTrue(args.allow_dirty)
        self.assertTrue(args.allow_non_git)
        self.assertTrue(args.auto_commit)

        alias = _parse(["--max-iterations", "4"])
        self.assertEqual(alias.lifecycle_max_iterations, 4)
        self.assertEqual(alias.loop, 1)
        self.assertEqual(alias.loop_max_iterations, 50)

        docs = _parse([
            "--project-full-lifecycle",
            "--prd-path", "docs/prd.md",
            "--architecture-path", "docs/arch.md",
            "--ui-design-path", "docs/ui.md",
            "--test-plan-path", "docs/test-plan.md",
            "--spec-path", "docs/spec.md",
            "--test-command", "pytest -q",
        ])
        self.assertEqual(docs.prd_path, "docs/prd.md")
        self.assertEqual(docs.architecture_path, "docs/arch.md")
        self.assertEqual(docs.ui_design_path, "docs/ui.md")
        self.assertEqual(docs.test_plan_path, "docs/test-plan.md")
        self.assertEqual(docs.spec_path, "docs/spec.md")
        self.assertEqual(docs.test_command, "pytest -q")
        lifecycle_command = _parse(["--lifecycle-test-command", "unittest"])
        self.assertEqual(lifecycle_command.test_command, "unittest")

    def test_invalid_bounded_values_exit_2(self):
        cases = [
            ["--claim-lease-seconds", "59"],
            ["--claim-lease-seconds", "86401"],
            ["--task-max-attempts", "0"],
            ["--task-max-attempts", "21"],
            ["--max-fix-attempts", "-1"],
            ["--max-review-rounds", "0"],
            ["--lifecycle-max-iterations", "11"],
            ["--max-iterations", "0"],
            ["--claim-lease-seconds", "not-int"],
            ["--tasklist-file", "a.json", "--tasklist-id", "tl-1"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        _parse(argv)
                self.assertEqual(raised.exception.code, 2)

    def test_validate_fusion_args_programmatic_and_paths(self):
        root = Path(tempfile.mkdtemp(prefix="fusion_validate_"))
        try:
            args = argparse.Namespace(
                claim_lease_seconds=60,
                task_max_attempts=3,
                max_fix_attempts=2,
                max_review_rounds=2,
                lifecycle_max_iterations=3,
                tasklist_file=None,
                tasklist_id=None,
                tasklist_store=".gnhf/tasklists",
            )
            self.assertIsNone(validate_fusion_args(args, root))
            args.max_fix_attempts = 6
            self.assertIn("max-fix-attempts", validate_fusion_args(args, root))
            args.max_fix_attempts = 2
            args.tasklist_store = "../outside"
            self.assertIn("tasklist-store", validate_fusion_args(args, root))
            args.tasklist_store = ".gnhf/tasklists"
            args.spec_doc = "missing-spec.md"
            self.assertIn("spec-doc", validate_fusion_args(args, root))

            args.project_full_lifecycle = True
            self.assertIsNone(validate_fusion_args(args, root))

            empty_spec = root / "empty-spec.md"
            empty_spec.write_text("  \n", encoding="utf-8")
            args.spec_doc = "empty-spec.md"
            self.assertIsNone(validate_fusion_args(args, root))

            spec_dir = root / "spec-dir"
            spec_dir.mkdir()
            args.spec_doc = "spec-dir"
            self.assertIn("spec-doc", validate_fusion_args(args, root))

            args.spec_doc = "../outside-spec.md"
            self.assertIn("spec-doc", validate_fusion_args(args, root))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_auto_stage_order_validation_helper(self):
        args = argparse.Namespace(auto_stage_order="plan,dev,verify,review")
        self.assertIsNone(validate_auto_stage_order(args))
        args.auto_stage_order = "plan,unknown,verify"
        self.assertIn("unknown", validate_auto_stage_order(args))

    def test_help_states_no_commit_default(self):
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            with self.assertRaises(SystemExit) as raised:
                _parse(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("默认 no-commit", stdout.getvalue())


class TestLifecycleInputMapping(unittest.TestCase):
    def test_doc_paths_and_test_command_reach_executor_contract(self):
        from engineering.lifecycle import test_command_from_args

        root = Path(tempfile.mkdtemp(prefix="fusion_lifecycle_inputs_"))
        try:
            args = argparse.Namespace(
                prd_path="inputs/PRD.md",
                architecture_path="inputs/ARCH.md",
                ui_design_path="inputs/UI.md",
                test_plan_path="inputs/TEST.md",
                spec_path="inputs/SPEC.md",
                spec_doc=None,
                test_command="pytest -q",
                lifecycle_test_command=None,
                auto_test_command="old-auto-command",
            )
            from plugins.project_lifecycle import ProjectLifecyclePlugin

            docs = ProjectLifecyclePlugin._discover_doc_paths(root, args)
            resolved_root = root.resolve()
            self.assertEqual(docs["prd"], resolved_root / "inputs" / "PRD.md")
            self.assertEqual(docs["architecture"], resolved_root / "inputs" / "ARCH.md")
            self.assertEqual(docs["spec"], resolved_root / "inputs" / "SPEC.md")
            self.assertEqual(docs["test_plan"], resolved_root / "inputs" / "TEST.md")
            self.assertEqual(docs["ui_design"], resolved_root / "inputs" / "UI.md")
            self.assertEqual(test_command_from_args(args), "pytest -q")

            args.test_command = None
            args.lifecycle_test_command = "lifecycle-command"
            self.assertEqual(test_command_from_args(args), "lifecycle-command")
            args.lifecycle_test_command = None
            self.assertEqual(test_command_from_args(args), "old-auto-command")
        finally:
            shutil.rmtree(root, ignore_errors=True)


class TestGoalArgumentWiring(unittest.TestCase):
    def test_multi_goal_forwards_advanced_options(self):
        args = argparse.Namespace(
            multi_goal="root",
            max_concurrent=4,
            reuse_threshold=0.91,
            disable_iteration_reuse=True,
            goal_report="json",
        )
        ctx = PluginContext(project_root=Path("."), log=lambda *_: None)
        with patch(
            "dispatch.legacy.dispatch_agent_v2_with_multi_goal",
            return_value=True,
        ) as dispatch:
            result = MultiGoalPlugin().execute(args, ctx)
        self.assertTrue(result)
        dispatch.assert_called_once_with(
            root_goal_id="root",
            max_concurrent=4,
            reuse_threshold=0.91,
            reuse_enabled=False,
            report_format="json",
            project_root=".",
        )

    def test_resume_forwards_force_and_persists_max_count(self):
        root = Path(tempfile.mkdtemp(prefix="fusion_resume_"))
        try:
            registry = GoalRegistry(storage_root=str(root / ".trae" / "goals"))
            registry.create_goal(description="goal", goal_id="goal-1")
            args = argparse.Namespace(
                goal_resume="goal-1",
                goal_resume_force=True,
                goal_max_resume_count=5,
                goal_max_resume_count_explicit=True,
            )
            ctx = PluginContext(project_root=root, log=lambda *_: None)
            with patch(
                "dispatch.legacy.dispatch_agent_v2_with_goal_resume",
                return_value=True,
            ) as dispatch:
                result = GoalResumePlugin().execute(args, ctx)
            self.assertTrue(result)
            dispatch.assert_called_once_with(
                goal_id="goal-1",
                force=True,
                max_resume_count=5,
                project_root=str(root),
            )
            self.assertEqual(
                registry.get_goal_or_raise("goal-1").max_resume_count, 5
            )
        finally:
            shutil.rmtree(root, ignore_errors=True)


class TestLoopEngineeringWiring(unittest.TestCase):
    def test_stop_when_precedence_and_no_commit_default(self):
        auto_cfg = MagicMock()
        auto_cfg.stop_when = "CFG_STOP"
        auto_cfg.loop_engineering_enabled = False
        auto_cfg.auto_commit = False
        args = argparse.Namespace(
            task="TASK_AS_STOP",
            loop_stop_when="CLI_STOP",
            loop_type=None,
            loop_discovery=None,
            loop_evaluator=None,
            loop_human_checkpoint_every=None,
            loop_max_iterations=None,
            loop_max_tokens=None,
            loop_sampling_read_ratio=None,
            auto_commit=False,
            auto_no_commit=False,
        )
        cfg = build_loop_config(args, project_root=Path("/tmp/project"), autonomous_config=auto_cfg)
        self.assertEqual(cfg.stop_when, "CLI_STOP")
        self.assertFalse(cfg.auto_commit)
        self.assertEqual(cfg.extra["commit_status"], "not_requested")

        args.loop_stop_when = ""
        cfg = build_loop_config(args, project_root=Path("/tmp/project"), autonomous_config=auto_cfg)
        self.assertEqual(cfg.stop_when, "CFG_STOP")

        auto_cfg.stop_when = ""
        cfg = build_loop_config(args, project_root=Path("/tmp/project"), autonomous_config=auto_cfg)
        self.assertEqual(cfg.stop_when, "TASK_AS_STOP")

    def test_auto_no_commit_wins_over_auto_commit(self):
        auto_cfg = MagicMock()
        auto_cfg.stop_when = ""
        auto_cfg.loop_engineering_enabled = False
        auto_cfg.auto_commit = True
        args = argparse.Namespace(
            task="task",
            loop_stop_when="",
            auto_commit=True,
            auto_no_commit=True,
        )
        cfg = build_loop_config(args, project_root=Path("/tmp/project"), autonomous_config=auto_cfg)
        self.assertFalse(cfg.auto_commit)
        self.assertEqual(cfg.extra["commit_status"], "not_requested")

    def test_kernel_uses_explicit_run_id_for_events(self):
        config = LoopEngineeringConfig()
        memory = MagicMock()
        kernel = LoopKernel(
            config=config,
            discovery_probe=MagicMock(),
            handoff_adapter=MagicMock(),
            evaluator=MagicMock(),
            memory=memory,
            scheduler=MagicMock(),
            run_id="le-fixed-run",
        )
        event = kernel._emit(LoopEventType.LOOP_COMPLETED, "test", 0)
        self.assertEqual(event.run_id, "le-fixed-run")
        self.assertEqual(memory.persist_event.call_args.args[0].run_id, "le-fixed-run")


if __name__ == "__main__":
    unittest.main()
