#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文档对照代码审查阶段 Handler。

职责：
1. 收集阶段 1-7 的文档产出路径
2. 调用 DocCodeConsistencyChecker 执行六大维度检查
3. 生成审查报告文件
4. 根据审查结果返回 StageResult
   - 全部通过 → success
   - 有缺口 → retriable（回退到 dev 修复）
   - 检查器异常 → fatal
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Optional

# 确保能导入上层模块
_script_dir = Path(__file__).resolve().parent
_scripts_dir = _script_dir.parent.parent
if str(_scripts_dir) not in sys.path:
    sys.path.insert(0, str(_scripts_dir))

from autonomous.handlers.base import StageHandler, StageResult
from doc_code_consistency_checker import DocCodeConsistencyChecker, ConsistencyReport

if TYPE_CHECKING:
    from autonomous.loop_controller import IterationContext


class ReviewHandler(StageHandler):
    """文档对照代码审查阶段 Handler。

    行为：
    1. 从迭代上下文中获取项目根目录和文档路径
    2. 调用 DocCodeConsistencyChecker 执行六大维度检查
    3. 将审查报告写入文件
    4. 返回 StageResult：
       - 全部通过 → success
       - 有缺口 → retriable（回退到 dev 修复）
       - 检查器异常 → fatal
    """

    name = "review"
    kind = "review"

    def do_handle(self, iter_ctx: "IterationContext") -> StageResult:
        """执行文档对照代码审查。

        Args:
            iter_ctx: 迭代上下文，包含项目根目录、文档路径等信息

        Returns:
            StageResult: 审查结果
        """
        project_root = iter_ctx.project_root

        # 收集文档路径
        doc_paths = self._collect_doc_paths(project_root, iter_ctx)

        # 检查是否有可用文档。新工程合同下缺少 Spec/必要审查输入必须等待
        # 用户；只有显式 legacy 调用保留旧 no_docs retriable 行为。
        available_docs = {k: v for k, v in doc_paths.items() if v and v.exists()}
        engineering_mode = bool(
            getattr(iter_ctx, "evidence_store", None) is not None
            or (iter_ctx.verify_artifacts or {}).get("engineering_review")
        )
        if not available_docs:
            if not engineering_mode:
                return StageResult(
                    kind="retriable",
                    summary="文档对照审查跳过：未找到任何设计文档（PRD/架构/SPEC/测试计划）",
                    artifacts={"review_skipped": True, "reason": "no_docs", "review_status": "legacy_no_docs"},
                    error="未找到设计文档，无法执行文档对照审查",
                )
            return StageResult(
                kind="waiting_for_user",
                summary="缺少 Spec/设计文档，不能执行工程评审；请提供文档或显式 N/A 批准",
                artifacts={
                    "review_skipped": True,
                    "reason": "missing_review_input",
                    "review_status": "waiting_for_user",
                    "needs_info": ["请提供 Spec/设计文档，或显式批准对应审查轴 N/A"],
                    "overall_passed": False,
                },
                error="missing_review_input",
            )

        # 只消费 Verify 已产生的真实测试证据。Review 不允许自行执行测试，
        # 否则 pytest||unittest 可能掩盖前一次失败，或在 D4 重复跑测试。
        test_command = self._get_test_command(iter_ctx)
        test_evidence = self._get_verify_test_evidence(iter_ctx)

        # 构造检查器并执行静态检查；D3/D4 使用上面的 Verify 结果。
        try:
            checker = DocCodeConsistencyChecker(
                project_root=project_root,
                doc_paths=available_docs,
                test_command=test_command,
                test_timeout_sec=600.0,
                test_evidence=test_evidence,
            )
            report = checker.check_all()
        except Exception as e:
            return StageResult(
                kind="fatal",
                summary=f"文档对照审查异常: {type(e).__name__}: {e}",
                error=traceback.format_exc(),
            )

        # 生成审查报告文件
        report_path = self._write_report(project_root, report)

        # 构建 artifacts
        artifacts = {
            "review_report_path": str(report_path),
            "overall_passed": report.overall_passed,
            "gap_count": len(report.gap_list),
            "gap_list": [
                {
                    "dimension": g.dimension,
                    "description": g.description,
                    "feature_id": g.feature_id,
                    "priority": g.priority,
                    "suggestion": g.suggestion,
                }
                for g in report.gap_list
            ],
            "feature_total": len(report.feature_checks),
            "feature_implemented": sum(1 for f in report.feature_checks if f.status == "implemented"),
            "integration_total": len(report.integration_checks),
            "integration_connected": sum(1 for i in report.integration_checks if i.status == "connected"),
            "test_passed": report.test_result.passed if report.test_result else 0,
            "test_failed": report.test_result.failed if report.test_result else 0,
            "test_status": report.test_result.status if report.test_result else "unverifiable",
            "test_returncode": report.test_result.returncode if report.test_result else None,
            "test_evidence_ids": list(report.test_result.evidence_ids) if report.test_result else [],
            "test_evidence_source": (
                "verify_artifacts" if test_evidence else "missing_verify_evidence"
            ),
            "todo_total": len(report.todo_items),
            "todo_unimplemented": sum(1 for t in report.todo_items if not t.has_implementation),
            "deviation_count": len(report.deviation_items),
        }

        # 根据审查结果返回 StageResult
        if report.overall_passed:
            return StageResult(
                kind="success",
                summary=f"文档对照审查通过：{artifacts['feature_implemented']}/{artifacts['feature_total']} 功能已实现，"
                       f"测试 {artifacts['test_passed']} passed / {artifacts['test_failed']} failed，"
                       f"无 TODO/FIXME 残留，无文档偏离",
                artifacts=artifacts,
            )
        else:
            # 构建缺口摘要
            gap_summary = self._build_gap_summary(report)
            return StageResult(
                kind="retriable",
                summary=f"文档对照审查不通过：{len(report.gap_list)} 个缺口\n{gap_summary}",
                artifacts=artifacts,
                error=gap_summary,
            )

    def _collect_doc_paths(
        self, project_root: Path, iter_ctx: "IterationContext"
    ) -> Dict[str, Path]:
        """收集设计文档路径。

        搜索项目根目录下的常见文档位置：
        - docs/ 目录
        - 项目根目录的 .md 文件
        - artifacts/ 目录

        Args:
            project_root: 项目根目录
            iter_ctx: 迭代上下文

        Returns:
            Dict[str, Path]: 文档类型到路径的映射
        """
        doc_paths: Dict[str, Path] = {}

        # 从 verify_artifacts 中获取文档路径（如果前序阶段已产出）
        if iter_ctx.verify_artifacts:
            for key in ("prd_path", "architecture_path", "spec_path", "test_plan_path"):
                path_str = iter_ctx.verify_artifacts.get(key, "")
                if path_str:
                    p = Path(path_str)
                    doc_type = key.replace("_path", "")
                    doc_paths[doc_type] = p

        # 自动搜索常见文档位置
        search_dirs = [
            project_root / "docs",
            project_root / "doc",
            project_root / "artifacts",
            project_root,
        ]

        # 文档类型关键词映射
        type_keywords = {
            "prd": ["prd", "需求", "requirement", "产品需求"],
            "architecture": ["architecture", "架构", "arch", "设计"],
            "spec": ["spec", "规格", "specification"],
            "test_plan": ["test_plan", "测试计划", "test-plan", "测试方案"],
        }

        for search_dir in search_dirs:
            if not search_dir.exists() or not search_dir.is_dir():
                continue
            for md_file in search_dir.glob("*.md"):
                file_name_lower = md_file.name.lower()
                for doc_type, keywords in type_keywords.items():
                    if doc_type in doc_paths and doc_paths[doc_type].exists():
                        continue  # 已找到，跳过
                    if any(kw in file_name_lower for kw in keywords):
                        doc_paths[doc_type] = md_file
                        break

        return doc_paths

    def _get_test_command(self, iter_ctx: "IterationContext") -> str:
        """返回 Verify 实际使用的命令，仅用于报告，不再提供默认执行命令。"""
        artifacts = iter_ctx.verify_artifacts or {}
        return str(artifacts.get("test_command", "") or "")

    def _get_verify_test_evidence(self, iter_ctx: "IterationContext") -> Dict[str, object]:
        """从 Verify artifacts 构造 D3 所需的最小真实证据摘要。

        支持 ``test_results=[passed, failed, skipped]`` 以及已解析的
        passed/failed/total 字段。只有显式 verification_status 与 returncode
        会被传递；DocChecker 会再次检查 rc、失败数和测试总数。缺少这些
        输入时返回空字典，D3 因此为 unverifiable。
        """
        artifacts = dict(iter_ctx.verify_artifacts or {})
        if not artifacts:
            return {}
        raw_results = artifacts.get("test_results")
        passed = artifacts.get("test_passed", artifacts.get("passed"))
        failed = artifacts.get("test_failed", artifacts.get("failed"))
        skipped = artifacts.get("test_skipped", artifacts.get("skipped"))
        if isinstance(raw_results, (list, tuple)) and len(raw_results) >= 3:
            passed, failed, skipped = raw_results[0], raw_results[1], raw_results[2]
        total = artifacts.get("tests_total", artifacts.get("total"))
        if total is None:
            try:
                total = int(passed or 0) + int(failed or 0) + int(skipped or 0)
            except (TypeError, ValueError):
                total = 0
        evidence_ids = artifacts.get("test_evidence_ids") or artifacts.get("evidence_ids") or []
        if isinstance(evidence_ids, str):
            evidence_ids = [evidence_ids]
        evidence_ids = list(evidence_ids or [])
        store = getattr(iter_ctx, "evidence_store", None)
        if store is not None and evidence_ids:
            # artifacts 是阶段摘要而非可信根。存在 EvidenceStore 时，必须
            # 逐项核对真实 test 证据及其 metadata；伪造一个 passed artifact
            # 或不存在的 evidence_id 不能让 D3 放行。
            try:
                records = {
                    record.evidence_id: record
                    for record in store.list_records()
                    if record.kind == "test"
                }
                selected = [records.get(str(eid)) for eid in evidence_ids]
                if any(record is None for record in selected):
                    return {
                        "status": "unverifiable",
                        "returncode": None,
                        "passed": 0,
                        "failed": 0,
                        "skipped": 0,
                        "total": 0,
                        "evidence_ids": evidence_ids,
                        "output_tail": "引用的 Verify test evidence 不存在或不是 test 类型",
                    }
                latest = selected[-1]
                metadata = latest.metadata
                passed = metadata.get("passed", passed)
                failed = metadata.get("failed", failed)
                skipped = metadata.get("skipped", skipped)
                total = metadata.get("total", total)
                returncode = latest.returncode
                if latest.status != "passed" or returncode != 0:
                    status = "failed" if latest.status == "failed" else "unverifiable"
                else:
                    status = "passed"
                output_path = store.resolve_record_output(latest)
                output_tail = output_path.read_text(
                    encoding="utf-8", errors="replace"
                )[-12000:]
            except Exception as exc:
                return {
                    "status": "unverifiable",
                    "returncode": None,
                    "passed": 0,
                    "failed": 0,
                    "skipped": 0,
                    "total": 0,
                    "evidence_ids": evidence_ids,
                    "output_tail": f"Verify 证据读取/校验失败: {type(exc).__name__}: {exc}",
                }
        returncode = artifacts.get("test_returncode", artifacts.get("returncode")) if store is None else returncode
        status = artifacts.get("verification_status", artifacts.get("test_status")) if store is None else status
        if not status and returncode is not None:
            # 仅有 rc 不能证明测试数量，保留为 unverifiable；不能因为 rc=0
            # 就自行推断 passed。
            status = "unverifiable"
        return {
            "status": status or "unverifiable",
            "returncode": returncode,
            "passed": passed or 0,
            "failed": failed or 0,
            "skipped": skipped or 0,
            "total": total or 0,
            "output_tail": artifacts.get("test_output_tail", ""),
            "duration_sec": artifacts.get("test_duration_sec", 0.0),
            "evidence_ids": list(evidence_ids or []),
        }

    def _write_report(self, project_root: Path, report: ConsistencyReport) -> Path:
        """将审查报告写入文件。

        Args:
            project_root: 项目根目录
            report: 一致性检查报告

        Returns:
            Path: 报告文件路径
        """
        # 构造检查器以使用其报告生成方法
        checker = DocCodeConsistencyChecker(project_root=project_root)
        report_md = checker.generate_report(report)

        # 写入文件
        report_dir = project_root / "docs" / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"{report.project_name}-DOC-CODE-REVIEW-REPORT.md"
        report_path.write_text(report_md, encoding="utf-8")
        return report_path

    @staticmethod
    def _build_gap_summary(report: ConsistencyReport) -> str:
        """构建缺口摘要文本。

        Args:
            report: 一致性检查报告

        Returns:
            str: 缺口摘要文本
        """
        if not report.gap_list:
            return ""
        lines = ["缺口清单："]
        for idx, gap in enumerate(report.gap_list[:20], 1):  # 最多显示前 20 条
            lines.append(f"  {idx}. [{gap.priority}] {gap.dimension}: {gap.description}")
        if len(report.gap_list) > 20:
            lines.append(f"  ...（共 {len(report.gap_list)} 个缺口）")
        return "\n".join(lines)


__all__ = ["ReviewHandler"]
