#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Project full lifecycle vertical-slice integration tests.

Only the agent transport is replaced by deterministic test doubles. The
WorkflowLoopController, TaskListManager, EvidenceStore, command guard, real
test subprocess, review bundle, ReviewService and CLI exit mapping remain real.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import facade
from dispatcher.goal_dispatcher import GoalDispatcher
from dispatcher.plugin_context import PluginContext
from plugins.project_lifecycle import ProjectLifecyclePlugin
from engineering.contracts import AgentCallResult


TEST_COMMAND = "python3 -m unittest discover -s tests"


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "--no-pager", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


class FakeAdapter:
    """Deterministic ClaudeCodeSubAgentAdapter test replacement."""

    calls = []
    mode = "success"
    request_counter = 0

    def __init__(self, *args, **kwargs):
        self.platform = "fake"

    @classmethod
    def reset(cls, mode="success"):
        cls.calls = []
        cls.mode = mode
        cls.request_counter = 0

    def invoke_agent(self, agent_type, task, context=None):
        type(self).request_counter += 1
        number = type(self).request_counter
        context = dict(context or {})
        type(self).calls.append(
            {
                "agent_type": agent_type,
                "task": task,
                "context": context,
                "number": number,
            }
        )
        root = Path(context.get("project_root") or context.get("project_root_path"))
        review_type = context.get("review_type")
        stage = context.get("stage")

        if review_type in ("spec", "standards"):
            return self._review_result(review_type, context, number)

        if stage == "requirements":
            return self._doc_result(
                root,
                "docs/PRD.md",
                """# PRD

## 功能列表

| 功能ID | 功能名称 | 功能描述 | 优先级 |
|--------|----------|----------|--------|
| F-001 | greet | greet a user | P0 |

## 验收标准

| 编号 | 描述 |
|------|------|
| AC-001 | greet returns a greeting |
""",
                "PRD 已校验并更新",
                number,
            )
        if stage == "architecture":
            return self._doc_result(
                root,
                "docs/ARCHITECTURE.md",
                """# Architecture

## 模块依赖

- app 依赖 helper
""",
                "架构已校验并更新",
                number,
            )
        if stage == "ui_design":
            payload = {
                "status": "not_applicable",
                "summary": "本任务只增加命令行函数，没有 UI 表面",
                "na_reason": "需求与架构均未定义页面、组件或用户交互",
                "artifacts": [],
            }
            return self._result(payload, number)
        if stage == "test_design":
            return self._doc_result(
                root,
                "docs/TEST_PLAN.md",
                """# Test Plan

- AC-001: execute the real unittest suite and verify greet output.
""",
                "测试计划已校验",
                number,
            )
        if stage == "task_breakdown":
            (root / "docs").mkdir(parents=True, exist_ok=True)
            task_doc = root / "docs" / "TASKS.md"
            task_doc.write_text("# Tasks\n\n- task-1 greet\n", encoding="utf-8")
            payload = {
                "status": "completed",
                "summary": "已拆成一个可执行票据",
                "artifacts": ["docs/TASKS.md"],
                "tasks": [
                    {
                        "task_id": "task-1",
                        "title": "implement greet",
                        "description": "implement greet in app.py and cover AC-001",
                        "assigned_agent": "solo-coder",
                        "priority": "high",
                        "requirement_ids": ["F-001"],
                        "acceptance_criteria": ["AC-001"],
                        "allowed_paths": ["app.py", "helper.py", "tests/test_app.py"],
                        "outputs": ["app.py", "tests/test_app.py"],
                    }
                ],
            }
            return self._result(payload, number)
        if stage == "development":
            if type(self).mode == "dev_questions" and not context.get("resume_answers_applied"):
                return self._result(
                    {
                        "status": "needs_info",
                        "summary": "需要明确问候语格式",
                        "questions": [
                            {
                                "question_id": "q1",
                                "question": "问候语是否使用 hello 前缀？",
                                "blocking": True,
                            }
                        ],
                    },
                    number,
                )
            (root / "tests").mkdir(parents=True, exist_ok=True)
            (root / "app.py").write_text(
                "from helper import greeting\n\n"
                "def greet(name):\n"
                "    return greeting(name)\n",
                encoding="utf-8",
            )
            (root / "helper.py").write_text(
                "def greeting(name):\n"
                "    return 'hello ' + name\n",
                encoding="utf-8",
            )
            if type(self).mode in ("test_failure", "fix_outside_write"):
                (root / "tests" / "test_app.py").write_text(
                    "import unittest\n\n"
                    "class TestGreet(unittest.TestCase):\n"
                    "    def test_greet(self):\n"
                    "        self.assertEqual('bad', 'expected')\n",
                    encoding="utf-8",
                )
            elif type(self).mode != "no_tests":
                (root / "tests" / "test_app.py").write_text(
                    "import unittest\n\n"
                    "from app import greet\n\n"
                    "# F-001 greeting coverage; AC-001 greet returns a greeting.\n"
                    "class TestGreet(unittest.TestCase):\n"
                    "    def test_greet(self):\n"
                    "        self.assertEqual(greet('Ada'), 'hello Ada')\n",
                    encoding="utf-8",
                )
            changed_paths = ["app.py", "helper.py", "tests/test_app.py"]
            if context.get("fix_attempt") and type(self).mode == "fix_outside_write":
                (root / "fix-outside.txt").write_text("bad fix\n", encoding="utf-8")
            if type(self).mode == "protected_write" and not context.get("resume_answers_applied"):
                (root / "user-protected.txt").write_text(
                    "agent overwrote user change\n", encoding="utf-8"
                )
                changed_paths.append("user-protected.txt")
            if type(self).mode in ("outside_write", "empty_allowed"):
                (root / "outside-allowed.txt").write_text("out of scope\n", encoding="utf-8")
                changed_paths.append("outside-allowed.txt")
            if context.get("fix_attempt") and type(self).mode == "fix_outside_write":
                changed_paths.append("fix-outside.txt")
            payload = {
                "status": "completed",
                "summary": "已实现 greet 与真实单元测试；未执行 commit",
                "changed_paths": changed_paths,
                "artifacts": changed_paths,
                "commit": None,
            }
            return self._result(payload, number)

        return {
            "success": False,
            "output": "",
            "error": f"unexpected stage: {stage}",
            "request_id": f"req-{number}",
            "status": "error",
        }

    def _doc_result(self, root, relative, content, summary, number):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        payload = {
            "status": "completed",
            "summary": summary,
            "artifacts": [relative],
            "artifact_path": relative,
        }
        return self._result(payload, number)

    def _review_result(self, review_type, context, number):
        findings = []
        if (
            (review_type == "spec" and type(self).mode == "p1")
            or (review_type == "standards" and type(self).mode == "p1_standards")
        ):
            findings.append(
                {
                    "finding_id": "spec-p1-1",
                    "severity": "P1",
                    "category": "missing_acceptance_criterion",
                    "title": "greet 验收未满足",
                    "description": "Spec 审查发现 greet 的边界行为缺少实现。",
                    "file": "app.py",
                    "line_start": 3,
                    "line_end": 5,
                    "suggested_fix": "补齐边界行为并增加测试。",
                    "confidence": "high",
                    "acceptance_criterion": "AC-001",
                    "task_id": "task-1",
                }
            )
        payload = {
            "schema_version": 1,
            "review_type": review_type,
            "bundle_id": context.get("bundle_id"),
            "status": "completed",
            "summary": f"{review_type} independent review completed",
            "findings": findings,
        }
        # ReviewService intentionally accepts only a bare JSON object or one
        # complete JSON fence; keep the review double on that production protocol.
        return {
            "success": True,
            "output": "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```",
            "error": "",
            "request_id": f"review-req-{number}",
            "timed_out": False,
            "status": "completed",
        }

    @staticmethod
    def _result(payload, number):
        return {
            "success": True,
            "output": "agent summary\n\n```json\n"
            + json.dumps(payload, ensure_ascii=False)
            + "\n```",
            "error": "",
            "request_id": f"req-{number}",
            "timed_out": False,
            "status": "completed",
        }


class TestLifecycleIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fusion_lifecycle_it_"))
        self.root = self.tmp / "project"
        self.root.mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tests" / ".gitkeep").write_text("", encoding="utf-8")
        (self.root / ".gitignore").write_text(".gnhf/\n__pycache__/\n", encoding="utf-8")
        (self.root / "README.md").write_text("seed\n", encoding="utf-8")
        self._git("init", "-q")
        self._git("config", "user.email", "lifecycle@example.com")
        self._git("config", "user.name", "Lifecycle Test")
        self._git("add", ".gitignore", "README.md", "tests/.gitkeep")
        self._git("commit", "-qm", "initial")
        self.base = _git(self.root, "rev-parse", "HEAD")
        FakeAdapter.reset()
        self._old_argv = sys.argv

    def tearDown(self):
        sys.argv = self._old_argv
        with contextlib.suppress(Exception):
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args):
        return _git(self.root, *args)

    def _write_review_docs(self):
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs" / "SPEC.md").write_text(
            "# Spec\n\nAC-001: greet returns a greeting.\n", encoding="utf-8"
        )
        (self.root / "docs" / "STANDARDS.md").write_text(
            "# Standards\n\nUse unittest and keep changes scoped.\n", encoding="utf-8"
        )
        self._git("add", "docs/SPEC.md", "docs/STANDARDS.md")
        self._git("commit", "-qm", "review docs")
        self.base = _git(self.root, "rev-parse", "HEAD")

    def _main(self, argv, cwd=None, extra=None):
        sys.argv = ["prog", "--no-hot-reload"] + argv
        stdout = io.StringIO()
        stderr = io.StringIO()
        original_dispatch = GoalDispatcher.dispatch
        extra = dict(extra or {})

        def dispatch_with_extra(dispatcher, args, ctx):
            ctx.extra.update(extra)
            return original_dispatch(dispatcher, args, ctx)

        with patch(
            "claude_code_subagent_adapter.ClaudeCodeSubAgentAdapter", FakeAdapter
        ):
            with patch.object(GoalDispatcher, "dispatch", dispatch_with_extra):
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = facade.main_compat()
        return code, stdout.getvalue() + stderr.getvalue()

    def _run_dirs(self):
        return sorted((self.root / ".gnhf" / "runs").glob("r-*"))

    def _records(self, run_dir):
        events = run_dir / "evidence" / "events.jsonl"
        return [json.loads(line) for line in events.read_text().splitlines() if line]

    def _diagnostics(self):
        parts = []
        for run_dir in self._run_dirs():
            result = run_dir / "workflow-result.json"
            if result.exists():
                data = json.loads(result.read_text())
                parts.append(json.dumps(data.get("final_gaps"), ensure_ascii=False, indent=2))
                for iteration in data.get("iterations", []):
                    for stage in iteration.get("stages", []):
                        if not stage.get("success") or stage.get("review_status") not in ("", "passed"):
                            parts.append(
                                "%s %s: %s %s"
                                % (
                                    stage.get("stage"),
                                    stage.get("review_status"),
                                    stage.get("summary"),
                                    stage.get("error"),
                                )
                            )
        return "\n".join(parts)

    def test_01_success_real_cli_run_id_and_no_commit(self):
        self._write_review_docs()
        task_file = self.root / "task.md"
        task_file.write_text("implement greet from task file\n", encoding="utf-8")
        self._git("add", "task.md")
        self._git("commit", "-qm", "task")
        self.base = _git(self.root, "rev-parse", "HEAD")

        code, output = self._main(
            [
                "--project-root",
                str(self.root),
                "--project-full-lifecycle",
                "--task-file",
                "task.md",
                "--spec-doc",
                "docs/SPEC.md",
                "--standards-doc",
                "docs/STANDARDS.md",
                "--auto-test-command",
                TEST_COMMAND,
                "--lifecycle-max-iterations",
                "2",
            ]
        )

        self.assertEqual(code, 0, output + self._diagnostics())
        self.assertEqual(_git(self.root, "rev-parse", "HEAD"), self.base)
        self.assertEqual(len(self._run_dirs()), 1)
        run_dir = self._run_dirs()[0]
        run_id = run_dir.name
        records = self._records(run_dir)
        self.assertTrue(records)
        self.assertTrue(all(item["run_id"] == run_id for item in records))
        verdict_files = list((run_dir / "evidence" / "review").glob("*/verdict.json"))
        self.assertTrue(verdict_files)
        verdicts = [json.loads(path.read_text()) for path in verdict_files]
        self.assertTrue(all(item["run_id"] == run_id for item in verdicts))
        self.assertTrue(any(item["overall_passed"] for item in verdicts))
        tasklists = list((self.root / ".gnhf" / "tasklists" / "lists").glob("*.json"))
        self.assertEqual(len(tasklists), 1)
        task_data = json.loads(tasklists[0].read_text())
        self.assertEqual(task_data["run_id"], run_id)
        self.assertEqual(task_data["tasks"][0]["run_id"], run_id)
        self.assertEqual(task_data["tasks"][0]["status"], "completed")
        self.assertTrue(task_data["tasks"][0]["evidence_refs"])
        self.assertIsNone(task_data["tasks"][0]["head_sha"] or None)
        self.assertIn("final_status", json.loads((run_dir / "workflow-result.json").read_text()))

        review_calls = [c for c in FakeAdapter.calls if c["context"].get("review_type")]
        self.assertEqual([c["context"]["review_type"] for c in review_calls], ["spec", "standards"])
        spec_ctx = review_calls[0]["context"]
        standards_ctx = review_calls[1]["context"]
        self.assertNotIn("standards_doc", spec_ctx)
        self.assertNotIn("spec_doc", standards_ctx)
        dev_calls = [c for c in FakeAdapter.calls if c["context"].get("stage") == "development"]
        self.assertEqual(len(dev_calls), 1)
        self.assertEqual(dev_calls[0]["context"]["run_id"], run_id)
        self.assertEqual(dev_calls[0]["context"]["task_id"], "task-1")
        self.assertIn("AC-001", dev_calls[0]["context"]["acceptance_criteria"])
        self.assertEqual(
            dev_calls[0]["context"]["allowed_paths"],
            ["app.py", "helper.py", "tests/test_app.py"],
        )
        self.assertTrue(dev_calls[0]["context"]["no_commit"])

    def test_01b_tasklist_file_is_imported_and_executed(self):
        self._write_review_docs()
        tasklist = {
            "schema_version": 2,
            "tasks": [
                {
                    "task_id": "imported-1",
                    "title": "imported greet",
                    "description": "execute the externally supplied ticket",
                    "status": "pending",
                    "acceptance_criteria": ["AC-001"],
                    "requirement_ids": ["F-001"],
                    "allowed_paths": ["app.py", "helper.py", "tests/test_app.py"],
                }
            ],
        }
        path = self.root / "tasklist.json"
        path.write_text(json.dumps(tasklist), encoding="utf-8")
        self._git("add", "tasklist.json")
        self._git("commit", "-qm", "tasklist")
        self.base = _git(self.root, "rev-parse", "HEAD")
        code, output = self._main(
            [
                "--project-root", str(self.root),
                "--project-full-lifecycle", "--task", "import tasklist",
                "--tasklist-file", "tasklist.json",
                "--spec-doc", "docs/SPEC.md",
                "--standards-doc", "docs/STANDARDS.md",
                "--auto-test-command", TEST_COMMAND,
                "--lifecycle-max-iterations", "1",
            ]
        )
        self.assertEqual(code, 0, output + self._diagnostics())
        dev_calls = [c for c in FakeAdapter.calls if c["context"].get("stage") == "development"]
        self.assertEqual(len(dev_calls), 1)
        self.assertEqual(dev_calls[0]["context"]["task_id"], "imported-1")

    def test_01c_gateway_failure_does_not_count_as_stage_success(self):
        def fail_requirements(adapter_self, agent_type, task, context=None):
            if (context or {}).get("stage") == "requirements":
                return {
                    "success": False,
                    "output": "",
                    "error": "transport unavailable",
                    "request_id": "failed-req",
                    "timed_out": False,
                    "status": "error",
                }
            return {
                "success": True, "output": "{}", "error": "",
                "request_id": "unexpected", "status": "completed",
            }

        with patch.object(FakeAdapter, "invoke_agent", fail_requirements):
            code, output = self._main(
                ["--project-root", str(self.root), "--project-full-lifecycle", "--task", "gateway down"]
            )
        self.assertEqual(code, 1, output)
        run_dir = self._run_dirs()[0]
        workflow = json.loads((run_dir / "workflow-result.json").read_text())
        executed = [
            stage["stage"]
            for iteration in workflow["iterations"]
            for stage in iteration["stages"]
        ]
        self.assertEqual(executed, ["requirements"])
        records = self._records(run_dir)
        self.assertTrue(
            any(
                r["status"] == "error"
                and r.get("metadata", {}).get("request_id") == "failed-req"
                for r in records
            )
        )

    def test_02_needs_info_stops_with_4_without_completion(self):
        FakeAdapter.reset("needs_info")
        original = FakeAdapter.invoke_agent

        def invoke_with_questions(adapter_self, agent_type, task, context=None):
            if (context or {}).get("stage") == "requirements":
                type(adapter_self).request_counter += 1
                return {
                    "success": True,
                    "output": "需要裁决\n```json\n"
                    + json.dumps(
                        {
                            "status": "needs_info",
                            "questions": ["鉴权失败返回 401 还是跳转？"],
                        },
                        ensure_ascii=False,
                    )
                    + "\n```",
                    "request_id": "req-question",
                    "status": "completed",
                }
            return original(adapter_self, agent_type, task, context)

        with patch.object(FakeAdapter, "invoke_agent", invoke_with_questions):
            code, output = self._main(
                [
                    "--project-root",
                    str(self.root),
                    "--project-full-lifecycle",
                    "--task",
                    "needs clarification",
                ]
            )
        self.assertEqual(code, 4, output)
        run_dir = self._run_dirs()[0]
        state = json.loads((run_dir / "state.json").read_text())["state"]
        self.assertEqual(state["status"], "waiting_for_user")
        self.assertNotEqual(state["status"], "completed")
        result = json.loads((run_dir / "workflow-result.json").read_text())
        self.assertEqual(result["final_status"], "waiting_for_user")
        self.assertEqual(result["exit_code"], 4)
        self.assertTrue(result["needs_info"])
        stages = [c["context"].get("stage") for c in FakeAdapter.calls]
        self.assertNotIn("development", stages)

    def test_03_test_failure_rolls_back_to_development_and_final_exit_1(self):
        self._write_review_docs()
        FakeAdapter.reset("test_failure")
        code, output = self._main(
            [
                "--project-root",
                str(self.root),
                "--project-full-lifecycle",
                "--task",
                "make failing test",
                "--spec-doc",
                "docs/SPEC.md",
                "--standards-doc",
                "docs/STANDARDS.md",
                "--auto-test-command",
                TEST_COMMAND,
                "--lifecycle-max-iterations",
                "2",
            ]
        )
        self.assertEqual(code, 1, output)
        run_dir = self._run_dirs()[0]
        result = json.loads((run_dir / "workflow-result.json").read_text())
        self.assertEqual(result["final_status"], "failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["total_iterations"], 2)
        self.assertEqual(result["iterations"][0]["rollback_to"], "development")
        self.assertEqual(result["iterations"][1]["stages"][0]["stage"], "development")
        test_records = [r for r in self._records(run_dir) if r["kind"] == "test"]
        self.assertGreaterEqual(len(test_records), 2)
        self.assertTrue(any(r["status"] == "failed" for r in test_records))
        self.assertFalse(any(r["kind"] == "review-spec" for r in self._records(run_dir)))

    def test_04_p1_on_either_axis_blocks_and_rolls_back(self):
        self._write_review_docs()
        FakeAdapter.reset("p1")
        code, output = self._main(
            [
                "--project-root",
                str(self.root),
                "--project-full-lifecycle",
                "--task",
                "p1 review",
                "--spec-doc",
                "docs/SPEC.md",
                "--standards-doc",
                "docs/STANDARDS.md",
                "--auto-test-command",
                TEST_COMMAND,
                "--lifecycle-max-iterations",
                "2",
            ]
        )
        self.assertEqual(code, 1, output)
        dev_calls = [c for c in FakeAdapter.calls if c["context"].get("stage") == "development"]
        self.assertGreaterEqual(len(dev_calls), 2, "P1 回退后必须再次真实调用开发 gateway")
        run_dir = self._run_dirs()[0]
        result = json.loads((run_dir / "workflow-result.json").read_text())
        self.assertEqual(result["total_iterations"], 2)
        verdict_files = list((run_dir / "evidence" / "review").glob("*/verdict.json"))
        verdict = json.loads(verdict_files[-1].read_text())
        self.assertFalse(verdict["overall_passed"])
        self.assertGreaterEqual(verdict["p1_count"], 1)
        self.assertEqual(verdict["axes"]["spec"]["status"], "failed")
        self.assertEqual(verdict["axes"]["standards"]["status"], "passed")
        result = json.loads((run_dir / "workflow-result.json").read_text())
        self.assertFalse(result["overall_success"])
        self.assertTrue(result["final_gaps"])

    def test_04b_standards_p1_also_blocks(self):
        self._write_review_docs()
        FakeAdapter.reset("p1_standards")
        code, output = self._main(
            [
                "--project-root", str(self.root),
                "--project-full-lifecycle", "--task", "standards p1",
                "--spec-doc", "docs/SPEC.md",
                "--standards-doc", "docs/STANDARDS.md",
                "--auto-test-command", TEST_COMMAND,
                "--lifecycle-max-iterations", "1",
            ]
        )
        self.assertEqual(code, 1, output)
        run_dir = self._run_dirs()[0]
        verdict = json.loads(
            list((run_dir / "evidence" / "review").glob("*/verdict.json"))[-1].read_text()
        )
        self.assertEqual(verdict["axes"]["spec"]["status"], "passed")
        self.assertEqual(verdict["axes"]["standards"]["status"], "failed")
        self.assertGreaterEqual(verdict["p1_count"], 1)

    def test_05_missing_spec_waits_4(self):
        # Do not create docs/SPEC.md; an absent explicit path means no spec input.
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs" / "STANDARDS.md").write_text("standards\n", encoding="utf-8")
        self._git("add", "docs/STANDARDS.md")
        self._git("commit", "-qm", "standards")
        code, output = self._main(
            [
                "--project-root",
                str(self.root),
                "--project-full-lifecycle",
                "--task",
                "missing spec",
                "--standards-doc",
                "docs/STANDARDS.md",
                "--auto-test-command",
                TEST_COMMAND,
            ]
        )
        self.assertEqual(code, 4, output)
        run_dir = self._run_dirs()[0]
        verdict_files = list((run_dir / "evidence" / "review").glob("*/verdict.json"))
        verdict = json.loads(verdict_files[-1].read_text())
        self.assertEqual(verdict["status"], "waiting_for_user")
        self.assertEqual(verdict["axes"]["spec"]["status"], "na_pending")
        result = json.loads((run_dir / "workflow-result.json").read_text())
        self.assertEqual(result["exit_code"], 4)

    def test_06_zero_tests_wait_4_without_approval(self):
        self._write_review_docs()
        FakeAdapter.reset("no_tests")
        code, output = self._main(
            [
                "--project-root",
                str(self.root),
                "--project-full-lifecycle",
                "--task",
                "no tests",
                "--spec-doc",
                "docs/SPEC.md",
                "--standards-doc",
                "docs/STANDARDS.md",
                "--auto-test-command",
                TEST_COMMAND,
            ]
        )
        self.assertEqual(code, 4, output)
        run_dir = self._run_dirs()[0]
        result = json.loads((run_dir / "workflow-result.json").read_text())
        self.assertEqual(result["final_status"], "waiting_for_user")
        self.assertEqual(result["exit_code"], 4)
        test_records = [r for r in self._records(run_dir) if r["kind"] == "test"]
        self.assertTrue(test_records)
        self.assertTrue(any(r["metadata"].get("total") == 0 for r in test_records))
        self.assertFalse(any(r["kind"].startswith("review-") for r in self._records(run_dir)))

    def test_06b_approve_no_tests_does_not_complete_unverified_task(self):
        self._write_review_docs()
        FakeAdapter.reset("no_tests")
        code, output = self._main(
            [
                "--project-root",
                str(self.root),
                "--project-full-lifecycle",
                "--task",
                "approved no tests",
                "--spec-doc",
                "docs/SPEC.md",
                "--standards-doc",
                "docs/STANDARDS.md",
                "--auto-test-command",
                TEST_COMMAND,
                "--approve-no-tests",
                "明确批准此文档型纵切片暂无自动化测试",
                "--lifecycle-max-iterations",
                "1",
            ]
        )
        self.assertIn(code, (1, 4), output)
        task = self._only_task()
        self.assertNotEqual(task["status"], "completed")
        run_dir = self._run_dirs()[0]
        self.assertFalse(list((run_dir / "evidence" / "review").glob("*/verdict.json")))
        self.assertTrue(
            any(
                r["task_id"] == "task-1" and r["kind"] == "test"
                for r in self._records(run_dir)
            )
        )

    def test_06c_all_skipped_run_level_tests_do_not_pass(self):
        from engineering.lifecycle import LifecycleStageExecutor

        class DummyStore:
            def record_test(self, *args, **kwargs):
                from engineering.contracts import EvidenceRecord

                return EvidenceRecord(
                    run_id="r-1", status=kwargs.get("status", "error"),
                    evidence_id="ev-000001", error_type=kwargs.get("error_type", ""),
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executor = LifecycleStageExecutor(
                gateway=object(), task_manager=object(), evidence_store=DummyStore(),
                run_id="r-1", run_dir=root / "run", project_root=root,
                test_command="unused",
            )
            executed = type("Exec", (), {
                "started": True, "returncode": 0,
                "stdout": "Ran 4 tests\n\nOK (skipped=4)", "stderr": "",
                "waiting_for_user": False, "error_message": "", "confirmation": None,
            })()
            guard = type("Guard", (), {
                "authorize_execution": lambda *a, **kw: type("C", (), {
                    "decision": type("D", (), {"value": "auto"})(),
                    "reason": "", "to_audit_dict": lambda self: {},
                })(),
                "run_authorized": lambda *a, **kw: executed,
            })()
            executor.command_authorizer = guard
            result = executor._execute_tests(1, {})
            self.assertFalse(result.success)
            self.assertEqual(result.status, "unverifiable")
            self.assertEqual(result.artifacts["passed"], 0)
            self.assertEqual(result.artifacts["skipped"], 4)
            self.assertEqual(result.artifacts["total"], 4)

    def test_07_dirty_git_preflight_returns_2_before_run(self):
        (self.root / "user-change.txt").write_text("do not touch\n", encoding="utf-8")
        code, output = self._main(
            ["--project-root", str(self.root), "--project-full-lifecycle", "--task", "dirty"]
        )
        self.assertEqual(code, 2, output)
        self.assertEqual(self._run_dirs(), [])
        self.assertTrue((self.root / "user-change.txt").exists())

    def test_07b_non_git_preflight_rejected_by_default(self):
        import shutil as _shutil

        non_git = self.tmp / "non-git"
        _shutil.copytree(self.root, non_git, ignore=_shutil.ignore_patterns(".git"))
        sys.argv = [
            "prog", "--no-hot-reload", "--project-root", str(non_git),
            "--project-full-lifecycle", "--task", "non git",
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            code = facade.main_compat()
        self.assertEqual(code, 2)
        self.assertFalse((non_git / ".gnhf" / "runs").exists())

    def test_10_protected_baseline_write_waits_and_does_not_complete(self):
        self._write_review_docs()
        protected = self.root / "user-protected.txt"
        protected.write_text("original user work\n", encoding="utf-8")
        FakeAdapter.reset("protected_write")
        code, output = self._main(
            [
                "--project-root", str(self.root),
                "--project-full-lifecycle", "--task", "protect user changes",
                "--allow-dirty",
                "--spec-doc", "docs/SPEC.md",
                "--standards-doc", "docs/STANDARDS.md",
                "--auto-test-command", TEST_COMMAND,
            ]
        )
        self.assertEqual(code, 4, output + self._diagnostics())
        self.assertIn("agent overwrote user change", protected.read_text())
        run_dir = self._run_dirs()[0]
        run_id = run_dir.name
        state = json.loads((run_dir / "state.json").read_text())["state"]
        self.assertEqual(state["status"], "waiting_for_user")
        self.assertEqual(state["workflow_stage"], "development")
        self.assertEqual(state["current_task_id"], "task-1")
        task = self._only_task()
        self.assertNotEqual(task["status"], "completed")
        self.assertTrue(any("protected" in str(item).lower() for item in task["needs_info"]))
        result = json.loads((run_dir / "workflow-result.json").read_text())
        self.assertEqual(result["exit_code"], 4)
        self.assertEqual(result["iterations"][0]["rollback_to"], None)
        records = self._records(run_dir)
        self.assertTrue(any(r["kind"] == "path-ownership" and r["status"] == "needs_info" for r in records))
        baseline = json.loads((run_dir / "preflight_baseline.json").read_text())
        self.assertIn("user-protected.txt", baseline["protected_paths"])

        # The user restores the protected file and explicitly approves the
        # ownership resolution; WAITING_FOR_USER -> PENDING must preserve that
        # approval reference and allow the same run to claim the task again.
        protected.write_text("original user work\n", encoding="utf-8")
        (run_dir / "answers.json").write_text(
            json.dumps(
                {"task_id": "task-1", "answers": {"path-ownership-task-1": "已恢复用户文件并确认归属"}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        from autonomous.smart_confirmation import command_fingerprint

        ownership_approval = {
            "decision": "approved",
            "approved_by": "integration-test-user",
            "run_id": run_id,
            "task_id": "task-1",
            "action": "path-ownership-task-1",
        }
        task_test_approval = {
            "decision": "approved",
            "approved_by": "integration-test-user",
            "command_sha256": command_fingerprint(TEST_COMMAND),
            "run_id": run_id,
            "task_id": "task-1",
            "cwd": str(self.root.resolve()),
            "purpose": "",
        }
        run_test_approval = dict(task_test_approval, task_id="")
        (run_dir / "approvals.json").write_text(
            json.dumps({"approvals": [ownership_approval, task_test_approval, run_test_approval]}),
            encoding="utf-8",
        )
        resume_code, resume_output = self._main(
            [
                "--project-root", str(self.root),
                "--project-full-lifecycle", "--task", "protect user changes",
                "--allow-dirty",
                "--spec-doc", "docs/SPEC.md",
                "--standards-doc", "docs/STANDARDS.md",
                "--auto-test-command", TEST_COMMAND,
            ],
            extra={"resume_run_id": run_id},
        )
        self.assertEqual(resume_code, 0, resume_output + self._diagnostics())
        self.assertEqual(self._only_task()["status"], "completed")
        resumed = json.loads((run_dir / "workflow-result.json").read_text())
        self.assertEqual(resumed["iterations"][0]["stages"][0]["stage"], "development")

    def test_11_outside_allowed_write_is_rejected(self):
        self._write_review_docs()
        FakeAdapter.reset("outside_write")
        code, output = self._main(
            [
                "--project-root", str(self.root),
                "--project-full-lifecycle", "--task", "reject outside write",
                "--spec-doc", "docs/SPEC.md",
                "--standards-doc", "docs/STANDARDS.md",
                "--auto-test-command", TEST_COMMAND,
            ]
        )
        self.assertIn(code, (1, 4), output)
        task = self._only_task()
        self.assertNotEqual(task["status"], "completed")
        run_dir = self._run_dirs()[0]
        records = self._records(run_dir)
        ownership = [r for r in records if r["kind"] == "path-ownership"]
        self.assertTrue(ownership)
        self.assertIn("outside-allowed.txt", json.dumps(ownership[-1]["metadata"]))
        self.assertIn("outside-allowed.txt", task.get("changed_paths", []))

    def test_11c_git_fix_outside_write_preserves_worktree_and_blocks(self):
        self._write_review_docs()
        FakeAdapter.reset("fix_outside_write")
        code, output = self._main(
            [
                "--project-root", str(self.root),
                "--project-full-lifecycle", "--task", "git fix ownership",
                "--spec-doc", "docs/SPEC.md",
                "--standards-doc", "docs/STANDARDS.md",
                "--auto-test-command", TEST_COMMAND,
                "--max-fix-attempts", "2",
            ]
        )
        self.assertIn(code, (1, 4), output + self._diagnostics())
        task = self._only_task()
        self.assertNotEqual(task["status"], "completed")
        self.assertTrue((self.root / "fix-outside.txt").exists())
        ownership = [r for r in self._records(self._run_dirs()[0]) if r["kind"] == "path-ownership"]
        self.assertTrue(any("fix-outside.txt" in json.dumps(r["metadata"]) for r in ownership))

    def test_11b_empty_allowed_registers_new_non_protected_ownership(self):
        self._write_review_docs()
        FakeAdapter.reset("empty_allowed")
        original = FakeAdapter.invoke_agent

        def clear_allowed(adapter_self, agent_type, task, context=None):
            if (context or {}).get("stage") == "task_breakdown":
                # The fake task is constructed inside original; clear the
                # whitelist in the returned JSON before it is imported.
                result = original(adapter_self, agent_type, task, context)
                output = result["output"]
                payload = json.loads(output.split("```json\n", 1)[1].rsplit("\n```", 1)[0])
                payload["tasks"][0]["allowed_paths"] = []
                return FakeAdapter._result(payload, result.get("request_id", "x"))
            return original(adapter_self, agent_type, task, context)

        with patch.object(FakeAdapter, "invoke_agent", clear_allowed):
            code, output = self._main(
                [
                    "--project-root", str(self.root),
                    "--project-full-lifecycle", "--task", "legacy ownership",
                    "--spec-doc", "docs/SPEC.md",
                    "--standards-doc", "docs/STANDARDS.md",
                    "--auto-test-command", TEST_COMMAND,
                    "--lifecycle-max-iterations", "1",
                ]
            )
        self.assertEqual(code, 0, output + self._diagnostics())
        task = self._only_task()
        self.assertEqual(task["status"], "completed")
        self.assertIn("outside-allowed.txt", task["changed_paths"])
        ownership = [r for r in self._records(self._run_dirs()[0]) if r["kind"] == "path-ownership"]
        self.assertTrue(ownership[-1]["metadata"]["allowed_paths"] == [])
        self.assertIn("outside-allowed.txt", ownership[-1]["metadata"]["changed_paths"])

    def test_12_answers_resume_same_run_at_development(self):
        self._write_review_docs()
        FakeAdapter.reset("dev_questions")
        argv = [
            "--project-root", str(self.root),
            "--project-full-lifecycle", "--task", "answer resume",
            "--spec-doc", "docs/SPEC.md",
            "--standards-doc", "docs/STANDARDS.md",
            "--auto-test-command", TEST_COMMAND,
        ]
        first_code, first_output = self._main(argv)
        self.assertEqual(first_code, 4, first_output)
        first_run = self._run_dirs()[0]
        run_id = first_run.name
        self.assertEqual(self._only_task()["status"], "needs_info")
        answers = {
            "task_id": "task-1",
            "answers": {"q1": "使用 hello 前缀"},
        }
        (first_run / "answers.json").write_text(json.dumps(answers, ensure_ascii=False), encoding="utf-8")
        from autonomous.smart_confirmation import command_fingerprint

        task = self._only_task()
        (first_run / "approvals.json").write_text(
            json.dumps({"approvals": [
                {
                    "decision": "approved", "approved_by": "integration-test-user",
                    "command_sha256": command_fingerprint(TEST_COMMAND),
                    "run_id": run_id, "task_id": task["task_id"],
                    "cwd": str(self.root.resolve()), "purpose": "",
                },
                {
                    "decision": "approved", "approved_by": "integration-test-user",
                    "command_sha256": command_fingerprint(TEST_COMMAND),
                    "run_id": run_id, "task_id": "",
                    "cwd": str(self.root.resolve()), "purpose": "",
                },
            ]}),
            encoding="utf-8",
        )

        FakeAdapter.reset("success")
        # 不传 --task：恢复目标必须从持久化 RunState 读取；同时验证真实
        # CLI 的 --lifecycle-resume 不会误触发 autonomous 互斥。
        resume_argv = [
            "--project-root", str(self.root),
            "--project-full-lifecycle", "--lifecycle-resume", run_id,
            "--spec-doc", "docs/SPEC.md",
            "--standards-doc", "docs/STANDARDS.md",
            "--auto-test-command", TEST_COMMAND,
        ]
        second_code, second_output = self._main(resume_argv)
        self.assertEqual(second_code, 0, second_output + self._diagnostics())
        self.assertEqual(len(self._run_dirs()), 1)
        self.assertEqual(self._run_dirs()[0].name, run_id)
        planning = [
            c for c in FakeAdapter.calls
            if c["context"].get("stage") in ("requirements", "architecture", "ui_design", "test_design", "task_breakdown")
        ]
        self.assertEqual(planning, [])
        dev_calls = [c for c in FakeAdapter.calls if c["context"].get("stage") == "development"]
        self.assertEqual(len(dev_calls), 1)
        self.assertTrue(dev_calls[0]["context"].get("resume_answers_applied"))
        task = self._only_task()
        self.assertEqual(task["status"], "completed")
        self.assertIn("使用 hello 前缀", task["notes"])
        state = json.loads((first_run / "state.json").read_text())["state"]
        self.assertEqual(state["workflow_stage"], "doc_code_review")
        self.assertEqual(state["status"], "completed")
        self.assertEqual(list(first_run.glob("answers.applied-*.json")) and 1, 1)
        result = json.loads((first_run / "workflow-result.json").read_text())
        self.assertEqual(result["iterations"][0]["stages"][0]["stage"], "development")
        answer_evidence = [r for r in self._records(first_run) if r["kind"] == "user-answers"]
        self.assertTrue(answer_evidence)

    def test_13_command_approval_resumes_at_test_verification(self):
        self._write_review_docs()
        # Use a real test executable outside the automatic argv whitelist so
        # authorize_execution returns ASK and no test process starts initially.
        script = self.root / "run_real_tests.py"
        script.write_text(
            "import unittest\n"
            "suite=unittest.defaultTestLoader.discover('tests')\n"
            "result=unittest.TextTestRunner(verbosity=1).run(suite)\n"
            "raise SystemExit(0 if result.wasSuccessful() else 1)\n",
            encoding="utf-8",
        )
        self._git("add", "run_real_tests.py")
        self._git("commit", "-qm", "approval test runner")
        command = "python3 run_real_tests.py"
        from autonomous.smart_confirmation import SmartConfirmation, command_fingerprint

        guard = SmartConfirmation()
        confirmation = guard.authorize_execution(
            command,
            purpose="lifecycle-final-test",
            run_id="pending",
            cwd=str(self.root),
        )
        self.assertEqual(getattr(confirmation.decision, "value", confirmation.decision), "ask")

        # First run reaches stage 7 and waits before starting the process.
        argv = [
            "--project-root", str(self.root),
            "--project-full-lifecycle", "--task", "approval resume",
            "--spec-doc", "docs/SPEC.md",
            "--standards-doc", "docs/STANDARDS.md",
            "--auto-test-command", command,
        ]
        first_code, first_output = self._main(argv)
        self.assertEqual(first_code, 4, first_output)
        run_dir = self._run_dirs()[0]
        run_id = run_dir.name
        state = json.loads((run_dir / "state.json").read_text())["state"]
        self.assertEqual(state["workflow_stage"], "development")
        waiting_task = self._only_task()
        approval = {
            "decision": "approved",
            "approved_by": "integration-test-user",
            "command_sha256": command_fingerprint(command),
            "run_id": run_id,
            "task_id": waiting_task["task_id"],
            "cwd": str(self.root.resolve()),
            "purpose": "",
        }
        run_approval = dict(approval)
        run_approval["task_id"] = ""
        (run_dir / "approvals.json").write_text(
            json.dumps({"approvals": [approval, run_approval]}), encoding="utf-8"
        )

        second_code, second_output = self._main(argv, extra={"resume_run_id": run_id})
        self.assertEqual(second_code, 0, second_output + self._diagnostics())
        result = json.loads((run_dir / "workflow-result.json").read_text())
        self.assertEqual(result["iterations"][0]["stages"][0]["stage"], "development")
        test_records = [r for r in self._records(run_dir) if r["kind"] == "test"]
        self.assertTrue(any(r["returncode"] == 0 for r in test_records))
        self.assertEqual(list(run_dir.glob("approvals.applied-*.json")) and 1, 1)

    def _only_task(self):
        files = list((self.root / ".gnhf" / "tasklists" / "lists").glob("*.json"))
        self.assertEqual(len(files), 1)
        data = json.loads(files[0].read_text())
        self.assertEqual(len(data["tasks"]), 1)
        return data["tasks"][0]

    def test_08_plugin_metadata_and_dry_run_do_not_complete(self):
        plugin = ProjectLifecyclePlugin()
        self.assertEqual(plugin.name, "project-full-lifecycle")
        self.assertEqual(plugin.priority, 6)
        self.assertFalse(plugin.requires_task)
        self.assertTrue(plugin.matches(type("A", (), {"project_full_lifecycle": True})()))
        self.assertFalse(plugin.matches(type("A", (), {"project_full_lifecycle": False})()))
        for name in (
            "goal-cancel",
            "goal-graph",
            "goal-resume",
            "multi-goal",
            "loop",
            "loop-engineering",
            "autonomous",
        ):
            self.assertIn(name, plugin.mutex_with)

        ctx = PluginContext(project_root=self.root, log=lambda *_: None, dry_run=True)
        args = type(
            "A",
            (),
            {"project_full_lifecycle": True, "task": "dry run", "task_file": None},
        )()
        self.assertTrue(plugin.execute(args, ctx))
        self.assertEqual(ctx.extra["exit_code"], 0)
        self.assertEqual(ctx.extra["final_status"], "dry_run")
        self.assertFalse((self.root / ".gnhf" / "runs").exists())

    def test_08b_standalone_workflow_cli_uses_real_lifecycle_and_project_root(self):
        self._write_review_docs()
        import run_workflow_loop

        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        old_cwd = Path.cwd()
        sys.argv = [
            "run_workflow_loop.py",
            "--project-root",
            "../project",
            "--task",
            "standalone cli",
            "--spec-doc",
            "docs/SPEC.md",
            "--standards-doc",
            "docs/STANDARDS.md",
            "--test-command",
            TEST_COMMAND,
            "--max-iterations",
            "1",
        ]
        try:
            os.chdir(elsewhere)
            with patch(
                "claude_code_subagent_adapter.ClaudeCodeSubAgentAdapter", FakeAdapter
            ):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    code = run_workflow_loop.main()
        finally:
            os.chdir(old_cwd)
        self.assertEqual(code, 0, self._diagnostics())
        self.assertEqual(len(self._run_dirs()), 1)
        dev_contexts = [
            call["context"] for call in FakeAdapter.calls
            if call["context"].get("stage") == "development"
        ]
        self.assertTrue(dev_contexts)
        self.assertEqual(Path(dev_contexts[0]["project_root"]), self.root.resolve())
        self.assertTrue(Path(dev_contexts[0]["project_root"]).is_dir())

    def test_09_gateway_preserves_fields_and_parses_trailing_questions(self):
        from engineering.gateway import ClaudeCodeGateway

        class Adapter:
            def invoke_agent(self, agent_type, task, context):
                return {
                    "success": True,
                    "output": "需确认\n```json\n"
                    + json.dumps(
                        {"status": "needs_info", "questions": [{"question": "q1"}]},
                        ensure_ascii=False,
                    )
                    + "\n```",
                    "error": "",
                    "request_id": "req-1",
                    "timed_out": False,
                    "status": "completed",
                }

        result = ClaudeCodeGateway(self.root, adapter=Adapter()).invoke(
            "product-manager", "task", {"run_id": "r-1"}
        )
        self.assertIsInstance(result, AgentCallResult)
        self.assertTrue(result.success)
        self.assertEqual(result.request_id, "req-1")
        self.assertEqual(result.status, "needs_info")
        self.assertEqual(result.questions, ["q1"])
        self.assertIn("需确认", result.output)


class StageResultStub:
    def __init__(self, success, error="", evidence_ids=None, needs_info=None, status="failed"):
        self.success = success
        self.error = error
        self.summary = error
        self.evidence_ids = list(evidence_ids or [])
        self.needs_info = list(needs_info or [])
        self.status = status
        self.artifacts = {}


class TestReviewBlockers(unittest.TestCase):
    def test_all_skipped_unittest_is_not_passed(self):
        from engineering.lifecycle import parse_test_output

        output = (
            "Ran 4 tests in 0.01s\n\nOK (skipped=4)\n"
        )
        self.assertEqual(parse_test_output(output), (0, 0, 4, 4))
        passed, failed, skipped, total = parse_test_output(output)
        self.assertFalse(passed > 0 and total == passed + failed + skipped)
        self.assertFalse(failed == 0 and passed > 0 and total > 0)

    def test_partial_skipped_balances_total(self):
        from engineering.lifecycle import parse_test_output

        self.assertEqual(
            parse_test_output("Ran 5 tests ... OK (skipped=2)"),
            (3, 0, 2, 5),
        )

    def test_strict_completion_evidence_rejects_forged_and_wrong_attempt(self):
        from engineering.evidence import EvidenceStore
        from engineering.lifecycle import StrictCompletionEvidenceVerifier

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            store = EvidenceStore(run_dir, "r-evidence")
            record = store.record_test(
                "passed",
                task_id="task-1",
                attempt_id="att-1",
                returncode=0,
                metadata={"passed": 1, "failed": 0, "skipped": 0, "total": 1},
            )
            verifier = StrictCompletionEvidenceVerifier(store, "r-evidence")
            verifier.verify("task-1", "att-1", [record.evidence_id])
            with self.assertRaises(ValueError):
                verifier.verify("task-1", "att-1", ["ev-forged"])
            with self.assertRaises(ValueError):
                verifier.verify("task-1", "att-2", [record.evidence_id])
            failed = store.record_test(
                "failed",
                task_id="task-1",
                attempt_id="att-1",
                returncode=1,
                metadata={"passed": 0, "failed": 1, "total": 1},
            )
            with self.assertRaises(ValueError):
                verifier.verify("task-1", "att-1", [failed.evidence_id])

    def test_answers_are_question_bound_and_consumed_immediately(self):
        from engineering.evidence import EvidenceStore
        from plugins.project_lifecycle import ProjectLifecyclePlugin
        from task_list_manager import TaskList, TaskListManager, TaskStatus

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            run_dir.mkdir()
            manager = TaskListManager(str(root / "lists"))
            tasklist = TaskList(tasklist_id="tl-1", run_id="r-1")
            manager.save_tasklist(tasklist)
            manager.import_items(
                "tl-1",
                [{
                    "task_id": "task-1", "title": "t",
                    "acceptance_criteria": ["AC-1"], "requirement_ids": ["REQ-1"],
                }],
            )
            manager.transition_task("tl-1", "task-1", TaskStatus.IN_PROGRESS)
            manager.transition_task(
                "tl-1", "task-1", TaskStatus.NEEDS_INFO,
                question="问题一？", needs_info=[
                    {"question_id": "q1", "question": "问题一？", "blocking": True},
                    {"question_id": "q2", "question": "问题二？", "blocking": True},
                ],
            )
            answers = {"task_id": "task-1", "answers": {"q1": "答案一"}}
            answer_path = run_dir / "answers.json"
            answer_path.write_text(json.dumps(answers), encoding="utf-8")
            store = EvidenceStore(run_dir, "r-1")

            class State:
                current_task_id = "task-1"

            applied = ProjectLifecyclePlugin._apply_resume_answers(
                run_dir=run_dir,
                run_id="r-1",
                store=store,
                task_manager=manager,
                tasklist_id="tl-1",
                run_state=type("RS", (), {"state": State()})(),
            )
            self.assertEqual(applied, 0)  # partial answer remains NEEDS_INFO
            self.assertFalse(answer_path.exists())
            self.assertTrue(list(run_dir.glob("answers.applied-*.json")))
            task = manager.load_tasklist("tl-1").tasks[0]
            self.assertEqual(task.status, TaskStatus.NEEDS_INFO)
            self.assertEqual(task.needs_info[0]["answer"], "答案一")
            self.assertNotIn("answer", task.needs_info[1])
            # Re-applying the same consumed file must not answer q2 or replay q1.
            self.assertEqual(
                ProjectLifecyclePlugin._apply_resume_answers(
                    run_dir=run_dir, run_id="r-1", store=store,
                    task_manager=manager, tasklist_id="tl-1",
                    run_state=type("RS", (), {"state": State()})(),
                ),
                0,
            )

    def test_waiting_requires_real_approval_not_answers_alone(self):
        from engineering.evidence import EvidenceStore
        from plugins.project_lifecycle import ProjectLifecyclePlugin
        from task_list_manager import TaskList, TaskListManager, TaskStatus

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            run_dir.mkdir()
            manager = TaskListManager(str(root / "lists"))
            manager.save_tasklist(TaskList(tasklist_id="tl-1", run_id="r-1"))
            manager.import_items(
                "tl-1",
                [{
                    "task_id": "task-1", "title": "t",
                    "acceptance_criteria": ["AC-1"], "requirement_ids": ["REQ-1"],
                }],
            )
            manager.transition_task("tl-1", "task-1", TaskStatus.IN_PROGRESS)
            manager.transition_task(
                "tl-1", "task-1", TaskStatus.WAITING_FOR_USER,
                waiting_reason="protected path",
                needs_info=[{"question_id": "ownership", "question": "允许修改？"}],
            )
            answer_path = run_dir / "answers.json"
            answer_path.write_text(
                json.dumps({"task_id": "task-1", "answers": {"ownership": "同意"}}),
                encoding="utf-8",
            )
            with self.assertRaises(PermissionError):
                ProjectLifecyclePlugin._apply_resume_answers(
                    run_dir=run_dir,
                    run_id="r-1",
                    store=EvidenceStore(run_dir, "r-1"),
                    task_manager=manager,
                    tasklist_id="tl-1",
                    run_state=type("RS", (), {"state": type("S", (), {"current_task_id": "task-1"})()})(),
                    approval_records=[],
                )
            task = manager.load_tasklist("tl-1").tasks[0]
            self.assertEqual(task.status, TaskStatus.WAITING_FOR_USER)
            self.assertTrue(answer_path.exists())

    def test_fix_attempts_bounded_and_task_remains_incomplete(self):
        from engineering.evidence import EvidenceStore
        from engineering.lifecycle import LifecycleStageExecutor
        from task_list_manager import TaskList, TaskListManager

        class Gateway:
            def __init__(self):
                self.fix_calls = 0

            def invoke(self, agent_type, task, context):
                if context.get("fix_attempt"):
                    self.fix_calls += 1
                from engineering.contracts import AgentCallResult

                return AgentCallResult(
                    success=True,
                    output=json.dumps({
                        "status": "completed",
                        "summary": "implementation/fix done",
                        "changed_paths": ["app.py"],
                        "artifacts": ["app.py"],
                    }),
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = TaskListManager(str(root / "lists"))
            manager.save_tasklist(TaskList(tasklist_id="tl-1", run_id="r-1"))
            manager.import_items("tl-1", [{
                "task_id": "task-1", "title": "t",
                "acceptance_criteria": ["AC-1"], "requirement_ids": ["REQ-1"],
                "allowed_paths": ["app.py"],
            }])
            store = EvidenceStore(root / "run", "r-1")
            gateway = Gateway()
            executor = LifecycleStageExecutor(
                gateway=gateway, task_manager=manager, evidence_store=store,
                run_id="r-1", run_dir=root / "run", project_root=root,
                tasklist_id="tl-1",
                test_command="python3 -m unittest discover -s tests",
                max_fix_attempts=2,
            )
            executor._prepare_tasklist = lambda: None
            executor._ensure_task_requirement_ids = lambda: None
            executor._ownership_snapshot = lambda: ({}, "")
            executor._check_task_ownership = lambda *a: (
                ["app.py"], "", "", {"mode": "test"}
            )
            executor._record_ownership = lambda *a: "ev-ownership"
            executor._task_verify = lambda iteration, claim, **kwargs: StageResultStub(
                success=False, error="real tests failed", evidence_ids=[]
            )
            result = executor._execute_development(1, {})
            self.assertFalse(result.success)
            self.assertEqual(gateway.fix_calls, 2)
            task = manager.load_tasklist("tl-1").tasks[0]
            self.assertNotEqual(task.status.value, "completed")

    def test_fix_outside_write_is_rechecked_in_non_git(self):
        from engineering.evidence import EvidenceStore
        from engineering.lifecycle import LifecycleStageExecutor
        from task_list_manager import TaskList, TaskListManager

        class FixGateway:
            def __init__(self, root):
                self.root = root
                self.fix_calls = 0

            def invoke(self, agent_type, task, context):
                from engineering.contracts import AgentCallResult

                changed = ["app.py"]
                if context.get("fix_attempt"):
                    self.fix_calls += 1
                    (self.root / "fix-outside.txt").write_text("bad fix\n", encoding="utf-8")
                    changed.append("fix-outside.txt")
                return AgentCallResult(
                    success=True,
                    output=json.dumps({
                        "status": "completed", "summary": "done",
                        "changed_paths": changed, "artifacts": changed,
                    }),
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = TaskListManager(str(root / "lists"))
            manager.save_tasklist(TaskList(tasklist_id="tl-1", run_id="r-1"))
            manager.import_items("tl-1", [{
                "task_id": "task-1", "title": "t",
                "acceptance_criteria": ["AC-1"], "requirement_ids": ["REQ-1"],
                "allowed_paths": ["app.py"],
            }])
            gateway = FixGateway(root)
            executor = LifecycleStageExecutor(
                gateway=gateway, task_manager=manager,
                evidence_store=EvidenceStore(root / "run", "r-1"),
                run_id="r-1", run_dir=root / "run", project_root=root,
                tasklist_id="tl-1", allow_non_git=True, max_fix_attempts=2,
            )
            executor._prepare_tasklist = lambda: None
            executor._ensure_task_requirement_ids = lambda: None
            executor._record_ownership = lambda *a: "ev-ownership"
            calls = []

            def verify(iteration, claim, **kwargs):
                calls.append(1)
                return StageResultStub(success=len(calls) > 1, error="failed")

            executor._task_verify = verify
            result = executor._execute_development(1, {})
            self.assertFalse(result.success)
            self.assertEqual(gateway.fix_calls, 1)
            self.assertIn("fix-outside.txt", result.summary + result.error)
            task = manager.load_tasklist("tl-1").tasks[0]
            self.assertNotEqual(task.status.value, "completed")
            self.assertTrue((root / "fix-outside.txt").exists())

    def test_lease_heartbeat_stops_after_renew_failure(self):
        from engineering.lifecycle import LeaseHeartbeat

        class Manager:
            def __init__(self):
                self.renewed = 0

            def renew_lease(self, *args, **kwargs):
                self.renewed += 1
                raise RuntimeError("lease lost")

        manager = Manager()
        stopped = []
        heartbeat = LeaseHeartbeat(
            manager, "tl-1", "task-1", "token", "att-1",
            lease_seconds=1, interval_sec=0.01,
            on_lost=lambda exc: stopped.append(str(exc)),
        )
        heartbeat.start()
        deadline = time.time() + 1
        while not stopped and time.time() < deadline:
            time.sleep(0.01)
        heartbeat.stop()
        self.assertTrue(stopped)
        self.assertGreaterEqual(manager.renewed, 1)

    def test_invalid_resume_run_id_rejected_before_path_access(self):
        from engineering.contracts import safe_component
        from plugins.project_lifecycle import ProjectLifecyclePlugin
        from dispatcher.plugin_context import PluginContext

        for value in ("../outside", "/tmp/evil", "a/b", ".."):
            with self.assertRaises(ValueError):
                safe_component(value)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin = ProjectLifecyclePlugin()
            args = type("A", (), {
                "task": "x", "task_file": None, "project_full_lifecycle": True,
                "resume_run_id": "../outside", "auto_resume": "",
            })()
            ctx = PluginContext(project_root=root, log=lambda *a: None)
            self.assertFalse(plugin.execute(args, ctx))
            self.assertEqual(ctx.extra["exit_code"], 2)
            self.assertFalse((root / "outside").exists())
            self.assertFalse((root / ".gnhf").exists())

    def test_synthetic_requirement_id_is_rejected_not_backfilled(self):
        from engineering.lifecycle import LifecycleStageExecutor

        executor = object.__new__(LifecycleStageExecutor)
        tasks = executor._validate_new_tasks([{
            "task_id": "task-1",
            "acceptance_criteria": ["AC-1"],
            "allowed_paths": ["app.py"],
            "requirement_ids": [],
        }])
        self.assertEqual(tasks[0]["requirement_ids"], [])
        with self.assertRaises(ValueError):
            executor._validate_new_tasks([{
                "task_id": "task-1",
                "acceptance_criteria": ["AC-1"],
                "allowed_paths": ["app.py"],
                "requirement_ids": ["REQ:task-1:AC1"],
            }])

    def test_unknown_resume_dirty_path_blocks_even_with_current_task(self):
        from plugins.project_lifecycle import ProjectLifecyclePlugin

        class Git:
            def changed_paths_since(self, baseline):
                return type("R", (), {
                    "success": True,
                    "metadata": {"changed_paths": ["unrelated-new.txt", "app.py"]},
                })()

        class Tasks:
            def load_tasklist(self, _):
                return type("TL", (), {"tasks": [type("T", (), {
                    "task_id": "task-1", "changed_paths": ["app.py"], "outputs": [],
                })]})()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unknown = ProjectLifecyclePlugin._unknown_resume_paths(
                git_driver=Git(), baseline={"git_available": True, "protected_paths": []},
                task_manager=Tasks(), tasklist_id="tl-1",
                run_dir=root / ".gnhf/runs/r-1", project_root=root,
            )
            self.assertIn("unrelated-new.txt", unknown)
            self.assertNotIn("app.py", unknown)

    def test_unknown_resume_dirty_path_blocks_before_agent(self):
        from plugins.project_lifecycle import ProjectLifecyclePlugin

        class Git:
            def changed_paths_since(self, baseline):
                return type("R", (), {
                    "success": True,
                    "metadata": {"changed_paths": ["user-new.txt"]},
                })()

        class Tasks:
            def load_tasklist(self, _):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unknown = ProjectLifecyclePlugin._unknown_resume_paths(
                git_driver=Git(), baseline={"git_available": True, "protected_paths": []},
                task_manager=Tasks(), tasklist_id="tl-1",
                run_dir=root / ".gnhf/runs/r-1", project_root=root,
            )
            self.assertEqual(unknown, ["user-new.txt"])

    def test_review_base_and_committed_paths_reach_builder(self):
        from engineering.lifecycle import LifecycleStageExecutor

        class Dummy:
            def load_tasklist(self, _):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executor = LifecycleStageExecutor(
                gateway=object(), task_manager=Dummy(), evidence_store=object(),
                run_id="r-1", run_dir=root / "run", project_root=root,
                review_base="deadbeef",
            )
            calls = []
            executor._committed_paths_since = lambda base: calls.append(base) or ["src/committed.py"]
            builder = type(
                "B", (), {
                    "__init__": lambda self, *a, **kw: calls.append(kw),
                    "build": lambda self: (_ for _ in ()).throw(RuntimeError("stop after init")),
                }
            )
            with patch("engineering.lifecycle.ReviewBundleBuilder", builder):
                result = executor._execute_review(1, {})
            self.assertFalse(result.success)
            kwargs = next(item for item in calls if isinstance(item, dict))
            self.assertEqual(kwargs["base_sha"], "deadbeef")
            self.assertNotIn("src/committed.py", kwargs["changed_paths"] or [])

    def test_external_shell_boundary_is_persisted_in_state_and_report(self):
        from autonomous.run_state import RunState

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            state = RunState(run_dir=run_dir, run_id="r-1")
            state.state.metadata["external_agent_shell_ungated"] = True
            state.persist()
            data = json.loads((run_dir / "state.json").read_text())
            self.assertTrue(data["state"]["external_agent_shell_ungated"])
            self.assertTrue(data["state"]["metadata"]["external_agent_shell_ungated"])

    def test_run_state_id_mismatch_and_corruption_do_not_reset(self):
        from autonomous.run_state import RunState
        from plugins.project_lifecycle import ProjectLifecyclePlugin

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "r-requested"
            other = RunState(run_dir=run_dir, run_id="r-other", objective="old")
            other.mark_running()
            with self.assertRaises(ValueError):
                ProjectLifecyclePlugin._load_validated_run_state(
                    run_dir=run_dir, run_id="r-requested", objective="new"
                )
            (run_dir / "state.json").write_text("{broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                ProjectLifecyclePlugin._load_validated_run_state(
                    run_dir=run_dir, run_id="r-requested", objective="new"
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
