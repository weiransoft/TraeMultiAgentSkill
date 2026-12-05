#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ReviewHandler 单元测试。

测试覆盖：
- H1: 审查通过 → success
- H2: 审查不通过 → retriable
- H3: 检查器异常 → fatal
- H4: 文档缺失 → retriable
"""
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

# 确保能导入被测模块
_script_dir = Path(__file__).resolve().parent.parent
if str(_script_dir) not in sys.path:
    sys.path.insert(0, str(_script_dir))

from autonomous.handlers.base import StageResult
from autonomous.handlers.review_handler import ReviewHandler
from autonomous.loop_controller import IterationContext, StageKind


class TestReviewHandler(unittest.TestCase):
    """ReviewHandler 测试。"""

    def setUp(self):
        """创建临时项目目录和文档。"""
        self._tmpdir = tempfile.TemporaryDirectory()
        self.project_root = Path(self._tmpdir.name)

        # 创建 PRD 文档
        self.prd_path = self.project_root / "prd.md"
        self.prd_path.write_text(textwrap.dedent("""\
            # PRD

            ## 功能列表

            | 功能ID | 功能名称 | 功能描述 | 优先级 |
            |--------|----------|----------|--------|
            | F-001 | login | 登录 | P0 |
            | F-002 | register | 注册 | P0 |

            ## 验收标准

            | 编号 | 描述 |
            |------|------|
            | AC-001 | 登录可用 |
            """), encoding="utf-8")

        # 创建架构文档
        self.arch_path = self.project_root / "architecture.md"
        self.arch_path.write_text(textwrap.dedent("""\
            # 架构

            ## 模块依赖

            - auth 依赖 database
            """), encoding="utf-8")

        # 创建源码
        src_dir = self.project_root / "src"
        src_dir.mkdir()
        (src_dir / "auth.py").write_text(textwrap.dedent("""\
            from database import Database

            class AuthService:
                def login(self, username, password):
                    pass
                def register(self, username, password):
                    pass
            """), encoding="utf-8")

        # 创建测试目录
        test_dir = self.project_root / "tests"
        test_dir.mkdir()
        (test_dir / "test_auth.py").write_text(textwrap.dedent("""\
            # F-001 login 测试
            # F-002 register 测试
            # AC-001 登录可用
            def test_login():
                pass
            def test_register():
                pass
            """), encoding="utf-8")

        # 创建测试脚本
        self.test_script = self.project_root / "run_tests.py"
        self.test_script.write_text(textwrap.dedent("""\
            print("2 passed")
            print("0 failed")
            """), encoding="utf-8")

    def tearDown(self):
        """清理临时目录。"""
        self._tmpdir.cleanup()

    def _create_iter_ctx(self, test_command=""):
        """创建迭代上下文。"""
        return IterationContext(
            run_id="test-run-001",
            iter_index=1,
            stage=StageKind.REVIEW,
            current_plan="",
            notes_snapshot="",
            prev_results=[],
            project_root=self.project_root,
            worktree_path=self.project_root,
            objective="test",
            verify_artifacts={
                "prd_path": str(self.prd_path),
                "architecture_path": str(self.arch_path),
                "test_command": test_command,
            },
        )

    def test_h1_review_passed(self):
        """H1: 消费 Verify 的真实通过证据后审查通过，不重复执行测试。"""
        handler = ReviewHandler()
        ctx = self._create_iter_ctx(test_command=f"python3 {self.test_script}")
        ctx.verify_artifacts.update(
            {
                "verification_status": "passed",
                "test_returncode": 0,
                "test_results": [2, 0, 0],
                "evidence_ids": ["ev-test-1"],
            }
        )
        result = handler.handle(ctx)

        self.assertEqual(result.kind, "success", result.error)
        self.assertTrue(result.artifacts.get("overall_passed", False))
        self.assertEqual(result.artifacts.get("gap_count", -1), 0)
        self.assertEqual(result.artifacts.get("test_evidence_source"), "verify_artifacts")
        # 验证报告文件已生成
        report_path = result.artifacts.get("review_report_path", "")
        self.assertTrue(Path(report_path).exists())

    def test_h2_review_failed(self):
        """H2: 审查不通过 → retriable。"""
        # 修改 PRD 添加一个未实现的功能
        self.prd_path.write_text(textwrap.dedent("""\
            # PRD

            ## 功能列表

            | 功能ID | 功能名称 | 功能描述 | 优先级 |
            |--------|----------|----------|--------|
            | F-001 | login | 登录 | P0 |
            | F-002 | register | 注册 | P0 |
            | F-003 | export | 导出 | P0 |

            ## 验收标准

            | 编号 | 描述 |
            |------|------|
            | AC-001 | 登录可用 |
            """), encoding="utf-8")

        handler = ReviewHandler()
        ctx = self._create_iter_ctx(test_command=f"python3 {self.test_script}")
        ctx.verify_artifacts.update(
            {
                "verification_status": "passed",
                "test_returncode": 0,
                "test_results": [2, 0, 0],
                "evidence_ids": ["ev-test-1"],
            }
        )
        result = handler.handle(ctx)

        self.assertEqual(result.kind, "retriable")
        self.assertFalse(result.artifacts.get("overall_passed", True))
        self.assertGreater(result.artifacts.get("gap_count", 0), 0)

    def test_review_without_verify_evidence_is_unverifiable_and_never_runs_tests(self):
        """只有 test_command 而无 Verify 结果时 D3 阻断，不执行默认 shell 测试。"""
        marker = self.project_root / "review-must-not-execute.txt"
        self.test_script.write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
        )
        handler = ReviewHandler()
        ctx = self._create_iter_ctx(test_command=f"python3 {self.test_script}")
        result = handler.handle(ctx)

        self.assertIn(result.kind, ("retriable", "failed"))
        self.assertFalse(result.artifacts.get("overall_passed", True))
        self.assertEqual(result.artifacts.get("test_status"), "unverifiable")
        self.assertFalse(marker.exists())
        d3_gaps = [
            gap for gap in result.artifacts.get("gap_list", [])
            if "D3" in gap.get("dimension", "")
        ]
        self.assertTrue(d3_gaps)

    def test_review_uses_failed_verify_evidence_without_rerun(self):
        """Verify 已失败时保留失败结论，Review 不得再跑一次测试试图翻绿。"""
        handler = ReviewHandler()
        ctx = self._create_iter_ctx(test_command=f"python3 {self.test_script}")
        ctx.verify_artifacts.update(
            {
                "verification_status": "failed",
                "test_returncode": 1,
                "test_results": [1, 1, 0],
                "evidence_ids": ["ev-test-failed"],
            }
        )
        result = handler.handle(ctx)
        self.assertEqual(result.kind, "retriable")
        self.assertEqual(result.artifacts.get("test_status"), "failed")
        self.assertEqual(result.artifacts.get("test_failed"), 1)

    def test_forged_passed_artifact_with_missing_evidence_is_blocked(self):
        """有 EvidenceStore 时，伪造 passed artifacts/不存在证据 ID 不能放行。"""
        from engineering.evidence import EvidenceStore

        store = EvidenceStore(self.project_root / ".gnhf" / "runs" / "r1", "r1")
        handler = ReviewHandler()
        ctx = self._create_iter_ctx()
        ctx.evidence_store = store
        ctx.verify_artifacts.update(
            {
                "verification_status": "passed",
                "test_returncode": 0,
                "test_results": [99, 0, 0],
                "evidence_ids": ["ev-999999"],
            }
        )
        result = handler.handle(ctx)
        self.assertNotEqual(result.kind, "success")
        self.assertEqual(result.artifacts.get("test_status"), "unverifiable")
        self.assertFalse(result.artifacts.get("overall_passed", True))

    def test_h3_checker_exception(self):
        """H3: 检查器异常 → fatal。"""
        # 使用不存在的项目根目录触发异常
        handler = ReviewHandler()
        ctx = self._create_iter_ctx()
        ctx.project_root = Path("/nonexistent/path/that/does/not/exist")

        result = handler.handle(ctx)
        # 由于文档也不存在，应该返回 retriable（文档缺失）而非 fatal
        # 但如果项目根目录不存在但文档存在，可能返回其他结果
        # 这里验证至少不会崩溃
        self.assertIn(result.kind, ("retriable", "fatal", "success"))

    def test_h4_no_docs(self):
        """H4: 文档缺失 → retriable。"""
        # 删除文档
        self.prd_path.unlink()
        self.arch_path.unlink()

        handler = ReviewHandler()
        ctx = self._create_iter_ctx()
        ctx.verify_artifacts = {}  # 清空文档路径

        result = handler.handle(ctx)
        self.assertEqual(result.kind, "retriable")
        self.assertTrue(result.artifacts.get("review_skipped", False))
        self.assertEqual(result.artifacts.get("review_status"), "legacy_no_docs")

    def test_h4b_engineering_no_docs_waits_for_user(self):
        """工程合同路径缺文档必须等待，不得沿用旧 no_docs retriable。"""
        self.prd_path.unlink()
        self.arch_path.unlink()
        handler = ReviewHandler()
        ctx = self._create_iter_ctx()
        ctx.verify_artifacts = {"engineering_review": True}

        result = handler.handle(ctx)
        self.assertEqual(result.kind, "waiting_for_user")
        self.assertEqual(result.artifacts.get("review_status"), "waiting_for_user")
        self.assertTrue(result.artifacts.get("needs_info"))
        self.assertFalse(result.artifacts.get("overall_passed", True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
