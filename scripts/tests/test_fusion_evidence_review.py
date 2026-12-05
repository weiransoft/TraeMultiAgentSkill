#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""融合工程的统一证据与双轴评审测试。

测试只使用临时目录、真实 Git 仓库和显式注入的确定性 gateway 替身；
不会访问真实 LLM，也不会修改测试仓库之外的项目文件。
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from engineering.contracts import (  # noqa: E402
    EXIT_FAILED,
    EXIT_WAITING,
    AgentCallResult,
    EvidenceRecord,
    ReviewFinding,
)
from engineering.evidence import (  # noqa: E402
    EvidenceStore,
    PathSecurityError,
    read_json,
    write_json_atomic,
)
from engineering.review import ReviewBundleBuilder, ReviewService  # noqa: E402


def run_git(repo, args, check=True):
    """在临时仓库中执行真实 Git 命令，并返回 CompletedProcess。"""
    return subprocess.run(
        ["git"] + list(args),
        cwd=str(repo),
        check=check,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def init_repo(root):
    """创建带一个初始提交的真实临时 Git 仓库。"""
    root.mkdir(parents=True, exist_ok=True)
    run_git(root, ["init", "-b", "main"])
    run_git(root, ["config", "user.email", "fusion-test@example.invalid"])
    run_git(root, ["config", "user.name", "Fusion Test"])
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    (root / "README.md").write_text("# fusion fixture\n", encoding="utf-8")
    run_git(root, ["add", "README.md", "src/app.py"])
    run_git(root, ["commit", "-m", "base"])
    return run_git(root, ["rev-parse", "HEAD"]).stdout.decode("ascii").strip()


def all_dimensions(status="pass"):
    """构造 D1-D6 的确定性输入；测试不把缺失维度当作通过。"""
    return [
        {
            "id": "D%d" % index,
            "status": status,
            "critical": True,
            "evidence_refs": ["ev-d%d" % index],
        }
        for index in range(1, 7)
    ]


class DeterministicGateway:
    """按评审轴返回预置 JSON 的测试网关，并记录上下文隔离情况。"""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []
        self.context_ids = {}

    def invoke(self, agent_type, task, context):
        self.calls.append((agent_type, task, dict(context)))
        self.context_ids.setdefault(agent_type, []).append(id(context))
        responder = self.responses.get(agent_type)
        if responder is None:
            payload = {
                "schema_version": 1,
                "review_type": agent_type,
                "bundle_id": context["bundle_id"],
                "status": "completed",
                "summary": "%s 无阻断问题" % agent_type,
                "findings": [],
            }
            output = json.dumps(payload, ensure_ascii=False)
        elif callable(responder):
            output = responder(context)
        else:
            output = responder
        return AgentCallResult(
            success=True,
            output=output,
            request_id="req-%s-%d" % (agent_type, len(self.calls)),
            status="completed",
        )


class EvidenceContractTest(unittest.TestCase):
    """数据模型校验与适配器兼容测试。"""

    def test_finding_severity_confidence_and_location(self):
        finding = ReviewFinding(
            review_type="spec",
            severity="p1",
            confidence="HIGH",
            category="missing_ac",
            title="缺少错误分支",
            description="AC-003 未实现",
            suggested_fix="补充错误分支",
            file="src/app.py",
            line_start=2,
        )
        self.assertEqual(finding.severity, "P1")
        self.assertEqual(finding.confidence, "high")
        self.assertEqual(len(finding.fingerprint()), 64)

        with self.assertRaises(ValueError):
            ReviewFinding(review_type="security", severity="P2", title="x")
        with self.assertRaises(ValueError):
            ReviewFinding(review_type="spec", severity="P4", title="x")
        with self.assertRaises(ValueError):
            ReviewFinding(review_type="spec", severity="P2", confidence="certain")
        with self.assertRaises(ValueError):
            ReviewFinding(
                review_type="spec",
                severity="P0",
                category="security",
                title="越权",
                description="缺少鉴权",
                suggested_fix="增加鉴权",
            )

    def test_agent_result_from_adapter_mapping(self):
        result = AgentCallResult.from_adapter(
            {
                "success": False,
                "output": "partial",
                "error": "timeout",
                "request_id": "req-1",
                "timeout": True,
                "questions": ["请补充规格"],
                "status": "needs_info",
                "platform": "host_llm",
            }
        )
        self.assertFalse(result.success)
        self.assertTrue(result.timed_out)
        self.assertEqual(result.request_id, "req-1")
        self.assertEqual(result.questions, ["请补充规格"])
        self.assertEqual(result.metadata["platform"], "host_llm")


class EvidenceStoreTest(unittest.TestCase):
    """证据原子写、序号、脱敏、截断和路径边界测试。"""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="fusion-evidence-"))
        self.run_dir = self.temp / "run-1"
        self.store = EvidenceStore(self.run_dir, "r-run-1")

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_atomic_json_roundtrip_and_no_temp_files(self):
        target = self.temp / "nested" / "data.json"
        write_json_atomic(target, {"run_id": "r-run-1", "value": 1})
        self.assertEqual(read_json(target)["value"], 1)
        write_json_atomic(target, {"run_id": "r-run-1", "value": 2})
        self.assertEqual(read_json(target)["value"], 2)
        leftovers = list(target.parent.glob("*.tmp.*"))
        self.assertEqual(leftovers, [])

    def test_concurrent_append_gives_unique_sequential_ids(self):
        def append(index):
            store = EvidenceStore(self.run_dir, "r-run-1")
            return store.append_agent_result(
                AgentCallResult(success=True, output="result-%d" % index),
                stage="review",
                task_id="task-1",
                attempt_id="att-1",
                iter_index=1,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            records = list(pool.map(append, range(12)))

        sequence = sorted(record.sequence for record in records)
        self.assertEqual(sequence, list(range(1, 13)))
        self.assertEqual(len({record.evidence_id for record in records}), 12)
        reloaded = self.store.list_records()
        self.assertEqual(len(reloaded), 12)
        self.assertTrue(all(record.run_id == "r-run-1" for record in reloaded))
        self.assertTrue(self.store.verify_run_id("r-run-1"))

    def test_redacts_secrets_and_truncates_output_tail(self):
        old_value = os.environ.get("FUSION_TEST_ENV_SECRET")
        os.environ["FUSION_TEST_ENV_SECRET"] = "environment-canary-value"
        try:
            head = "HEAD-CANARY\n"
            # 凭据放在尾部保留区，确保断言验证的是脱敏而非仅被截断丢弃。
            tail = (
                "token=token-canary\n"
                "password: password-canary\n"
                "Authorization: Bearer bearer-canary\n"
                "FUSION_TEST_ENV_SECRET=environment-canary-value\n"
                "\"token\": \"quoted-canary\",\n"
                "TAIL-CANARY\n"
            )
            output = head + ("x" * (2 * 1024 * 1024 + 4096)) + tail
            record = self.store.append_agent_result(
                AgentCallResult(success=True, output=output),
                stage="verify",
                task_id="task-1",
                attempt_id="att-1",
            )
        finally:
            if old_value is None:
                os.environ.pop("FUSION_TEST_ENV_SECRET", None)
            else:
                os.environ["FUSION_TEST_ENV_SECRET"] = old_value

        output_path = self.store.resolve_record_output(record)
        stored = output_path.read_text(encoding="utf-8")
        for secret in (
            "token-canary",
            "password-canary",
            "bearer-canary",
            "environment-canary-value",
            "quoted-canary",
        ):
            self.assertNotIn(secret, stored)
        self.assertIn("***", stored)
        self.assertIn("TAIL-CANARY", stored)
        self.assertNotIn("HEAD-CANARY", stored)
        self.assertTrue(record.truncated)
        self.assertGreater(record.original_output_bytes, 2 * 1024 * 1024)
        self.assertLessEqual(output_path.stat().st_size, 2 * 1024 * 1024)
        self.assertEqual(
            record.output_sha256,
            hashlib.sha256(output_path.read_bytes()).hexdigest(),
        )

    def test_rejects_component_and_symlink_escape(self):
        with self.assertRaises(PathSecurityError):
            self.store.append_agent_result(
                AgentCallResult(success=True, output="x"),
                task_id="../outside",
                attempt_id="att-1",
            )
        with self.assertRaises(PathSecurityError):
            self.store.write_json("../outside.json", {})
        outside = self.temp / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        os.symlink(str(outside), str(self.store.evidence_dir / "escape.json"))
        with self.assertRaises(PathSecurityError):
            self.store.write_json("evidence/escape.json", {"x": 1})
        self.assertEqual(read_json(outside), {})

    def test_run_id_verification_and_non_pass_statuses(self):
        self.store.record_test(
            task_id="task-1",
            attempt_id="att-1",
            status="skipped",
            command=["python3", "-m", "unittest"],
            returncode=0,
            stdout="1 skipped",
            skip_reason="未发现测试",
        )
        self.store.record_test(
            task_id="task-1",
            attempt_id="att-1",
            status="error",
            command=["python3", "-m", "unittest"],
            returncode=1,
            stdout="collection error",
            error_type="collection_error",
        )
        records = self.store.list_records()
        self.assertEqual([record.status for record in records], ["skipped", "error"])
        self.assertFalse(any(record.passed for record in records))
        self.assertFalse(self.store.verify_run_id("r-other"))

        with self.store.events_path.open("a", encoding="utf-8") as handle:
            handle.write('{"sequence": 3, "run_id": "r-run-1",')
        self.assertFalse(self.store.verify_run_id("r-run-1"))
        self.assertTrue(self.store.last_corruption)

        with self.assertRaises(ValueError):
            EvidenceRecord(run_id="r-run-1", status="skipped")
        with self.assertRaises(ValueError):
            EvidenceRecord(run_id="r-run-1", status="error")
        with self.assertRaises(ValueError):
            self.store.record_test(
                status="unknown",
                task_id="task-1",
                attempt_id="att-1",
            )


class ReviewBundleTest(unittest.TestCase):
    """真实 Git diff、untracked、空 diff 与非 Git 快照测试。"""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="fusion-bundle-"))
        self.project = self.temp / "project"
        self.base = init_repo(self.project)
        self.run_dir = self.project / ".gnhf" / "runs" / "r-run-1"

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_base_diff_committed_change_and_untracked_snapshot(self):
        tracked = self.project / "src" / "app.py"
        tracked.write_text("def value():\n    return 2\n", encoding="utf-8")
        run_git(self.project, ["add", "src/app.py"])
        run_git(self.project, ["commit", "-m", "change tracked"])
        untracked = self.project / "src" / "new module.py"
        untracked.write_text("NEW_VALUE = 3\n", encoding="utf-8")
        # 同仓库存在不属于本次 changed_paths 的用户修改时，不得混入 patch。
        (self.project / "README.md").write_text("unrelated user change\n", encoding="utf-8")
        (self.project / "src" / "unrelated_user.py").write_text(
            "USER_DATA = 'do not review'\n", encoding="utf-8"
        )
        excluded = self.run_dir / "evidence" / "secret.txt"
        excluded.parent.mkdir(parents=True, exist_ok=True)
        excluded.write_text("must not enter bundle", encoding="utf-8")

        builder = ReviewBundleBuilder(
            project_root=self.project,
            run_dir=self.run_dir,
            base_sha=self.base,
            task_ids=["task-1"],
            changed_paths=[
                "src/app.py",
                "src/new module.py",
                ".gnhf/runs/r-run-1/evidence/secret.txt",
            ],
            round_no=1,
        )
        bundle = builder.build()
        bundle_dir = self.run_dir / "evidence" / "review" / bundle.bundle_id

        self.assertEqual(bundle.status, "completed")
        self.assertEqual(bundle.base["sha"], self.base)
        self.assertNotEqual(bundle.head["sha"], self.base)
        self.assertTrue(bundle.merge_base)
        self.assertEqual(len(bundle.diff_hash), 64)
        patch = (bundle_dir / "tracked.patch").read_bytes()
        self.assertIn(b"return 2", patch)
        self.assertNotIn(b"must not enter bundle", patch)
        self.assertNotIn(b"unrelated user change", patch)
        self.assertFalse(any(item["path"] == "README.md"
                             for item in bundle.tracked["files"]))
        self.assertEqual(len(bundle.untracked), 1)
        self.assertNotEqual(bundle.untracked[0]["path"], "src/unrelated_user.py")
        entry = bundle.untracked[0]
        self.assertEqual(entry["path"], "src/new module.py")
        snapshot = bundle_dir / entry["snapshot_path"]
        self.assertEqual(snapshot.read_text(encoding="utf-8"), "NEW_VALUE = 3\n")
        self.assertFalse(
            any(".gnhf" in item["path"] for item in bundle.tracked["files"])
        )
        self.assertTrue((bundle_dir / "bundle.json").is_file())

    def test_explicit_paths_still_include_all_base_to_head_committed_files(self):
        """只传一个 changed_path 时，不漏审 base..HEAD 的另一项已提交变更。"""
        first = self.project / "src" / "app.py"
        second = self.project / "src" / "committed_other.py"
        first.write_text("def value():\n    return 2\n", encoding="utf-8")
        second.write_text("OTHER = 2\n", encoding="utf-8")
        run_git(self.project, ["add", "src/app.py", "src/committed_other.py"])
        run_git(self.project, ["commit", "-m", "two committed files"])
        # 其他未提交用户文件仍不得因 committed 并集被卷入。
        (self.project / "README.md").write_text("dirty user file\n", encoding="utf-8")

        bundle = ReviewBundleBuilder(
            project_root=self.project,
            run_dir=self.run_dir,
            base_sha=self.base,
            changed_paths=["src/app.py"],
        ).build()

        paths = {item["path"] for item in bundle.tracked["files"]}
        self.assertIn("src/app.py", paths)
        self.assertIn("src/committed_other.py", paths)
        self.assertNotIn("README.md", paths)

    def test_renamed_unicode_path_is_parsed_with_nul_records(self):
        old = self.project / "src" / "旧 模块.py"
        old.write_text("OLD = 1\n", encoding="utf-8")
        run_git(self.project, ["add", "src/旧 模块.py"])
        run_git(self.project, ["commit", "-m", "add unicode module"])
        rename_base = run_git(
            self.project, ["rev-parse", "HEAD"]
        ).stdout.decode("ascii").strip()
        run_git(self.project, ["mv", "src/旧 模块.py", "src/新 模块.py"])

        bundle = ReviewBundleBuilder(
            project_root=self.project,
            run_dir=self.run_dir,
            base_sha=rename_base,
            changed_paths=["src/旧 模块.py", "src/新 模块.py"],
        ).build()
        renamed = next(
            item for item in bundle.tracked["files"]
            if item["path"] == "src/新 模块.py"
        )
        self.assertEqual(renamed["status"], "R")
        self.assertEqual(renamed.get("old_path"), "src/旧 模块.py")
        patch = (
            self.run_dir / bundle.bundle_dir / "tracked.patch"
        ).read_bytes()
        self.assertIn("src/新 模块.py".encode("utf-8"), patch)

    def test_runtime_only_changes_never_fall_back_to_full_diff(self):
        runtime_file = self.project / ".gnhf" / "runs" / "r-run-1" / "state.json"
        runtime_file.parent.mkdir(parents=True, exist_ok=True)
        runtime_file.write_text('{"iteration": 1}\n', encoding="utf-8")
        run_git(self.project, ["add", ".gnhf/runs/r-run-1/state.json"])
        run_git(self.project, ["commit", "-m", "runtime state"])
        runtime_file.write_text('{"iteration": 2}\n', encoding="utf-8")

        bundle = ReviewBundleBuilder(
            project_root=self.project,
            run_dir=self.run_dir,
            base_sha=self.base,
            changed_paths=[],
        ).build()
        bundle_dir = self.run_dir / "evidence" / "review" / bundle.bundle_id
        patch = (bundle_dir / "tracked.patch").read_bytes()
        self.assertEqual(patch, b"")
        self.assertEqual(bundle.tracked["files"], [])
        self.assertEqual(bundle.untracked, [])
        self.assertEqual(bundle.reason, "empty_diff")

    def test_rejects_absolute_parent_and_git_paths(self):
        invalid_paths = [
            "../outside.py",
            ".git/config",
            str(self.project / "src/app.py"),
        ]
        for invalid in invalid_paths:
            with self.subTest(path=invalid):
                # 构造阶段就必须拒绝；不允许先执行 Git 再报错。
                with self.assertRaises(PathSecurityError):
                    ReviewBundleBuilder(
                        project_root=self.project,
                        run_dir=self.run_dir,
                        base_sha=self.base,
                        changed_paths=[invalid],
                    )

    def test_empty_diff_is_unverifiable(self):
        builder = ReviewBundleBuilder(
            project_root=self.project,
            run_dir=self.run_dir,
            base_sha=self.base,
            changed_paths=[],
        )
        bundle = builder.build()
        self.assertEqual(bundle.status, "unverifiable")
        self.assertEqual(bundle.reason, "empty_diff")
        self.assertEqual(bundle.untracked, [])

    def test_non_git_explicit_snapshots_do_not_fabricate_sha(self):
        non_git = self.temp / "plain-project"
        non_git.mkdir()
        (non_git / "main.py").write_text("print('snapshot')\n", encoding="utf-8")
        run_dir = non_git / "run"
        builder = ReviewBundleBuilder(
            project_root=non_git,
            run_dir=run_dir,
            base_sha="",
            changed_paths=["main.py"],
            allow_non_git=True,
        )
        bundle = builder.build()
        self.assertEqual(bundle.mode, "non_git")
        self.assertIsNone(bundle.base["sha"])
        self.assertIsNone(bundle.head["sha"])
        self.assertIsNone(bundle.merge_base)
        self.assertTrue(bundle.warnings)
        self.assertEqual(bundle.untracked[0]["path"], "main.py")
        self.assertTrue(
            (run_dir / "evidence" / "review" / bundle.bundle_id
             / bundle.untracked[0]["snapshot_path"]).is_file()
        )


class ReviewServiceTest(unittest.TestCase):
    """双轴调用隔离、协议失败、阻断、等待与缓存复用测试。"""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="fusion-review-"))
        self.project = self.temp / "project"
        self.base = init_repo(self.project)
        self.run_dir = self.project / ".gnhf" / "runs" / "r-run-1"
        self.spec = self.project / "docs" / "spec.md"
        self.standards = self.project / "docs" / "standards.md"
        self.spec.parent.mkdir()
        self.spec.write_text("# Spec\nAC-001: value must be one.\n", encoding="utf-8")
        self.standards.write_text("# Standards\nUse safe code.\n", encoding="utf-8")
        tracked = self.project / "src" / "app.py"
        tracked.write_text("def value():\n    return 2\n", encoding="utf-8")
        self.store = EvidenceStore(self.run_dir, "r-run-1")
        self.test_record = self.store.record_test(
            status="passed",
            task_id="task-1",
            attempt_id="att-1",
            command=[sys.executable, "-m", "unittest"],
            returncode=0,
            stdout="Ran 3 tests\nOK\n",
            metadata={"passed": 3, "failed": 0, "total": 3},
        )

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def review_evidence_count(self):
        return sum(
            1
            for record in self.store.list_records()
            if record.stage == "review"
        )

    def make_bundle(self, round_no=1):
        return ReviewBundleBuilder(
            project_root=self.project,
            run_dir=self.run_dir,
            base_sha=self.base,
            task_ids=["task-1"],
            changed_paths=["src/app.py"],
            round_no=round_no,
        ).build()

    def review(self, gateway, bundle, **overrides):
        params = {
            "spec_doc": str(self.spec),
            "standards_doc": str(self.standards),
            "objective": "完成 value 调整",
            "acceptance_criteria": ["AC-001"],
            "dimension_results": all_dimensions(),
            "test_status": "passed",
            "test_evidence_ids": [self.test_record.evidence_id],
        }
        params.update(overrides)
        return ReviewService(gateway, evidence_store=self.store).review(bundle, **params)

    def test_two_axes_use_fresh_contexts_and_write_raw_evidence(self):
        gateway = DeterministicGateway()
        bundle = self.make_bundle()

        def spec_response(context):
            context["spec_private_conclusion"] = "spec-secret"
            return json.dumps(
                {
                    "review_type": "spec",
                    "bundle_id": context["bundle_id"],
                    "findings": [],
                    "summary": "spec passed",
                }
            )

        gateway.responses["spec"] = spec_response
        verdict = self.review(gateway, bundle)

        self.assertEqual(verdict.status, "passed")
        self.assertTrue(verdict.overall_passed)
        self.assertEqual(verdict.exit_code, 0)
        self.assertEqual([call[0] for call in gateway.calls], ["spec", "standards"])
        spec_context = gateway.calls[0][2]
        standards_context = gateway.calls[1][2]
        self.assertEqual(spec_context["review_type"], "spec")
        self.assertEqual(standards_context["review_type"], "standards")
        self.assertNotIn("spec_private_conclusion", standards_context)
        self.assertNotIn("findings", standards_context)
        self.assertNotEqual(id(spec_context), id(standards_context))
        self.assertEqual(len(gateway.context_ids["spec"]), 1)
        self.assertEqual(len(gateway.context_ids["standards"]), 1)

        records = [
            record for record in self.store.list_records()
            if record.stage == "review"
        ]
        self.assertEqual(len(records), 2)
        self.assertEqual({record.metadata["review_type"] for record in records},
                         {"spec", "standards"})
        for record in records:
            raw = self.store.resolve_record_output(record).read_text(encoding="utf-8")
            self.assertIn(context_bundle_id(bundle), raw)
        bundle_dir = self.run_dir / "evidence" / "review" / bundle.bundle_id
        self.assertTrue((bundle_dir / "verdict.json").is_file())
        self.assertTrue((bundle_dir / "summary.md").is_file())
        self.assertEqual(len(verdict.evidence_ids), 2)

    def test_bad_json_retries_once_then_unverifiable(self):
        gateway = DeterministicGateway({"spec": "not json at all"})
        bundle = self.make_bundle()
        verdict = self.review(gateway, bundle)

        self.assertEqual(verdict.status, "unverifiable")
        self.assertFalse(verdict.overall_passed)
        self.assertEqual(verdict.exit_code, EXIT_FAILED)
        self.assertEqual(verdict.error_code, "review_unverifiable")
        # 两轴互不短路：spec 重试两次失败后，standards 仍独立执行一次。
        self.assertEqual([call[0] for call in gateway.calls],
                         ["spec", "spec", "standards"])
        self.assertEqual(self.review_evidence_count(), 3)

    def test_wrong_review_type_is_rejected_and_retry_can_succeed(self):
        bundle = self.make_bundle()
        valid = json.dumps(
            {"review_type": "spec", "bundle_id": bundle.bundle_id, "findings": []}
        )
        bad = json.dumps(
            {
                "review_type": "standards",
                "bundle_id": bundle.bundle_id,
                "findings": [],
            }
        )
        gateway = DeterministicGateway()
        responses = [bad, valid]

        def responder(context):
            return responses.pop(0)

        gateway.responses["spec"] = responder
        verdict = self.review(gateway, bundle)
        self.assertEqual(verdict.status, "passed")
        self.assertEqual(len(gateway.calls), 3)
        self.assertEqual(gateway.calls[0][0], "spec")
        self.assertEqual(gateway.calls[1][0], "spec")
        self.assertEqual(gateway.calls[2][0], "standards")

    def test_p1_blocks_and_p2_p3_do_not(self):
        bundle = self.make_bundle()

        def p1(context):
            return json.dumps(
                {
                    "review_type": "spec",
                    "bundle_id": context["bundle_id"],
                    "findings": [
                        {
                            "finding_id": "spec-001",
                            "severity": "P1",
                            "confidence": "high",
                            "category": "missing_ac",
                            "title": "AC 未实现",
                            "description": "缺少 AC-001",
                            "suggested_fix": "恢复目标行为",
                            "file": "src/app.py",
                            "line_start": 1,
                            # Agent 自报 fixed/历史轮次不能绕过阻断。
                            "status": "fixed",
                            "first_seen_round": 99,
                        }
                    ],
                }
            )

        gateway = DeterministicGateway({"spec": p1})
        verdict = self.review(gateway, bundle)
        self.assertEqual(verdict.status, "failed")
        self.assertEqual(verdict.blocking_count, 1)
        self.assertFalse(verdict.overall_passed)
        self.assertEqual(verdict.exit_code, EXIT_FAILED)
        self.assertEqual(verdict.findings[0]["status"], "open")
        self.assertEqual(verdict.findings[0]["first_seen_round"], bundle.round)

        def low_severity(context):
            severity = "P2" if context["review_type"] == "spec" else "P3"
            return json.dumps(
                {
                    "review_type": context["review_type"],
                    "bundle_id": context["bundle_id"],
                    "findings": [
                        {
                            "severity": severity,
                            "category": "maintainability",
                            "title": "改进建议",
                            "description": "非阻断建议",
                            "file": "src/app.py",
                        }
                    ],
                }
            )

        low_gateway = DeterministicGateway()
        low_gateway.responses["spec"] = low_severity
        low_gateway.responses["standards"] = low_severity
        low_verdict = self.review(
            low_gateway, self.make_bundle(round_no=2), reuse=False
        )
        self.assertEqual(low_verdict.status, "passed")
        self.assertEqual(low_verdict.blocking_count, 0)
        self.assertEqual(low_verdict.p2_count, 1)
        self.assertEqual(low_verdict.p3_count, 1)
        self.assertTrue(low_verdict.overall_passed)

    def test_missing_spec_waits_and_explicit_na_is_recorded(self):
        gateway = DeterministicGateway()
        bundle = self.make_bundle()
        waiting = self.review(gateway, bundle, spec_doc=None)
        self.assertEqual(waiting.status, "waiting_for_user")
        self.assertEqual(waiting.exit_code, EXIT_WAITING)
        self.assertEqual(waiting.axes["spec"]["status"], "na_pending")
        self.assertFalse(waiting.overall_passed)
        self.assertEqual([call[0] for call in gateway.calls], ["standards"])

        approved = self.review(
            gateway,
            bundle,
            spec_doc=None,
            spec_na_reason="本任务仅修改内部数值，无独立 Spec 文档",
            approved_by="test-user",
        )
        self.assertEqual(approved.status, "passed_with_approved_na")
        self.assertTrue(approved.overall_passed)
        self.assertEqual(approved.axes["spec"]["status"], "not_applicable")
        self.assertEqual(
            approved.na_approvals["spec"]["reason"],
            "本任务仅修改内部数值，无独立 Spec 文档",
        )
        self.assertEqual(approved.na_approvals["spec"]["approved_by"], "test-user")

        approved_again = self.review(
            gateway,
            self.make_bundle(round_no=2),
            spec_doc=None,
            spec_na_reason="本任务仅修改内部数值，无独立 Spec 文档",
            approved_by="test-user",
            approved_at="2026-12-04T00:00:00+00:00",
        )
        self.assertTrue(approved_again.reused)

        reason_only = self.review(
            gateway,
            self.make_bundle(round_no=3),
            spec_doc=None,
            spec_na_reason="显式参数确认无独立 Spec",
            reuse=False,
        )
        self.assertEqual(reason_only.status, "passed_with_approved_na")
        self.assertEqual(
            reason_only.na_approvals["spec"]["approval_source"],
            "explicit_na_reason",
        )

    def test_dimension_fail_and_critical_unverifiable_block(self):
        gateway = DeterministicGateway()
        dimensions = all_dimensions()
        dimensions[0]["status"] = "fail"
        verdict = self.review(gateway, self.make_bundle(), dimension_results=dimensions)
        self.assertEqual(verdict.status, "failed")
        self.assertGreaterEqual(verdict.dimension_blocking_count, 1)
        self.assertFalse(verdict.overall_passed)

        dimensions = all_dimensions()
        dimensions[1]["status"] = "unverifiable"
        unverifiable = self.review(
            gateway, self.make_bundle(round_no=2), dimension_results=dimensions
        )
        self.assertEqual(unverifiable.status, "unverifiable")
        self.assertFalse(unverifiable.overall_passed)

    def test_same_diff_and_document_hashes_reuse_verdict(self):
        gateway = DeterministicGateway()
        first = self.review(gateway, self.make_bundle(round_no=1))
        self.assertFalse(first.reused)
        self.assertEqual(len(gateway.calls), 2)

        second_bundle = self.make_bundle(round_no=2)
        second = self.review(gateway, second_bundle)
        self.assertTrue(second.reused)
        self.assertEqual(second.reused_from, first.bundle_id)
        self.assertEqual(len(gateway.calls), 2)
        self.assertEqual(second.diff_hash, first.diff_hash)
        self.assertEqual(second.spec_hash, first.spec_hash)
        self.assertEqual(second.standards_hash, first.standards_hash)

    def test_tampered_passed_verdict_cannot_be_reused_without_raw_evidence(self):
        """旧 verdict.json 的 passed/axes/findings 不可信；原始证据被篡改后必须重审。"""
        gateway = DeterministicGateway()
        first_bundle = self.make_bundle(round_no=1)
        first = self.review(gateway, first_bundle)
        self.assertTrue(first.overall_passed)
        verdict_path = self.run_dir / first.metadata["bundle_dir"] / "verdict.json"
        tampered = read_json(verdict_path)
        tampered.update(
            {
                "status": "passed",
                "overall_passed": True,
                "exit_code": 0,
                "error_code": "",
                "blocking_count": 0,
            }
        )
        write_json_atomic(verdict_path, tampered)

        # 删除一条原始 axis 输出，使旧 verdict 的 raw evidence 无法重建。
        axis_records = [
            record for record in self.store.list_records()
            if record.stage == "review" and record.kind == "review-spec"
        ]
        self.assertEqual(len(axis_records), 1)
        output_path = self.store.resolve_record_output(axis_records[0])
        output_path.unlink()

        second = self.review(gateway, self.make_bundle(round_no=2))

        self.assertFalse(second.reused)
        self.assertEqual(len(gateway.calls), 4)
        self.assertTrue(second.overall_passed)
        self.assertEqual(second.blocking_count, 0)

    def test_tampered_verdict_cannot_hide_raw_blocking_finding(self):
        """旧 verdict 改成 passed 也不能隐藏原始输出中的 P1；应重算为 failed。"""
        finding = {
            "finding_id": "f-raw-p1",
            "severity": "P1",
            "category": "missing_ac",
            "title": "原始证据中的阻断问题",
            "description": "AC-001 未实现",
            "suggested_fix": "实现 AC-001",
            "file": "src/app.py",
            "line_start": 1,
            "confidence": "high",
        }
        def spec_response(context):
            payload = {
                "review_type": "spec",
                "bundle_id": context["bundle_id"],
                "findings": [finding],
                "summary": "spec raw blocked",
            }
            return json.dumps(payload, ensure_ascii=False)

        gateway = DeterministicGateway(responses={"spec": spec_response})
        first = self.review(gateway, self.make_bundle(round_no=1))
        self.assertFalse(first.overall_passed)
        verdict_path = self.run_dir / first.metadata["bundle_dir"] / "verdict.json"
        tampered = read_json(verdict_path)
        tampered.update(
            {
                "status": "passed",
                "overall_passed": True,
                "exit_code": 0,
                "error_code": "",
                "findings": [],
                "blocking_count": 0,
                "p1_count": 0,
            }
        )
        write_json_atomic(verdict_path, tampered)

        second = self.review(gateway, self.make_bundle(round_no=2))

        self.assertTrue(second.reused)
        self.assertFalse(second.overall_passed)
        self.assertEqual(second.status, "failed")
        self.assertEqual(second.blocking_count, 1)
        self.assertEqual(second.findings[0]["finding_id"], "f-raw-p1")

    def test_optional_dimensions_and_fake_test_evidence(self):
        gateway = DeterministicGateway()
        optional_dimensions = self.review(
            gateway,
            self.make_bundle(),
            dimension_results=None,
            reuse=False,
        )
        self.assertEqual(optional_dimensions.status, "passed")
        self.assertEqual(optional_dimensions.dimensions, [])

        empty_dimensions = self.review(
            gateway,
            self.make_bundle(round_no=2),
            dimension_results={},
        )
        self.assertEqual(empty_dimensions.status, "unverifiable")
        self.assertEqual(len(empty_dimensions.dimensions), 6)
        self.assertTrue(all(item["status"] == "unverifiable"
                            for item in empty_dimensions.dimensions))

        fake_test = self.review(
            gateway,
            self.make_bundle(round_no=3),
            dimension_results=all_dimensions(),
            test_status="passed",
            test_evidence_ids=["ev-999999"],
        )
        self.assertEqual(fake_test.status, "unverifiable")
        self.assertFalse(fake_test.overall_passed)

    def test_finding_fingerprint_normalizes_file_and_type(self):
        base = dict(
            severity="P2",
            category="documentation",
            title="标题",
            description="说明",
            suggested_fix="修复",
        )
        one = ReviewFinding(review_type="spec", file="./src/app.py", **base)
        two = ReviewFinding(review_type="spec", file="src/app.py", **base)
        other_axis = ReviewFinding(review_type="standards", file="src/app.py", **base)
        self.assertEqual(one.fingerprint(), two.fingerprint())
        self.assertNotEqual(one.fingerprint(), other_axis.fingerprint())


def context_bundle_id(bundle):
    """返回 bundle 标识，避免测试直接依赖私有字段。"""
    return bundle.bundle_id


if __name__ == "__main__":
    unittest.main(verbosity=2)
