"""VerifyHandler - 验证阶段：跑测试 + 安全分析 + Ponytail 债务检测。

行为（v2 修订：新增 Ponytail 债务检测 + 红线违规检测 + 空 diff 检测）：
1. 执行 test_command（LoopConfig.test_command）
2. 收集 diff stats（GitDriver.diff_stats）
3. 简单安全检查（敏感关键词扫描）
4. 【新增】Ponytail 债务台账检测（no_trigger 项 ≥ 3 即中止）
5. 【新增】红线违规检测（调用 PonytailRulesetEngine.get_red_lines）
6. 【新增】空 diff 检测（dev 阶段产出为空时跳过 fix，进入下一轮）
7. 返回 StageResult
"""
from __future__ import annotations

import logging
import re
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from autonomous.handlers.base import StageHandler, StageResult


class VerifyStageResult(StageResult):
    """Verify 专用结果：携带稳定错误码，不改变通用 StageResult 合同。"""

    def __init__(self, *args, error_code: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self.error_code = error_code


if TYPE_CHECKING:
    from autonomous.loop_controller import IterationContext
    from ponytail.ruleset import PonytailRulesetEngine


class VerifyHandler(StageHandler):
    """验证阶段 handler（v2 修订：新增 Ponytail 债务检测 + 红线检测 + 空 diff 检测）。

    行为：
    1. 执行 test_command（LoopConfig.test_command）
    2. 收集 diff stats（GitDriver.diff_stats）
    3. 简单安全检查（敏感关键词扫描）
    4. 【新增】Ponytail 债务台账检测（no_trigger 项 ≥ 3 即中止）
    5. 【新增】红线违规检测（调用 PonytailRulesetEngine.get_red_lines）
    6. 【新增】空 diff 检测（dev 阶段产出为空时跳过 fix，进入下一轮）
    7. 返回 StageResult
    """

    name = "verify"
    kind = "verify"

    # 敏感模式（简单的内置安全检查）
    _SENSITIVE_PATTERNS = [
        (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS Access Key"),
        (re.compile(r"sk-[A-Za-z0-9]{32,}"), "OpenAI/Anthropic API Key"),
        (re.compile(r"ghp_[A-Za-z0-9]{36,}"), "GitHub Personal Access Token"),
        (re.compile(r"password\s*=\s*['\"][^'\"]{8,}['\"]"), "hardcoded password"),
    ]

    # Ponytail 债务 no_trigger 阈值（架构师评审 P0：ultra 模式下 ≥ 3 即中止）
    _DEBT_NO_TRIGGER_THRESHOLD = 3

    def __init__(
        self,
        git_driver=None,
        test_command: str = "python3 -m unittest discover -s tests -p 'test_*.py'",
        security_analyzer: str = "builtin",
        test_timeout_sec: float = 600.0,
        ponytail_engine: "Optional[PonytailRulesetEngine]" = None,
        debt_collector=None,
        project_root: Optional[str] = None,
        smart_confirmation=None,
        evidence_store=None,
        approve_no_tests: str = "",
        tasklist_id: str = "",
    ):
        """构造 VerifyHandler。

        Args:
            git_driver: GitDriver 实例
            test_command: 测试命令
            security_analyzer: 安全分析器名称
            test_timeout_sec: 测试超时
            ponytail_engine: Ponytail 决策梯引擎实例（None 则不检测红线）
            debt_collector: DebtCollector 实例（None 则不检测债务台账）
            project_root: 项目根目录（债务检测需要）
        """
        self._git_driver = git_driver
        self._test_command = test_command
        self._security_analyzer = security_analyzer
        self._test_timeout = max(10.0, float(test_timeout_sec))
        # Ponytail 决策梯引擎（线程安全，无状态修改）
        self._ponytail_engine = ponytail_engine
        self._debt_collector = debt_collector
        self._project_root = project_root or "."
        if smart_confirmation is None:
            from autonomous.smart_confirmation import SmartConfirmation

            smart_confirmation = SmartConfirmation()
        self._smart_confirmation = smart_confirmation
        self._evidence_store = evidence_store
        self._approve_no_tests = approve_no_tests
        self._tasklist_id = tasklist_id

    def do_handle(self, iter_ctx) -> StageResult:
        """执行授权测试并做严格计数判定，再执行安全/债务检查。"""
        test_results = (0, 0, 0)  # passed, failed, skipped
        test_output = ""
        test_returncode: Optional[int] = None
        test_started = False
        verification_status = "unverifiable"
        failure_code = ""
        approval = getattr(iter_ctx, "approval", None)
        lease_checker = getattr(iter_ctx, "lease_checker", None)
        tasklist_id_for_lease = getattr(iter_ctx, "tasklist_id", "")
        if isinstance(tasklist_id_for_lease, str) and tasklist_id_for_lease and callable(lease_checker):
            lease_error = lease_checker()
            if lease_error:
                return VerifyStageResult(
                    kind="failed",
                    summary=f"测试启动前 lease 校验失败: {lease_error}",
                    error_code="lease_lost",
                    artifacts={"verification_status": "error", "lease_lost": True},
                )
        evidence_store = getattr(iter_ctx, "evidence_store", None) or self._evidence_store
        task_id = getattr(iter_ctx, "task_id", "") or iter_ctx.run_id
        attempt_id = getattr(iter_ctx, "attempt_id", "") or ""
        tasklist_id = getattr(iter_ctx, "tasklist_id", "") or self._tasklist_id
        evidence_ids: list = []

        if not (self._test_command or "").strip():
            reason = "未配置测试命令；0 测试不能视为验证通过"
            approved = bool((self._approve_no_tests or "").strip())
            status = "skipped" if approved else "needs_info"
            record = self._record_test_evidence(
                evidence_store,
                iter_ctx,
                status=status,
                task_id=task_id,
                attempt_id=attempt_id,
                tasklist_id=tasklist_id,
                command="",
                returncode=None,
                stdout="",
                stderr="",
                summary=reason + ("；用户已显式批准 no-tests N/A" if approved else ""),
                skip_reason=reason,
                error_type="" if approved else "no_test_command",
                metadata={"approve_no_tests": approved},
            )
            if record:
                evidence_ids.append(record.evidence_id)
            if not approved:
                return VerifyStageResult(
                    kind="waiting",
                    summary=reason,
                    error_code="approve_no_tests_required",
                    artifacts={
                        "test_results": [0, 0, 0],
                        "test_status": "not_run",
                        "verification_status": "not_run",
                        "evidence_ids": evidence_ids,
                    },
                )
            verification_status = "not_applicable"
        else:
            started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            result = self._smart_confirmation.run_authorized(
                self._test_command,
                cwd=iter_ctx.worktree_path,
                purpose="verify",
                noninteractive=True,
                run_id=iter_ctx.run_id,
                task_id=task_id,
                approval=approval,
                timeout=self._test_timeout,
            )
            test_output = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
            test_returncode = result.returncode
            test_started = bool(result.started)
            decision = result.confirmation.decision.value
            if not test_started:
                if result.waiting_for_user:
                    record = self._record_test_evidence(
                        evidence_store, iter_ctx, "needs_info", task_id, attempt_id,
                        tasklist_id, self._test_command, None, result.stdout,
                        result.stderr, result.error_message, started_at=started_at,
                        error_type="approval_required",
                        metadata=result.confirmation.to_audit_dict(),
                    )
                    if record:
                        evidence_ids.append(record.evidence_id)
                    return VerifyStageResult(
                        kind="waiting",
                        summary="测试命令需要用户显式审批：" + result.error_message,
                        error_code="test_approval_required",
                        artifacts={"evidence_ids": evidence_ids, "test_status": "approval_required"},
                    )
                failure_code = "test_denied" if decision == "deny" else "test_start_failed"
                record = self._record_test_evidence(
                    evidence_store, iter_ctx, "error", task_id, attempt_id,
                    tasklist_id, self._test_command, None, result.stdout,
                    result.stderr, result.error_message, started_at=started_at,
                    error_type=failure_code,
                    metadata=result.confirmation.to_audit_dict(),
                )
                if record:
                    evidence_ids.append(record.evidence_id)
                return VerifyStageResult(
                    kind="fatal" if decision == "deny" else "retriable",
                    summary=result.error_message or "测试命令未获授权/无法启动",
                    error_code=failure_code,
                    error=result.error_message,
                    artifacts={"evidence_ids": evidence_ids, "test_status": "error"},
                )

            counts, parse_error = self._parse_test_counts(test_output)
            test_results = counts
            passed, failed, skipped = counts
            timed_out = bool(result.timed_out)
            if timed_out:
                verification_status = "error"
                failure_code = "test_timeout"
            elif test_returncode != 0:
                verification_status = "failed"
                failure_code = "test_returncode_nonzero"
            elif failed > 0:
                verification_status = "failed"
                failure_code = "test_failed_count"
            elif parse_error:
                verification_status = "unverifiable"
                failure_code = parse_error
            elif passed + failed + skipped <= 0:
                verification_status = "unverifiable"
                failure_code = "zero_tests"
            elif failed > 0:
                verification_status = "failed"
                failure_code = "test_failed_count"
            elif passed <= 0:
                verification_status = "unverifiable"
                failure_code = "zero_passed_tests"
            else:
                verification_status = "passed"

            status = "passed" if verification_status == "passed" else (
                "failed" if verification_status == "failed" else "error"
            )
            record = self._record_test_evidence(
                evidence_store, iter_ctx, status, task_id, attempt_id,
                tasklist_id, self._test_command, test_returncode,
                result.stdout, result.stderr,
                f"rc={test_returncode}, passed={passed}, failed={failed}, skipped={skipped}, "
                f"status={verification_status}",
                started_at=started_at,
                duration_sec=0.0,
                error_type="" if status != "error" else failure_code,
                metadata={
                    **result.confirmation.to_audit_dict(),
                    "passed": passed,
                    "failed": failed,
                    "skipped": skipped,
                    "total": passed + failed + skipped,
                    "timed_out": timed_out,
                    "verification_status": verification_status,
                },
            )
            if record:
                evidence_ids.append(record.evidence_id)
            if isinstance(tasklist_id_for_lease, str) and tasklist_id_for_lease and callable(lease_checker):
                lease_error = lease_checker()
                if lease_error:
                    return VerifyStageResult(
                        kind="failed",
                        summary=f"测试后 lease 校验失败，证据已保留但不得完成/提交: {lease_error}",
                        error_code="lease_lost",
                        artifacts={
                            "test_results": list(test_results),
                            "test_returncode": test_returncode,
                            "evidence_ids": evidence_ids,
                            "verification_status": verification_status,
                            "lease_lost": True,
                        },
                    )
            if timed_out:
                return VerifyStageResult(
                    kind="retriable",
                    summary=f"测试超时（>{self._test_timeout}s）",
                    error_code=failure_code,
                    error="subprocess.TimeoutExpired",
                    artifacts={
                        "test_results": list(test_results),
                        "test_output_tail": test_output[-4000:],
                        "evidence_ids": evidence_ids,
                        "verification_status": verification_status,
                    },
                )
        # 2. 收集 diff stats
        diff_stats_data = (0, 0, 0, 0)  # files, added, removed, binary
        if self._git_driver is not None and self._git_driver.is_git_repo():
            try:
                stats = self._git_driver.diff_stats()
                diff_stats_data = (
                    stats.files_changed,
                    stats.lines_added,
                    stats.lines_removed,
                    stats.binary_files,
                )
            except Exception:
                pass
        # 3. 安全检查（简单内置）
        security_issues = []
        if self._security_analyzer == "builtin":
            security_issues = self._builtin_security_check(iter_ctx.worktree_path)

        # 4. 空输出只作为诊断，不再覆盖真实测试结论；无 diff 的成功由控制器
        #    结合 changed_paths 与任务完成证据决定，避免误跑/误跳过测试。
        agent_output = getattr(iter_ctx, "agent_output", "") or ""
        files_changed = diff_stats_data[0]

        # 5. 【新增】Ponytail 债务台账检测
        #    no_trigger 项 ≥ 3 即中止（架构师评审 P0：ultra 模式安全加固）
        debt_entries_count = 0
        debt_no_trigger_count = 0
        if self._debt_collector is not None:
            try:
                entries = self._debt_collector.collect(Path(self._project_root))
                debt_entries_count = len(entries)
                debt_no_trigger_count = sum(1 for e in entries if e.no_trigger)
                if debt_no_trigger_count >= self._DEBT_NO_TRIGGER_THRESHOLD:
                    return StageResult(
                        kind="retriable",
                        summary=f"ponytail 债务 no_trigger 项 {debt_no_trigger_count} 个，需清理",
                        artifacts={
                            "test_results": list(test_results),
                            "diff_stats": list(diff_stats_data),
                            "security_issues": security_issues,
                            "test_output_tail": test_output[-500:],
                            "debt_entries_count": debt_entries_count,
                            "debt_no_trigger_count": debt_no_trigger_count,
                        },
                    )
            except Exception:
                # 债务检测失败不阻塞 verify
                pass

        # 6. 判定测试结果：rc=0 + failed=0 + passed/total>0 缺一不可。
        passed, failed, skipped = test_results
        base_artifacts = {
            "test_results": list(test_results),
            "test_returncode": test_returncode,
            "test_started": test_started,
            "verification_status": verification_status,
            "test_output_tail": test_output[-12000:],
            "diff_stats": list(diff_stats_data),
            "security_issues": security_issues,
            "debt_entries_count": debt_entries_count,
            "debt_no_trigger_count": debt_no_trigger_count,
            "evidence_ids": evidence_ids,
            "approve_no_tests": bool(self._approve_no_tests),
        }
        if verification_status in ("failed", "unverifiable", "error"):
            kind = "retriable" if verification_status == "failed" else "failed"
            return VerifyStageResult(
                kind=kind,
                summary=(
                    f"测试未通过/不可验证：status={verification_status}, "
                    f"rc={test_returncode}, {failed} failed / {passed} passed / "
                    f"{skipped} skipped；{failure_code}"
                ),
                error_code=failure_code,
                artifacts=base_artifacts,
            )
        if security_issues:
            return VerifyStageResult(
                kind="fatal",
                summary=f"发现 {len(security_issues)} 个安全问题",
                error_code="security_issue",
                artifacts=base_artifacts,
            )
        return StageResult(
            kind="success",
            summary=(
                "验证通过" if verification_status == "passed"
                else "无测试命令，用户已显式批准 no-tests N/A"
            ) + f"：{passed} passed / {failed} failed / {skipped} skipped",
            artifacts=base_artifacts,
        )

    @staticmethod
    def _parse_test_counts(output: str):
        """从 unittest/pytest 常见汇总中提取 passed/failed/skipped。

        返回 ``(counts, parse_error)``。无法识别任何可靠汇总时 passed=0，
        由上层判为 unverifiable；不会逐行统计 ``ok`` 或把 echo PASS 当测试。
        """
        text = output or ""
        passed = failed = skipped = 0
        recognized = False

        # pytest: "5 passed, 1 failed, 2 skipped in 0.12s"
        pytest_matches = list(re.finditer(
            r"(?im)^\s*(?:=+\s*)?([0-9]+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed|deselected|warnings?)\b",
            text,
        ))
        if pytest_matches:
            recognized = True
            for match in pytest_matches[-8:]:
                count = int(match.group(1))
                label = match.group(2).lower()
                if label == "passed":
                    passed += count
                elif label == "failed":
                    failed += count
                elif label in ("error", "errors"):
                    failed += count
                elif label == "skipped":
                    skipped += count

        # unittest: "Ran 5 tests in 0.001s" + OK/FAILED
        ran_matches = re.findall(r"(?im)^Ran\s+([0-9]+)\s+tests?\b", text)
        if ran_matches:
            recognized = True
            total = int(ran_matches[-1])
            failures = re.findall(r"(?im)^FAILED\s*\((.*)\)\s*$", text)
            if failures:
                details = failures[-1]
                fail_match = re.search(r"failures=(\d+)", details)
                error_match = re.search(r"errors=(\d+)", details)
                skip_match = re.search(r"skipped=(\d+)", details)
                failed = (
                    int(fail_match.group(1)) if fail_match else 0
                ) + (int(error_match.group(1)) if error_match else 0)
                skipped = int(skip_match.group(1)) if skip_match else 0
            elif re.search(r"(?im)^OK(?:\s*\(.*\))?\s*$", text):
                failed = 0
                skipped_match = re.search(r"OK\s*\(.*?skipped=(\d+)", text)
                skipped = int(skipped_match.group(1)) if skipped_match else 0
            else:
                # Ran N 但既无 OK 也无 FAILED：输出不完整/不可验证。
                return (0, 0, 0), "unittest_summary_incomplete"
            passed = max(0, total - failed - skipped)

        # pytest 常见失败短摘要 "1 failed, 4 passed" 已由上面的行首匹配覆盖；
        # 若输出被截断为一行，则再做一次非行首汇总识别。
        if not recognized:
            compact = re.findall(
                r"\b([0-9]+)\s+(passed|failed|errors?|skipped)\b",
                text,
                flags=re.IGNORECASE,
            )
            if compact and any(label.lower() == "passed" for _, label in compact):
                recognized = True
                for count_text, label in compact[-8:]:
                    count = int(count_text)
                    label = label.lower()
                    if label == "passed":
                        passed += count
                    elif label.startswith("error") or label == "failed":
                        failed += count
                    elif label == "skipped":
                        skipped += count

        if not recognized:
            return (0, 0, 0), "test_summary_unparseable"
        if failed > 0 and passed == 0 and not ran_matches:
            # 只有 failed 汇总也属于可靠识别；rc!=0 会优先判失败。
            pass
        return (passed, failed, skipped), ""

    @staticmethod
    def _record_test_evidence(
        store,
        iter_ctx,
        status: str,
        task_id: str,
        attempt_id: str,
        tasklist_id: str,
        command: str,
        returncode,
        stdout: str,
        stderr: str,
        summary: str,
        *,
        started_at: str = "",
        duration_sec: float = 0.0,
        skip_reason: str = "",
        error_type: str = "",
        metadata=None,
    ):
        """写入测试证据；未配置 store 的旧测试环境返回 None。"""
        if store is None:
            return None
        record = store.record_test(
            status,
            task_id=task_id,
            attempt_id=attempt_id,
            command=command,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            summary=summary,
            iter_index=getattr(iter_ctx, "iter_index", 0),
            tasklist_id=tasklist_id,
            started_at=started_at,
            duration_sec=duration_sec,
            skip_reason=skip_reason,
            error_type=error_type,
            metadata=metadata or {},
        )
        # v2.15：验证结果同步写入外部记忆（<run_dir>/context），后续 fix/续跑
        # 可按需检索；证据链仍以 EvidenceStore 为唯一真源。
        run_dir = getattr(store, "run_dir", None)
        # 仅接受真实路径类型，避免测试替身/MagicMock 的假 run_dir 被拼成磁盘路径。
        if isinstance(run_dir, (str, Path)) and str(run_dir):
            try:
                from external_memory import ExternalMemoryStore

                raw_run_id = getattr(store, "run_id", "") or getattr(iter_ctx, "run_id", "")
                run_id_value = raw_run_id if isinstance(raw_run_id, str) else ""
                memory = ExternalMemoryStore(
                    Path(run_dir) / "context",
                    run_id=run_id_value,
                )
                memory.record_verification(
                    task_id,
                    command,
                    status,
                    summary=summary,
                    evidence_id=record.evidence_id if record is not None else "",
                    returncode=returncode,
                    tags=["autonomous", getattr(store, "run_id", "")],
                    metadata={"purpose": "verify", "iter_index": getattr(iter_ctx, "iter_index", 0)},
                )
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "外部记忆写回验证结果失败（不影响证据链）：%s", exc
                )
        return record

    def _builtin_security_check(self, worktree: Path) -> list:
        """内置安全检查：扫描敏感关键词。

        Args:
            worktree: 工作目录

        Returns:
            list: 安全问题列表
        """
        if not worktree.exists():
            return []
        # 系统临时目录不作扫描根：rglob 会把整机 /tmp 卷入（外部用户/历史文件
        # 与本次变更无关，且测试场景误伤——2026-09-30 phase18 回归教训）。
        # worktree 显式指向 /tmp 系调用方违例，保守跳过并留痕。
        _tmp_resolved = Path(tempfile.gettempdir()).resolve()
        try:
            _wt_resolved = Path(worktree).resolve()
        except OSError:
            return []
        if _wt_resolved == _tmp_resolved:
            # 违例留痕：worktree 直指系统临时目录会整机扫描，保守跳过
            # （stdlib logging 已顶层导入）
            logging.getLogger(__name__).warning(
                "安全检查跳过：worktree 即系统临时目录 %s（防整机扫描误伤）",
                _tmp_resolved)
            return []
        issues = []
        # 限制扫描范围：仅 .py / .yaml / .yml / .json / .env / .sh / .ts / .js
        extensions = {".py", ".yaml", ".yml", ".json", ".env", ".sh", ".ts", ".js", ".md"}
        max_file_size = 1024 * 1024  # 1MB
        for p in worktree.rglob("*"):
            if not p.is_file():
                continue
            if p.suffix.lower() not in extensions and p.name != ".env":
                continue
            # 跳过 .git / node_modules / venv
            if any(part in p.parts for part in (".git", "node_modules", ".venv", "venv", "__pycache__")):
                continue
            try:
                if p.stat().st_size > max_file_size:
                    continue
                content = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for pattern, label in self._SENSITIVE_PATTERNS:
                if pattern.search(content):
                    issues.append(
                        {
                            "file": str(p.relative_to(worktree)),
                            "issue": label,
                            "severity": "high",
                        }
                    )
        return issues


__all__ = ["VerifyHandler"]
