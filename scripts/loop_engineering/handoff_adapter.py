"""Loop Engineering Handoff 阶段适配器。

HandoffAdapter 负责：
1. 根据 Discovery 结果和 Loop 类型选择模板，生成 HandoffItem（工作项）。
2. 将工作项分发给真实子代理执行（默认通过 DispatcherAdapter 调用 V3 调度器）。
3. 收集 Generator 输出后，运行客观指标检查（测试、静态检查、安全扫描）。
4. 构造结构化的 generator_result，供 IndependentEvaluator 独立评估。

设计约束：
- 禁止模拟：默认使用 DispatcherAdapter 调用真实子代理；测试时可注入 executor。
- 失败安全：DispatcherAdapter 不可用时，返回明确的失败结果，不伪造成功。
- 客观指标：测试命令、lint/typecheck、安全扫描结果必须真实运行后写入 generator_result。
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from autonomous.smart_confirmation import (
    ConfirmationDecision,
    SafeCommandResult,
    SafeCommandRunner,
    SmartConfirmation,
)
from loop_engineering.models import (
    DiscoveryResult,
    HandoffItem,
    LoopEngineeringConfig,
    LoopType,
)
from loop_engineering.protocols import HandoffAdapterProtocol
from loop_engineering.templates import LoopTemplateRegistry


class HandoffAdapter(HandoffAdapterProtocol):
    """Handoff 阶段适配器：生成工作项并调用 Generator 执行。"""

    def __init__(
        self,
        config: LoopEngineeringConfig,
        template_registry: Optional[LoopTemplateRegistry] = None,
        dispatcher_adapter: Optional[Any] = None,
        executor: Optional[Callable[[HandoffItem], Dict[str, Any]]] = None,
        log: Optional[Callable[[str, str], None]] = None,
        command_authorizer: Optional[Any] = None,
    ) -> None:
        """构造 HandoffAdapter。

        Args:
            config: Loop Engineering 配置。
            template_registry: Loop 模板注册表（默认新建）。
            dispatcher_adapter: V3 DispatcherAdapter 实例（可选）。
            executor: 自定义执行器（可选），用于测试或绕过 DispatcherAdapter。
                签名为 (HandoffItem) -> Dict[str, Any]。
            log: 日志回调函数（可选）。
            command_authorizer: 命令授权器，需实现 authorize_execution 或
                run_authorized。也可从 config.extra["command_authorizer"]
                注入；两者都没有时所有客观命令检查 fail closed。
        """
        self._config = config
        self._template_registry = template_registry or LoopTemplateRegistry()
        self._dispatcher_adapter = dispatcher_adapter
        self._executor = executor
        self._log = log
        self._command_authorizer = command_authorizer or config.extra.get(
            "command_authorizer"
        )

    def _info(self, message: str) -> None:
        """输出 INFO 级别日志。"""
        if self._log:
            self._log(message, "INFO")

    def _warn(self, message: str) -> None:
        """输出 WARN 级别日志。"""
        if self._log:
            self._log(message, "WARN")

    def _generate_item_id(self) -> str:
        """生成工作项唯一标识。"""
        return f"wi-{uuid.uuid4().hex[:8]}"

    def create_work_items(
        self,
        discovery: DiscoveryResult,
        loop_type: str,
    ) -> List[HandoffItem]:
        """根据 Discovery 结果生成工作项列表。

        Args:
            discovery: Discovery 结果。
            loop_type: Loop 类型字符串（design / coding / testing）。

        Returns:
            List[HandoffItem]: 工作项列表。

        Raises:
            ValueError: loop_type 无法解析时抛出。
        """
        try:
            lt = LoopType(loop_type.lower())
        except ValueError as exc:
            raise ValueError(f"不支持的 loop_type: {loop_type}") from exc

        template = self._template_registry.get_template(lt)
        self._info(f"选择模板：{template.name} (loop_type={lt.value})")
        items = template.create_work_items(discovery)

        # 确保每个工作项都有 item_id（模板可能遗漏）
        for item in items:
            if not item.item_id:
                item.item_id = self._generate_item_id()

        return items

    def execute(
        self,
        items: List[HandoffItem],
        config: LoopEngineeringConfig,
    ) -> Dict[str, Any]:
        """执行工作项并构造 generator_result。

        执行流程：
        1. 若没有工作项，直接返回失败。
        2. 依次执行每个工作项（通过 DispatcherAdapter 或自定义 executor）。
        3. 汇总输出、成功状态和错误信息。
        4. 运行测试命令、静态检查、安全扫描（若配置允许）。
        5. 构造 generator_result。

        Args:
            items: 工作项列表。
            config: Loop Engineering 配置。

        Returns:
            Dict[str, Any]: Generator 执行结果，包含：
                - success: bool
                - output: str
                - test_result: dict
                - lint_result: dict
                - security_result: dict
                - modified_files: List[str]
                - committed_count: int
                - error: str
        """
        if not items:
            return {
                "success": False,
                "output": "",
                "error": "没有可执行的工作项",
                "test_result": {"passed": False, "summary": "无工作项"},
                "lint_result": {"passed": True, "summary": "未执行"},
                "security_result": {"severity": "info", "summary": "未执行"},
                "modified_files": [],
                "committed_count": 0,
            }

        outputs: List[str] = []
        all_success = True
        errors: List[str] = []
        skills_used: List[str] = []

        for item in items:
            self._info(f"执行工作项 {item.item_id}: {item.agent_type}")
            try:
                result = self._execute_single_item(item, config)
            except Exception as exc:
                self._warn(f"工作项 {item.item_id} 执行异常：{exc}")
                all_success = False
                errors.append(f"{item.agent_type}: {exc}")
                continue

            outputs.append(str(result.get("output", "")))
            if not result.get("success", False):
                all_success = False
                # 优先使用 result.error 描述，fallback 到 summary，确保错误信息完整
                error_detail = result.get("error", "") or result.get(
                    "summary", "未知错误"
                )
                errors.append(f"{item.agent_type} 执行未成功: {error_detail}")
            item_skills = result.get("skills_used", [])
            if isinstance(item_skills, list):
                skills_used.extend(item_skills)

        combined_output = "\n\n".join(outputs)

        # 执行客观指标检查（仅在至少一个工作项成功时运行，避免无意义检查）
        test_result = self._run_test_command(config)
        lint_result = self._run_lint_check(config)
        security_result = self._run_security_check(config)

        # 测试不可验证、lint 未执行或安全扫描不可验证都不能算客观指标通过。
        if all_success and not test_result.get("passed", False):
            all_success = False
            errors.append(
                f"Generator 自评成功但测试未通过/不可验证：{test_result.get('summary', '')}"
            )
        if not lint_result.get("passed", False):
            all_success = False
            errors.append(f"静态检查未通过/不可验证：{lint_result.get('summary', '')}")
        if not security_result.get("verified", False) or security_result.get("severity") in (
            "high",
            "critical",
            "blocker",
        ):
            all_success = False
            errors.append(
                f"安全扫描未通过/不可验证：{security_result.get('summary', '')}"
            )

        # 当前适配器没有 GitDriver/commit API，不能把 all_success 或
        # auto_commit 当成真实提交。即使显式请求提交，也必须保持 0，并由
        # 上层接入真实 commit_paths 与 HEAD 前后校验后另行记录。
        commit_status = (
            "not_attempted_no_commit_api"
            if config.auto_commit
            else "not_requested"
        )
        return {
            "success": all_success,
            "output": combined_output,
            "test_result": test_result,
            "lint_result": lint_result,
            "security_result": security_result,
            "modified_files": self._collect_modified_files(config),
            "committed_count": 0,
            "commit_status": commit_status,
            "error": "; ".join(errors) if errors else "",
            "skills_used": list(set(skills_used)),
        }

    def _execute_single_item(
        self,
        item: HandoffItem,
        config: LoopEngineeringConfig,
    ) -> Dict[str, Any]:
        """执行单个工作项。

        优先级：
        1. 自定义 executor（测试/特殊场景）。
        2. DispatcherAdapter.invoke()（真实子代理调用）。
        3. 都不存在时返回失败。

        Args:
            item: 工作项。
            config: Loop 配置。

        Returns:
            Dict[str, Any]: 单工作项执行结果。
        """
        # 1. 自定义 executor
        if self._executor is not None:
            self._info(f"使用自定义 executor 执行 {item.agent_type}")
            return self._executor(item)

        # 2. DispatcherAdapter
        if self._dispatcher_adapter is not None:
            self._info(f"使用 DispatcherAdapter 调用 {item.agent_type}")
            adapter_result = self._dispatcher_adapter.invoke(
                task=item.task,
                agent=item.agent_type,
            )
            return {
                "success": adapter_result.success,
                "output": adapter_result.output,
                "summary": adapter_result.summary,
                "skills_used": adapter_result.skills_used,
                "error": str(adapter_result.error) if adapter_result.error else "",
            }

        # 3. 无可用执行器
        self._warn(f"没有可用的执行器执行 {item.agent_type}，返回失败")
        return {
            "success": False,
            "output": "",
            "summary": "无可用执行器",
            "error": "无可用执行器：DispatcherAdapter 和自定义 executor 都未配置",
        }

    def _run_test_command(self, config: LoopEngineeringConfig) -> Dict[str, Any]:
        """经统一授权入口运行测试，并严格判定真实测试计数。

        rc=0 只是必要条件；还必须从 unittest/pytest 报告中解析出
        passed+failed+skipped>0 且 failed=0。空命令、未授权、ASK、超时、
        0 测试和无法解析均为 ``unverifiable``，不能进入成功分支。
        """
        command = str(config.test_command or "").strip()
        if not command:
            return self._metric_failure(
                "unverifiable", "未配置测试命令，测试不可验证", error_code="empty_test_command"
            )
        execution = self._execute_authorized(
            command,
            config,
            purpose="handoff_test",
            timeout=config.test_timeout_sec,
        )
        if execution is None:
            return self._metric_failure(
                "unverifiable",
                "未配置命令授权器，测试在启动前被拒绝",
                error_code="missing_command_authorizer",
            )
        if not execution.started:
            status = (
                "approval_required"
                if execution.waiting_for_user
                or execution.confirmation.decision == ConfirmationDecision.ASK
                else "denied"
            )
            return self._metric_failure(
                status,
                f"测试命令未执行：{execution.error_message or execution.confirmation.reason}",
                error_code="command_not_authorized",
                confirmation=execution.confirmation.to_audit_dict(),
            )
        if execution.timed_out:
            return self._metric_failure(
                "unverifiable",
                f"测试命令超时（>{config.test_timeout_sec}s）",
                returncode=None,
                stdout=execution.stdout,
                stderr=execution.stderr,
                error_code="test_timeout",
            )

        output = (execution.stdout or "") + "\n" + (execution.stderr or "")
        counts, parse_error = self._parse_test_counts(output)
        passed_count, failed_count, skipped_count = counts
        total = passed_count + failed_count + skipped_count
        rc = execution.returncode
        if rc != 0:
            status = "failed"
            summary = f"测试退出码非零：returncode={rc}"
            error_code = "test_returncode_nonzero"
        elif parse_error or total <= 0:
            status = "unverifiable"
            summary = f"测试结果不可验证：{parse_error or '未解析到任何测试总数'}"
            error_code = "unparseable_or_zero_tests"
        elif failed_count > 0:
            status = "failed"
            summary = f"测试报告存在失败：{failed_count} failed"
            error_code = "failed_tests"
        else:
            status = "passed"
            summary = (
                f"returncode={rc}; {passed_count} passed, "
                f"{failed_count} failed, {skipped_count} skipped"
            )
        return {
            "passed": status == "passed",
            "verified": True,
            "status": status,
            "summary": summary,
            "returncode": rc,
            "passed_count": passed_count,
            "failed_count": failed_count,
            "skipped_count": skipped_count,
            "total": total,
            "stdout": execution.stdout,
            "stderr": execution.stderr,
            "error_code": error_code if status != "passed" else "",
            "authorization": execution.confirmation.to_audit_dict(),
        }

    @staticmethod
    def _parse_test_counts(output: str) -> Tuple[Tuple[int, int, int], str]:
        """解析 pytest/unittest 汇总；无法证明测试执行时返回错误。"""
        text = output or ""
        passed = failed = skipped = 0
        recognized = False
        pytest_matches = list(re.finditer(
            r"(?im)^\s*(?:=+\s*)?([0-9]+)\s+"
            r"(passed|failed|error|errors|skipped)\b",
            text,
        ))
        if pytest_matches:
            recognized = True
            for match in pytest_matches[-8:]:
                count = int(match.group(1))
                label = match.group(2).lower()
                if label == "passed":
                    passed += count
                elif label in ("failed", "error", "errors"):
                    failed += count
                elif label == "skipped":
                    skipped += count
        if re.search(r"(?im)^Ran\s+[0-9]+\s+tests?\b", text):
            recognized = True
            ran_match = re.search(r"(?im)^Ran\s+([0-9]+)\s+tests?\b", text)
            total_ran = int(ran_match.group(1)) if ran_match else 0
            if "FAILED" in text:
                failed_match = re.search(r"(?im)^FAILED\s*\((?:failures=)?(\d+)", text)
                failed = int(failed_match.group(1)) if failed_match else max(1, failed)
                passed = max(0, total_ran - failed - skipped)
            else:
                passed = total_ran
            skipped_match = re.search(r"(?im)^OK\s*\(skipped=(\d+)\)", text)
            if skipped_match:
                skipped = int(skipped_match.group(1))
                passed = max(0, passed - skipped)
        if not recognized:
            return (0, 0, 0), "未找到 pytest/unittest 测试汇总"
        return (passed, failed, skipped), ""

    def _run_lint_check(self, config: LoopEngineeringConfig) -> Dict[str, Any]:
        """经授权运行显式 lint 命令或 ruff/mypy；工具缺失时 unverifiable。"""
        explicit = str(
            config.extra.get("lint_command", "")
            or getattr(config, "lint_command", "")
            or ""
        ).strip()
        if explicit:
            commands = [("explicit", explicit)]
        else:
            commands = [("ruff", "ruff check ."), ("mypy", "mypy --strict .")]
        for tool, cmd in commands:
            executable = shlex.split(cmd)[0] if cmd else ""
            if not executable or shutil.which(executable) is None:
                if explicit:
                    return self._metric_failure(
                        "unverifiable",
                        f"指定的 lint 工具不存在：{executable}",
                        tool=tool,
                        error_code="lint_tool_missing",
                    )
                continue
            execution = self._execute_authorized(
                cmd, config, purpose="handoff_lint", timeout=120.0
            )
            if execution is None:
                return self._metric_failure(
                    "unverifiable",
                    "未配置命令授权器，lint 未执行",
                    tool=tool,
                    error_code="missing_command_authorizer",
                )
            if not execution.started:
                return self._metric_failure(
                    "approval_required" if execution.waiting_for_user else "denied",
                    f"lint 未执行：{execution.error_message or execution.confirmation.reason}",
                    tool=tool,
                    error_code="command_not_authorized",
                )
            if execution.timed_out:
                return self._metric_failure(
                    "unverifiable", f"{tool} 执行超时", tool=tool, error_code="lint_timeout"
                )
            return {
                "passed": execution.returncode == 0,
                "verified": True,
                "status": "passed" if execution.returncode == 0 else "failed",
                "tool": tool,
                "summary": (
                    f"{tool} returncode={execution.returncode}; "
                    f"output={(execution.stdout or '')[:500]}{(execution.stderr or '')[:500]}"
                ),
                "returncode": execution.returncode,
                "authorization": execution.confirmation.to_audit_dict(),
            }

        return {
            "passed": False,
            "verified": False,
            "status": "unverifiable",
            "tool": "none",
            "summary": "未找到 ruff/mypy，静态检查不可验证（不是通过）",
            "returncode": None,
            "error_code": "lint_tool_missing",
        }

    def _run_security_check(self, config: LoopEngineeringConfig) -> Dict[str, Any]:
        """运行安全扫描。

        Args:
            config: Loop 配置。

        Returns:
            Dict[str, Any]: 安全扫描结果。
        """
        analyzer = config.security_analyzer
        project_root = config.project_root

        if analyzer == "builtin":
            # builtin 模式：检查常见风险关键词（真实但轻量级）
            return self._run_builtin_security_check(project_root)

        if analyzer == "bandit":
            if not self._command_available("bandit"):
                return self._security_unverifiable("bandit", "bandit 未安装，安全扫描不可验证")
            return self._run_external_security(
                project_root,
                "bandit",
                "bandit -r .",
                critical_returncodes={1},
                config=config,
            )

        if analyzer == "semgrep":
            if not self._command_available("semgrep"):
                return self._security_unverifiable("semgrep", "semgrep 未安装，安全扫描不可验证")
            return self._run_external_security(
                project_root,
                "semgrep",
                "semgrep --config=auto .",
                critical_returncodes={1},
                config=config,
            )

        return self._security_unverifiable(
            str(analyzer), f"未知安全分析器：{analyzer}"
        )

    def _run_builtin_security_check(self, project_root: Path) -> Dict[str, Any]:
        """内置轻量级安全扫描。

        扫描项目根目录下常见风险文件或字符串（如硬编码密码）。
        这是一个真实的静态扫描，而非模拟。

        Args:
            project_root: 项目根目录。

        Returns:
            Dict[str, Any]: 安全扫描结果。
        """
        risk_patterns = ["password", "secret", "token", "api_key", "apikey"]
        findings: List[str] = []
        max_files = 50
        checked = 0

        try:
            for path in project_root.rglob("*.py"):
                if checked >= max_files:
                    break
                checked += 1
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                    lower = text.lower()
                    for pattern in risk_patterns:
                        if pattern in lower:
                            # 仅记录文件名，不记录敏感内容
                            findings.append(f"{path.name}: 包含 '{pattern}' 关键词")
                            break
                except OSError:
                    continue
        except Exception as exc:
            return {
                "severity": "warning",
                "summary": f"内置安全扫描异常：{exc}",
                "tool": "builtin",
            }

        if findings:
            return {
                "severity": "warning",
                "verified": True,
                "status": "completed_with_findings",
                "summary": f"builtin 安全扫描发现 {len(findings)} 个关键词风险：{findings[:5]}",
                "tool": "builtin",
                "findings": findings,
            }

        return {
            "severity": "info",
            "verified": True,
            "status": "passed",
            "summary": f"builtin 安全扫描完成（检查 {checked} 个文件，无高风险关键词）",
            "tool": "builtin",
        }

    def _run_external_security(
        self,
        project_root: Path,
        tool: str,
        command: str,
        critical_returncodes: set[int],
        config: Optional[LoopEngineeringConfig] = None,
    ) -> Dict[str, Any]:
        """运行外部安全扫描工具。

        Args:
            project_root: 项目根目录。
            tool: 工具名称。
            command: 命令字符串。
            critical_returncodes: 视为严重问题的返回码集合。

        Returns:
            Dict[str, Any]: 安全扫描结果。
        """
        if config is None:
            config = self._config
        execution = self._execute_authorized(
            command, config, purpose="handoff_security", timeout=300.0
        )
        if execution is None:
            return self._security_unverifiable(tool, "未配置命令授权器，安全扫描未执行")
        if not execution.started:
            return self._security_unverifiable(
                tool,
                f"安全扫描未执行：{execution.error_message or execution.confirmation.reason}",
                status="approval_required" if execution.waiting_for_user else "denied",
            )
        if execution.timed_out:
            return self._security_unverifiable(tool, f"{tool} 扫描超时")
        if execution.returncode in critical_returncodes:
            severity = "high"
            status = "findings"
        elif execution.returncode != 0:
            severity = "warning"
            status = "failed"
        else:
            severity = "info"
            status = "passed"
        return {
            "severity": severity,
            "verified": True,
            "status": status,
            "summary": (
                f"{tool} returncode={execution.returncode}; "
                f"output={(execution.stdout or '')[:500]}{(execution.stderr or '')[:500]}"
            ),
            "tool": tool,
            "returncode": execution.returncode,
            "authorization": execution.confirmation.to_audit_dict(),
        }

    def _execute_authorized(
        self,
        command: str,
        config: LoopEngineeringConfig,
        *,
        purpose: str,
        timeout: float,
    ) -> Optional[SafeCommandResult]:
        """通过注入的授权器执行命令；缺失授权器返回 None（fail closed）。"""
        authorizer = self._command_authorizer or config.extra.get("command_authorizer")
        if authorizer is None:
            return None
        run_id = str(config.extra.get("run_id", "") or getattr(config, "run_id", "") or "")
        task_id = str(config.extra.get("task_id", "") or getattr(config, "task_id", "") or "")
        approval = config.extra.get("command_approval")

        # 优先使用 SafeCommandRunner.run_authorized；若注入的是底层策略，
        # 则在这里统一构造无 shell 执行器，避免各检查自行 subprocess。
        if hasattr(authorizer, "run_authorized"):
            return authorizer.run_authorized(
                command,
                cwd=config.project_root,
                purpose=purpose,
                run_id=run_id,
                task_id=task_id,
                approval=approval,
                timeout=timeout,
            )
        if hasattr(authorizer, "run") and hasattr(authorizer, "confirmation"):
            return authorizer.run(
                command,
                cwd=config.project_root,
                purpose=purpose,
                run_id=run_id,
                task_id=task_id,
                approval=approval,
                timeout=timeout,
            )
        confirmation = authorizer.authorize_execution(
            command,
            purpose=purpose,
            noninteractive=True,
            run_id=run_id,
            task_id=task_id,
            cwd=config.project_root,
        )
        if confirmation.decision == ConfirmationDecision.DENY:
            return SafeCommandResult(
                started=False, confirmation=confirmation, error_message=confirmation.reason
            )
        if confirmation.decision == ConfirmationDecision.ASK:
            from autonomous.smart_confirmation import validate_approval

            valid, reason = validate_approval(
                approval,
                command,
                run_id=run_id,
                task_id=task_id,
                cwd=config.project_root,
                purpose=purpose,
            )
            if not valid:
                return SafeCommandResult(
                    started=False,
                    confirmation=confirmation,
                    waiting_for_user=True,
                    error_message=reason,
                )
        runner = SafeCommandRunner(authorizer)
        return runner.run(
            command,
            cwd=config.project_root,
            purpose=purpose,
            run_id=run_id,
            task_id=task_id,
            approval=approval,
            timeout=timeout,
        )

    @staticmethod
    def _metric_failure(
        status: str,
        summary: str,
        *,
        tool: str = "",
        error_code: str = "",
        returncode: Optional[int] = None,
        stdout: str = "",
        stderr: str = "",
        confirmation: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """构造测试/lint 的失败或不可验证结果。"""
        result: Dict[str, Any] = {
            "passed": False,
            "verified": False,
            "status": status,
            "tool": tool,
            "summary": summary,
            "returncode": returncode,
            "error_code": error_code,
            "stdout": stdout,
            "stderr": stderr,
        }
        if confirmation is not None:
            result["authorization"] = confirmation
        return result

    @staticmethod
    def _security_unverifiable(
        tool: str, summary: str, *, status: str = "unverifiable"
    ) -> Dict[str, Any]:
        """构造安全扫描未执行/不可验证结果，绝不伪装成 info 通过。"""
        return {
            "severity": "warning",
            "verified": False,
            "status": status,
            "summary": summary,
            "tool": tool,
            "error_code": "security_scan_" + status,
        }

    def _collect_modified_files(self, config: LoopEngineeringConfig) -> List[str]:
        """收集工作区中已修改的文件列表。

        使用 git status --porcelain 获取真实变更文件。非 git 仓库返回空列表。

        Args:
            config: Loop 配置。

        Returns:
            List[str]: 修改的文件路径列表。
        """
        try:
            proc = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=config.project_root,
                capture_output=True,
                text=True,
                timeout=30.0,
            )
            if proc.returncode != 0:
                return []
            files = []
            for line in proc.stdout.splitlines():
                if len(line) >= 3:
                    files.append(line[3:].strip())
            return files
        except Exception:
            return []

    def _command_available(self, command: str) -> bool:
        """检查命令是否可用。

        Args:
            command: 命令名称。

        Returns:
            bool: 是否可用。
        """
        try:
            proc = subprocess.run(
                ["which", command],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            return proc.returncode == 0
        except Exception:
            return False


__all__ = ["HandoffAdapter"]
