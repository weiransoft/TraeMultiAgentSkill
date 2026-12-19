#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.15 子代理上下文隔离与外部记忆测试。

测试编号：TC-CM-01 ~ TC-CM-20
覆盖：
1. 外部记忆：artifact/scratchpad/共享状态/检索/工作集/截断/路径安全/并发/CLI；
2. 任务简报：历史字段与超长字段外部化、有界 prompt、独立 brief 目录、结果回写；
3. 集成：SubAgent 适配器 prompt 简报化与 invoke_agent 回写、生命周期记忆落盘。

遵循真实实现原则：仅使用临时目录与真实子进程，不使用 mock 替代存储/检索逻辑。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from context_brief import (  # noqa: E402
    HISTORY_FIELDS,
    ingest_agent_result,
    prepare_agent_context,
)
from external_memory import (  # noqa: E402
    ExternalMemoryStore,
    MemoryPathError,
)
from claude_code_subagent_adapter import ClaudeCodeSubAgentAdapter  # noqa: E402


class TestExternalMemoryStore(unittest.TestCase):
    """TC-CM-01 ~ TC-CM-09：外部记忆存储核心行为。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mat-memory-test-")
        self.root = Path(self.temp.name) / "context"
        self.store = ExternalMemoryStore(self.root, run_id="run-test")

    def tearDown(self):
        self.temp.cleanup()

    def test_01_put_get_and_pointer_index(self):
        """TC-CM-01: 写入记忆可完整读取，索引仅保存轻量指针。"""
        record = self.store.put(
            "file_conclusion",
            "结论: app.py",
            {"path": "app.py", "conclusion": "greet 返回 hello 前缀"},
            task_id="task-1",
            summary="greet 返回 hello 前缀",
            tags=["file", "conclusion"],
            refs=["app.py"],
        )
        self.assertRegex(record.memory_id, r"^mem-[A-Za-z0-9_-]+$")
        loaded = self.store.get(record.memory_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["kind"], "file_conclusion")
        self.assertIn("greet 返回", loaded["content"])
        self.assertEqual(loaded["task_id"], "task-1")
        # 索引中不含正文
        index = json.loads((self.root / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(index["records"]), 1)
        self.assertNotIn("content", index["records"][0])
        self.assertTrue((self.root / "artifacts" / f"{record.memory_id}.json").is_file())

    def test_02_get_truncates_and_full_read_is_explicit(self):
        """TC-CM-02: 默认按上限截断并明确标记，max_chars=0 读取完整正文。"""
        long_text = "A" * 3500
        record = self.store.put("note", "长文本", long_text, task_id="task-2")
        view = self.store.get(record.memory_id)
        self.assertTrue(view["truncated_in_view"])
        self.assertEqual(view["full_chars"], 3500)
        self.assertIn("读取已截断", view["content"])
        self.assertLess(len(view["content"]), 2300)
        full = self.store.get(record.memory_id, max_chars=0)
        self.assertFalse(full["truncated_in_view"])
        self.assertEqual(full["content"], long_text)

    def test_03_record_completion_verification_file_conclusion(self):
        """TC-CM-03: 完成/验证/文件结论三类记录写入并更新共享状态。"""
        verification = self.store.record_verification(
            "task-1",
            "pytest -q",
            "passed",
            summary="12 passed",
            evidence_id="ev-0001",
            returncode=0,
        )
        self.assertEqual(verification.kind, "verification")
        completion = self.store.record_completion(
            "task-1",
            "实现 greet 函数",
            artifacts=["src/app.py"],
            verification={"status": "passed", "evidence_ids": ["ev-0001"]},
            agent_type="solo_coder",
        )
        self.assertEqual(completion.kind, "completion")
        conclusion = self.store.record_file_conclusion(
            "src/app.py",
            "新增 greet 函数",
            task_id="task-1",
            line_refs=["L1-L8"],
            sha256="abc123",
        )
        self.assertEqual(conclusion.kind, "file_conclusion")
        state = self.store.get_state()
        self.assertIn("task-1", state["completed_tasks"])
        self.assertEqual(state["last_memory_id"], conclusion.memory_id)
        self.assertEqual(state["last_verification"]["status"], "passed")
        self.assertEqual(state["last_verification"]["evidence_id"], "ev-0001")

    def test_04_scratchpad_append_and_read(self):
        """TC-CM-04: scratchpad 追加序号单调递增，可按 task 过滤读取。"""
        first = self.store.append_scratchpad("定位根因", task_id="task-1", role="solo_coder")
        second = self.store.append_scratchpad("补充测试", task_id="task-2", role="test_expert")
        third = self.store.append_scratchpad("验证通过", task_id="task-1", role="test_expert")
        self.assertEqual([first["seq"], second["seq"], third["seq"]], [1, 2, 3])
        task1_events = self.store.list_scratchpad(task_id="task-1", limit=10)
        self.assertEqual(len(task1_events), 2)
        self.assertEqual(task1_events[-1]["text"], "验证通过")
        recent = self.store.list_scratchpad(limit=2)
        self.assertEqual([item["seq"] for item in recent], [2, 3])

    def test_05_search_scoring_and_filters(self):
        """TC-CM-05: 检索按相关性返回轻量指针，并支持 kind/tag/task 过滤。"""
        self.store.put(
            "file_conclusion",
            "文件结论 app.py",
            "greet 函数返回 hello 前缀",
            task_id="task-1",
            tags=["file", "conclusion"],
        )
        self.store.put(
            "verification",
            "验证 task-1: passed",
            "pytest 通过",
            task_id="task-1",
            summary="pytest 全部通过",
            tags=["verification", "passed"],
        )
        self.store.put(
            "file_conclusion",
            "文件结论 user.py",
            "user 模型字段校验",
            task_id="task-2",
            tags=["file", "conclusion"],
        )
        hits = self.store.search("greet", limit=5)
        self.assertGreaterEqual(len(hits), 1)
        self.assertIn("app.py", hits[0]["title"])
        self.assertIn("preview", hits[0])
        self.assertNotIn("content", hits[0])
        filtered = self.store.search("pytest", kinds=["verification"], tags=["passed"])
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["kind"], "verification")
        task2 = self.store.search("", task_id="task-2", limit=5)
        self.assertEqual(len(task2), 1)
        self.assertEqual(task2[0]["task_id"], "task-2")

    def test_06_working_set_only_current_task(self):
        """TC-CM-06: 工作集按当前 task 过滤，不泄露其他任务条目。"""
        self.store.append_scratchpad("task-1 进行中", task_id="task-1", role="solo_coder")
        self.store.record_file_conclusion("a.py", "task-1 结论", task_id="task-1")
        self.store.record_file_conclusion("b.py", "task-2 结论", task_id="task-2")
        self.store.append_scratchpad("task-2 进行中", task_id="task-2", role="solo_coder")
        working = self.store.working_set("task-1", limit=10)
        self.assertEqual(working["scope"], "task")
        self.assertTrue(all(item["task_id"] == "task-1" for item in working["entries"]))
        self.assertTrue(all(item["task_id"] == "task-1" for item in working["scratchpad"]))
        self.assertNotIn("b.py", self.store.render_working_set(working))

    def test_07_state_update_and_revision(self):
        """TC-CM-07: 共享状态更新 revision 单调递增并持久化。"""
        state1 = self.store.update_state(phase="development", current_task_id="task-1")
        self.assertEqual(state1["revision"], 1)
        state2 = self.store.set_state("phase", "testing")
        self.assertEqual(state2["revision"], 2)
        self.assertEqual(state2["phase"], "testing")
        reloaded = ExternalMemoryStore(self.root, run_id="run-test")
        self.assertEqual(reloaded.get_state()["revision"], 2)
        self.assertEqual(reloaded.get_state()["current_task_id"], "task-1")

    def test_08_path_traversal_rejected(self):
        """TC-CM-08: 非法 memory_id 与 run_id 必须被拒绝。"""
        with self.assertRaises(MemoryPathError):
            self.store.get("../state")
        with self.assertRaises(MemoryPathError):
            self.store.put("note", "x", "y", memory_id="mem-../../etc/passwd")
        with self.assertRaises(MemoryPathError):
            ExternalMemoryStore(self.root, run_id="../escape")

    def test_09_concurrent_put_no_lost_records(self):
        """TC-CM-09: 多线程并发写入不丢记录，索引与 artifact 数量一致。"""
        def worker(index: int):
            return self.store.put(
                "note", "并发 %d" % index, "正文 %d" % index, task_id="task-c"
            ).memory_id

        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(worker, range(20)))
        self.assertEqual(len(set(ids)), 20)
        records = self.store.list_records(task_id="task-c")
        self.assertEqual(len(records), 20)
        artifacts = list((self.root / "artifacts").glob("*.json"))
        self.assertEqual(len(artifacts), 20)
        index = json.loads((self.root / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(index["records"]), 20)

    def test_10_cli_roundtrip(self):
        """TC-CM-10: CLI 写入/检索/工作集/读取真实子进程往返。"""
        cli = str(_SCRIPTS_DIR / "external_memory.py")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_SCRIPTS_DIR)

        def run_cli(*args):
            proc = subprocess.run(
                [sys.executable, cli, "--root", str(self.root), "--project-root", self.temp.name, *args],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

        put_out = run_cli(
            "--json",
            "put",
            "--kind",
            "file_conclusion",
            "--title",
            "结论: greet.py",
            "--task-id",
            "task-cli",
            "--content",
            "greet returns hello",
            "--tags",
            "file,conclusion",
        )
        memory_id = json.loads(put_out)["memory_id"]
        search_out = run_cli("--json", "search", "greet", "--task-id", "task-cli")
        self.assertEqual(json.loads(search_out)[0]["memory_id"], memory_id)
        ws_out = run_cli("--json", "working-set", "--task-id", "task-cli")
        working = json.loads(ws_out)
        self.assertEqual(working["entries"][0]["memory_id"], memory_id)
        get_out = run_cli("--json", "get", memory_id)
        self.assertIn("greet returns hello", json.loads(get_out)["content"])
        scratch = run_cli("scratchpad", "CLI 追加事件", "--task-id", "task-cli", "--role", "tester")
        self.assertIn("scratchpad #1", scratch)
        state_out = run_cli(
            "--json", "state", "--set", "phase=development", "--set", "current_task_id=task-cli"
        )
        state = json.loads(state_out)
        self.assertEqual(state["phase"], "development")
        self.assertEqual(state["current_task_id"], "task-cli")


class TestContextBriefIsolation(unittest.TestCase):
    """TC-CM-11 ~ TC-CM-16：任务简报、独立上下文与结果回写。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mat-brief-test-")
        self.project_root = Path(self.temp.name) / "project"
        self.project_root.mkdir()
        self.state_dir = self.project_root / ".gnhf" / "context"

    def tearDown(self):
        self.temp.cleanup()

    def _huge_context(self):
        messages = [
            {
                "role": "user" if index % 2 == 0 else "assistant",
                "content": "历史消息 %d: SECRET_HISTORY_SENTINEL_%d" % (index, index),
            }
            for index in range(700)
        ]
        return {
            "task_id": "task-1",
            "run_id": "run-1",
            "project_root": str(self.project_root),
            "objective": "实现 greet 函数",
            "acceptance_criteria": ["运行 pytest 通过", "返回 hello 前缀"],
            "allowed_paths": ["src/"],
            "protected_paths": ["docs/"],
            "no_commit": True,
            "messages": messages,
            "tool_results": [{"cmd": "rg greet", "output": "x" * 50000}],
            "stage": "development",
            "notes": "短字段",
        }

    def test_11_brief_externalizes_history_and_bounds_prompt(self):
        """TC-CM-11: 700 条历史与超长字段转存外部记忆，prompt 有界且仅含指针。"""
        context = self._huge_context()
        prepared = prepare_agent_context(
            "solo_coder", "实现 greet 函数", context, project_root=self.project_root
        )
        self.assertTrue(prepared.brief.memory_available)
        self.assertEqual(prepared.brief.task_id, "task-1")
        prompt_context = prepared.prompt_context
        # prompt 不包含历史原文与 50000 字符输出
        self.assertNotIn("SECRET_HISTORY_SENTINEL", prompt_context)
        self.assertNotIn("x" * 1000, prompt_context)
        self.assertIn("任务简报", prompt_context)
        self.assertIn("已转存字段", prompt_context)
        self.assertIn("mem-", prompt_context)
        self.assertIn("external_memory.py", prompt_context)
        self.assertIn("运行 pytest 通过", prompt_context)
        self.assertIn("notes", prompt_context)
        self.assertIn("短字段", prompt_context)
        self.assertLess(len(prompt_context), 12000)

        # 原始历史确实落盘到外部记忆 artifact（完整可审计）
        store = prepared.store
        self.assertIsNotNone(store)
        history_record = next(
            item for item in prepared.brief.omitted_fields if item["field"] == "messages"
        )
        stored = store.get(history_record["memory_id"], max_chars=0)
        self.assertIsNotNone(stored)
        self.assertIn("SECRET_HISTORY_SENTINEL_699", stored["content"])
        self.assertEqual(stored["kind"], "context_blob")
        # 调用方原始 context 未被修改
        self.assertIn("messages", context)
        self.assertEqual(len(context["messages"]), 700)

    def test_12_brief_persists_isolated_agent_dir_per_call(self):
        """TC-CM-12: 每次调用生成独立 brief_id 与独立目录，共享同一 state_dir。"""
        context = self._huge_context()
        first = prepare_agent_context("solo_coder", "任务 A", context, project_root=self.project_root)
        second = prepare_agent_context("solo_coder", "任务 B", context, project_root=self.project_root)
        self.assertNotEqual(first.brief_id, second.brief_id)
        self.assertTrue(Path(first.brief_path).is_file())
        self.assertTrue(Path(second.brief_path).is_file())
        self.assertNotEqual(Path(first.brief_path).parent, Path(second.brief_path).parent)
        self.assertEqual(first.state_dir, second.state_dir)
        brief1 = json.loads(Path(first.brief_path).read_text(encoding="utf-8"))
        self.assertEqual(brief1["brief_id"], first.brief_id)
        self.assertEqual(brief1["objective"], "任务 A")
        self.assertIn("state_dir", brief1)

    def test_13_working_set_shows_current_task_and_persists_between_calls(self):
        """TC-CM-13: 第二次调用可看到第一次写入的当前任务工作集指针。"""
        store = ExternalMemoryStore(self.state_dir, run_id="run-1")
        store.record_file_conclusion("src/app.py", "已实现 greet", task_id="task-1")
        context = {
            "task_id": "task-1",
            "run_id": "run-1",
            "project_root": str(self.project_root),
            "state_dir": str(self.state_dir),
        }
        prepared = prepare_agent_context("solo_coder", "继续实现", context)
        self.assertEqual(prepared.brief.working_set_scope, "task")
        self.assertTrue(any("src/app.py" in item["title"] for item in prepared.brief.working_set))
        self.assertIn("已实现 greet", prepared.prompt_context)

    def test_14_oversized_field_externalized_with_shape(self):
        """TC-CM-14: 非历史超长字段转存并保留形状摘要，不内联正文。"""
        big = {"documents": [{"name": "PRD", "content": "P" * 5000}]}
        context = {
            "task_id": "task-1",
            "run_id": "run-1",
            "project_root": str(self.project_root),
            "documents": big,
        }
        prepared = prepare_agent_context("architect", "设计架构", context)
        self.assertNotIn("P" * 1000, prepared.prompt_context)
        omitted = next(
            item for item in prepared.brief.omitted_fields if item["field"] == "documents"
        )
        self.assertIn("dict", omitted["shape"])
        self.assertTrue(omitted["memory_id"])
        stored = prepared.store.get(omitted["memory_id"], max_chars=0)
        self.assertIn("P" * 1000, stored["content"])

    def test_15_no_state_root_degrades_honestly(self):
        """TC-CM-15: 无可用状态目录时不伪造落盘，仍禁止内联历史并截断标注。"""
        context = {
            "task_id": "task-1",
            "project_root": "/nonexistent/project-path-for-test",
            "messages": [{"content": "SECRET_SENTINEL"} for _ in range(100)],
            "big_field": "B" * 5000,
        }
        prepared = prepare_agent_context("solo_coder", "任务", context)
        self.assertFalse(prepared.brief.memory_available)
        self.assertIsNone(prepared.store)
        self.assertEqual(prepared.brief_path, "")
        self.assertNotIn("SECRET_SENTINEL", prepared.prompt_context)
        self.assertNotIn("B" * 3000, prepared.prompt_context)
        self.assertIn("未启用外部记忆落盘", prepared.prompt_context)
        self.assertIn("已截断", prepared.prompt_context)

    def test_16_ingest_agent_result_writes_artifact_state_and_result_file(self):
        """TC-CM-16: 子代理结果回写外部记忆，父上下文只保留 memory_id 指针。"""
        context = {
            "task_id": "task-1",
            "run_id": "run-1",
            "project_root": str(self.project_root),
        }
        prepared = prepare_agent_context("solo_coder", "实现 greet", context)
        result = {
            "success": True,
            "output": "已完成 greet 实现\nRESULT_BODY_SENTINEL",
            "error": "",
            "request_id": "req-001",
            "platform": "claude_code",
            "timed_out": False,
            "duration_sec": 1.23,
        }
        pointer = ingest_agent_result(prepared, result, agent_type="solo_coder", task="实现 greet")
        self.assertIsNotNone(pointer)
        self.assertTrue(Path(prepared.brief_path).is_file())
        self.assertEqual(pointer["brief_id"], prepared.brief_id)
        stored = prepared.store.get(pointer["memory_id"], max_chars=0)
        self.assertEqual(stored["kind"], "agent_result")
        self.assertIn("RESULT_BODY_SENTINEL", stored["content"])
        state = prepared.store.get_state()
        self.assertEqual(state["last_memory_id"], pointer["memory_id"])
        self.assertEqual(state["last_agent"]["agent_type"], "solo_coder")
        result_file = Path(prepared.agent_dir) / "result.json"
        self.assertTrue(result_file.is_file())
        result_payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(result_payload["memory_id"], pointer["memory_id"])
        scratch = prepared.store.list_scratchpad(task_id="task-1", limit=5)
        self.assertTrue(any("solo_coder" in item["role"] for item in scratch))


class TestAdapterIsolationIntegration(unittest.TestCase):
    """TC-CM-17 ~ TC-CM-19：SubAgent 适配器与生命周期集成。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mat-adapter-test-")
        self.project_root = Path(self.temp.name) / "project"
        self.project_root.mkdir()
        self.original_path = os.environ.get("PATH", "")
        self.bin_dir = Path(self.temp.name) / "bin"
        self.bin_dir.mkdir()

    def tearDown(self):
        os.environ["PATH"] = self.original_path
        self.temp.cleanup()

    def test_17_adapter_prompt_is_brief_based_and_strips_history(self):
        """TC-CM-17: _build_agent_prompt 不再全量内联历史/超长上下文。"""
        adapter = ClaudeCodeSubAgentAdapter()
        messages = [
            {"role": "user", "content": "OLD_HISTORY_%d" % index} for index in range(700)
        ]
        context = {
            "task_id": "test-123",
            "run_id": "run-adapter",
            "project_root": str(self.project_root),
            "messages": messages,
            "tool_results": [{"out": "TOOL_RESULT_SENTINEL" * 100}],
            "objective": "实现功能 X",
        }
        prompt = adapter._build_agent_prompt("solo_coder", "实现功能 X", context)
        self.assertIn("## 上下文", prompt)
        self.assertIn("任务简报（Task Brief）", prompt)
        self.assertIn("test-123", prompt)
        self.assertIn(str(self.project_root), prompt)
        self.assertNotIn("OLD_HISTORY_699", prompt)
        self.assertNotIn("TOOL_RESULT_SENTINEL", prompt)
        self.assertIn("external_memory.py", prompt)
        self.assertLess(len(prompt), 20000)

    def _write_fake_claude(self, env_prompt_file: Path) -> None:
        """写入真实可执行的假 claude CLI（仅用于验证子进程协议与回写）。"""
        executable = self.bin_dir / "claude"
        executable.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json, os, sys
                from pathlib import Path
                prompt = sys.stdin.read()
                Path(os.environ["MAT_TEST_PROMPT_FILE"]).write_text(prompt, encoding="utf-8")
                print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
                print(json.dumps({
                    "type": "result", "subtype": "success", "is_error": False,
                    "result": "ADAPTER_OUTPUT_SENTINEL 完成实现",
                    "session_id": "session-memory",
                }), flush=True)
                raise SystemExit(0)
                """
            ),
            encoding="utf-8",
        )
        executable.chmod(0o700)
        os.environ["PATH"] = "%s%s%s" % (self.bin_dir, os.pathsep, self.original_path)
        os.environ["MAT_TEST_PROMPT_FILE"] = str(env_prompt_file)
        os.environ["CLAUDE_CODE_ENV"] = "1"

    def test_18_invoke_agent_records_result_and_returns_memory_pointer(self):
        """TC-CM-18: invoke_agent 简报化输入，调用后回写外部记忆并返回指针。"""
        prompt_file = Path(self.temp.name) / "received_prompt.txt"
        self._write_fake_claude(prompt_file)
        adapter = ClaudeCodeSubAgentAdapter()
        self.assertEqual(adapter.platform, "claude_code")
        messages = [
            {"role": "assistant", "content": "HISTORY_SENTINEL_%d" % index}
            for index in range(700)
        ]
        context = {
            "task_id": "task-invoke",
            "run_id": "run-invoke",
            "project_root": str(self.project_root),
            "messages": messages,
            "objective": "实现并验证功能",
        }
        result = adapter.invoke_agent("solo_coder", "实现并验证功能", context)
        self.assertTrue(result["success"], result)
        self.assertIn("ADAPTER_OUTPUT_SENTINEL", result["output"])
        self.assertIn("brief_id", result)
        self.assertIn("memory_id", result)
        self.assertIn("state_dir", result)
        # 子代理实际收到的 prompt 不含父历史
        received = prompt_file.read_text(encoding="utf-8")
        self.assertNotIn("HISTORY_SENTINEL", received)
        self.assertIn("任务简报（Task Brief）", received)
        # 结果已写入外部记忆（父上下文只保留指针）
        store = ExternalMemoryStore(result["state_dir"], run_id="run-invoke")
        stored = store.get(result["memory_id"], max_chars=0)
        self.assertIsNotNone(stored)
        self.assertEqual(stored["kind"], "agent_result")
        self.assertIn("ADAPTER_OUTPUT_SENTINEL", stored["content"])
        self.assertEqual(store.get_state()["last_agent"]["memory_id"], result["memory_id"])
        # 独立调用目录存在
        self.assertTrue(Path(result["brief_path"]).is_file())
        self.assertTrue((Path(result["brief_path"]).parent / "result.json").is_file())

    def test_19_lifecycle_invoke_agent_writes_shared_memory_and_passes_state_dir(self):
        """TC-CM-19: 生命周期 _invoke_agent 传递 state_dir 并回写 agent_result。"""
        from engineering.contracts import AgentCallResult
        from engineering.evidence import EvidenceStore
        from engineering.lifecycle import LifecycleStageExecutor, WorkflowStage

        run_dir = Path(self.temp.name) / "run"
        evidence = EvidenceStore(run_dir, "run-life")
        captured = {}

        def real_gateway(agent_type, task, context):
            captured["context"] = dict(context)
            return AgentCallResult(
                success=True,
                output="阶段输出 STAGE_OUTPUT_SENTINEL",
                status="completed",
                request_id="req-life",
            )

        executor = LifecycleStageExecutor(
            gateway=real_gateway,
            task_manager=None,
            evidence_store=evidence,
            run_id="run-life",
            run_dir=run_dir,
            project_root=self.project_root,
            objective="生命周期测试目标",
        )
        result, evidence_id, _payload = executor._invoke_agent(
            WorkflowStage.REQUIREMENTS,
            "product_manager",
            "编写 PRD",
            {"run_state": {"phase": "requirements"}},
            iteration=1,
            kind="agent",
        )
        self.assertTrue(result.success)
        self.assertTrue(evidence_id)
        self.assertIn("state_dir", captured["context"])
        self.assertEqual(
            captured["context"]["state_dir"], str(run_dir.resolve() / "context")
        )
        memory_store = ExternalMemoryStore(run_dir / "context", run_id="run-life")
        state = memory_store.get_state()
        self.assertEqual(state["phase"], "requirements")
        self.assertEqual(state["current_agent"], "product_manager")
        records = memory_store.list_records(task_id="", kinds=["agent_result"])
        self.assertTrue(records)
        stored = memory_store.get(records[0]["memory_id"], max_chars=0)
        self.assertIn("STAGE_OUTPUT_SENTINEL", stored["content"])
        self.assertEqual(result.metadata.get("memory_id"), records[0]["memory_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
