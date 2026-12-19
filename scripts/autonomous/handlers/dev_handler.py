"""DevHandler - 开发阶段：调用 dispatcher 实际执行。

行为（v2 修订：Phase 0 验证后修复递归）：
1. 调用 SmartConfirmation.check 决定是否需要 confirm（实际跳过，仅记录）
2. 【修复】直接调用 _dispatch_via_claude_code（绕过 DispatcherAdapter.invoke 递归）
3. 注入 Ponytail 决策梯到 context dict（通过 json.dumps 进入 LLM prompt）
4. 把输出写入 iter_ctx

Phase 0 验证发现：
- DevHandler 调用 DispatcherAdapter.invoke → facade._dispatch_through_v3
  → args.autonomous=True 再次匹配 autonomous plugin → 无限递归
- auto_context 不被 facade 消费（注入链路断裂）
- 修复方案：直接调用 _dispatch_via_claude_code，那里有真正的 prompt 注入点
  （context dict → adapter.invoke_agent → _build_agent_prompt → json.dumps → prompt）
"""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Optional

from autonomous.handlers.base import StageHandler, StageResult

if TYPE_CHECKING:
    from autonomous.loop_controller import IterationContext
    from ponytail.ruleset import PonytailMode, PonytailRulesetEngine


class DevHandler(StageHandler):
    """开发阶段 handler（v2 修订：修复递归 + 注入决策梯）。

    行为：
    1. 调用 SmartConfirmation.check 决定是否需要 confirm
    2. 【修复】直接调用 _dispatch_via_claude_code（绕过递归）
    3. 注入 Ponytail 决策梯到 context dict
    4. 把输出写入 iter_ctx
    """

    name = "dev"
    kind = "dev"

    def __init__(
        self,
        dispatcher_adapter=None,
        smart_confirmation=None,
        auto_skill_loader=None,
        ponytail_engine: "Optional[PonytailRulesetEngine]" = None,
        project_root: Optional[str] = None,
        ponytail_mode: "Optional[PonytailMode]" = None,
    ):
        """构造 DevHandler。

        Args:
            dispatcher_adapter: DispatcherAdapter 实例（保留用于兼容性，实际不再调用其 invoke）
            smart_confirmation: SmartConfirmation 实例
            auto_skill_loader: AutoSkillLoader 实例
            ponytail_engine: Ponytail 决策梯引擎实例（None 则不注入决策梯）
            project_root: 项目根目录（_dispatch_via_claude_code 需要）
            ponytail_mode: 可选模式覆盖（None 则用角色默认强度 solo_coder=FULL）
        """
        self._dispatcher_adapter = dispatcher_adapter
        self._smart_confirmation = smart_confirmation
        self._auto_skill_loader = auto_skill_loader
        # Ponytail 决策梯引擎（线程安全，无状态修改）
        self._ponytail_engine = ponytail_engine
        self._project_root = project_root or "."
        self._ponytail_mode = ponytail_mode

    def do_handle(self, iter_ctx) -> StageResult:
        """实际处理：直接调用 _dispatch_via_claude_code（修复递归）+ 注入决策梯。

        Phase 0 验证后的核心变更：
        - 不再调用 DispatcherAdapter.invoke（会无限递归 autonomous plugin）
        - 直接调用 _dispatch_via_claude_code（真正的 prompt 注入点）
        - 构造 context dict，注入 Ponytail 决策梯
        """
        # 1. 检测相关 skills
        skills_payload = []
        if self._auto_skill_loader is not None:
            try:
                relevant = self._auto_skill_loader.detect_for_task(
                    iter_ctx.current_plan or iter_ctx.run_id
                )
                skills_payload = [
                    {
                        "name": s.name,
                        "description": s.description,
                        "triggers": s.triggers,
                        "path": str(s.path),
                    }
                    for s in relevant
                ]
            except Exception:
                # skill 检测失败不阻塞 dev
                skills_payload = []

        # 2. 构造任务描述
        task = iter_ctx.current_plan or f"完成 Objective: {iter_ctx.run_id}"

        # 3. 通过 legacy 详细结果 API 调用，绕过 autonomous plugin 递归。
        # 4. 构造 context（Ponytail 决策梯注入点）
        #    context 会被 _build_agent_prompt 用 json.dumps 拼到 prompt 末尾
        ponytail_prompt = ""
        if self._ponytail_engine is not None:
            ponytail_prompt = self._ponytail_engine.get_injection_prompt(
                role="solo_coder",
                mode=self._ponytail_mode,
            )

        task_id = iter_ctx.task_id or iter_ctx.run_id
        context = {
            "run_id": iter_ctx.run_id,
            "task_id": task_id,
            "project_root": str(iter_ctx.project_root),
            "timestamp": datetime.now().isoformat(),
            "iter_index": iter_ctx.iter_index,
            "karpathy_principles": {
                "think_before_coding": "明确假设、问清楚、不隐藏困惑",
                "simplicity_first": "最小代码、无 speculative features",
                "surgical_changes": "只改必要的、不改无关的",
                "goal_driven": "定义成功标准、验证检查点",
            },
            # 【新增】Ponytail 决策梯注入（作为 Karpathy Simplicity First 的可执行步骤）
            "ponytail_decision_ladder": ponytail_prompt,
            # 【新增】skills 注入（修复 auto_skills 链路断裂）
            "auto_skills": skills_payload,
        }

        # 5. 调用详细结果 API；旧 bool API 仍由 legacy 保留给其他调用方。
        import dispatch.legacy as legacy_dispatch

        _invoke_claude_code_detailed = legacy_dispatch._invoke_claude_code_detailed

        extra_context = {
            "run_id": iter_ctx.run_id,
            "task_id": task_id,
            "attempt_id": iter_ctx.attempt_id,
            "tasklist_id": iter_ctx.tasklist_id,
            "ticket_id": task_id if iter_ctx.tasklist_id else "",
            "execution_id": "" if iter_ctx.tasklist_id else task_id,
            "is_ticket_id": bool(iter_ctx.tasklist_id),
            "iter_index": iter_ctx.iter_index,
            "project_root": str(iter_ctx.project_root),
            "objective": iter_ctx.objective,
            "plan": iter_ctx.current_plan,
            "requirement_ids": list(getattr(iter_ctx, "requirement_ids", []) or []),
            "acceptance_criteria": list(getattr(iter_ctx, "acceptance_criteria", []) or []),
            "spec_refs": list(getattr(iter_ctx, "spec_refs", []) or []),
            "previous_evidence_ids": list(getattr(iter_ctx, "previous_evidence_ids", []) or []),
            "allowed_paths": list(iter_ctx.allowed_paths or []),
            "protected_paths": list(iter_ctx.protected_paths or []),
            "base_sha": iter_ctx.base_sha,
            "ticket_contract": {
                "task_id": task_id,
                "requirement_ids": list(getattr(iter_ctx, "requirement_ids", []) or []),
                "acceptance_criteria": list(getattr(iter_ctx, "acceptance_criteria", []) or []),
                "spec_refs": list(getattr(iter_ctx, "spec_refs", []) or []),
            },
            "no_commit": True,
            "no_push": True,
            "commit_policy": "only controller may commit explicit owned paths",
        }
        # v2.15：共享状态目录 = <run_dir>/context；适配器据此生成任务简报、
        # 读取当前任务工作集并回写 agent_result/scratchpad。
        evidence_store = getattr(iter_ctx, "evidence_store", None)
        run_dir = getattr(evidence_store, "run_dir", None) if evidence_store is not None else None
        # 仅接受真实路径类型，避免测试替身/MagicMock 的假 run_dir 被拼成磁盘路径。
        from pathlib import Path

        if isinstance(run_dir, (str, Path)) and str(run_dir):
            extra_context["state_dir"] = str(Path(run_dir) / "context")
        result = _invoke_claude_code_detailed(
            agent_type="solo_coder",
            task=task,
            task_id=task_id,
            project_root=str(iter_ctx.project_root),
            progress={},
            ponytail_prompt=ponytail_prompt,
            extra_context=extra_context,
        )
        output = str(result.get("output", "") or "")
        success = bool(result.get("success"))
        error = str(result.get("error", "") or "")
        lease_checker = getattr(iter_ctx, "lease_checker", None)
        tasklist_id = getattr(iter_ctx, "tasklist_id", "")
        if success and isinstance(tasklist_id, str) and tasklist_id and callable(lease_checker):
            lease_error = lease_checker()
            if lease_error:
                success = False
                error = f"lease_lost after agent call: {lease_error}"
        iter_ctx.agent_output = output
        iter_ctx.token_used = int(result.get("tokens", 0) or 0)
        evidence_record = self._record_agent_evidence(iter_ctx, result, task)

        if success:
            return StageResult(
                kind="success",
                summary="dev 执行成功（_invoke_claude_code_detailed）",
                artifacts={
                    "output": output,
                    "agent_dispatch_executed": True,
                    "error": error,
                    "tokens": iter_ctx.token_used,
                    "skills_used": [s["name"] for s in skills_payload],
                    "ponytail_injected": bool(ponytail_prompt),
                    "evidence_ids": [evidence_record.evidence_id] if evidence_record else [],
                    "adapter_result": {
                        key: value for key, value in result.items()
                        if key in ("request_id", "timed_out", "status", "platform")
                    },
                },
            )
        timed_out = bool(result.get("timed_out"))
        return StageResult(
            kind="retriable",
            summary=(
                "dev 执行失败（dispatch_failed: "
                + ("host_llm_timeout" if timed_out else error or "adapter success=False")
                + "）"
            ),
            error=error or "_invoke_claude_code_detailed failed",
            artifacts={
                "output": output,
                "tokens": iter_ctx.token_used,
                "timed_out": timed_out,
                "evidence_ids": [evidence_record.evidence_id] if evidence_record else [],
            },
        )

    @staticmethod
    def _record_agent_evidence(iter_ctx, result, task: str):
        """把真实 Agent 输出写入统一 Evidence；存储故障不得伪造成功证据。"""
        store = getattr(iter_ctx, "evidence_store", None)
        if store is None:
            return None
        from engineering.contracts import AgentCallResult

        call_result = AgentCallResult.from_adapter(result)
        return store.append_agent_result(
            call_result,
            stage="dev",
            kind="agent-dev",
            task_id=iter_ctx.task_id,
            attempt_id=iter_ctx.attempt_id,
            iter_index=iter_ctx.iter_index,
            tasklist_id=iter_ctx.tasklist_id,
            summary=task[:300],
            metadata={"plan": iter_ctx.current_plan[:4000]},
        )


__all__ = ["DevHandler"]
