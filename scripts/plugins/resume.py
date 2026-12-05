"""GoalResumePlugin — Phase 13/14 引入的 Goal 续跑功能插件化（priority=20，状态变更）。"""

import argparse
from typing import Set
from plugins.base import GoalCommandPlugin
from dispatcher.plugin_context import PluginContext


class GoalResumePlugin(GoalCommandPlugin):
    """Phase 13/14 引入的 Goal 续跑功能插件化（priority=20，状态变更）。"""

    @property
    def name(self) -> str:
        return "goal-resume"

    @property
    def priority(self) -> int:
        return 20  # STATE_MUTATION_LOW

    @property
    def mutex_with(self) -> Set[str]:
        # Phase 18：与 autonomous 互斥
        # Loop Engineering：与 loop-engineering 互斥
        return {
            "goal-cancel",
            "goal-graph",
            "multi-goal",
            "loop",
            "autonomous",
            "loop-engineering",
            "project-full-lifecycle",
        }

    @property
    def requires_task(self) -> bool:
        return False

    def matches(self, args: argparse.Namespace) -> bool:
        return getattr(args, "goal_resume", None) is not None

    def execute(self, args: argparse.Namespace, ctx: PluginContext) -> bool:
        from dispatch.legacy import dispatch_agent_v2_with_goal_resume

        goal_id = args.goal_resume
        max_resume_count = getattr(args, "goal_max_resume_count", 3)

        # legacy 入口保留 max_resume_count 形参但历史实现未消费它；在插件边界
        # 显式应用用户覆盖值，避免 CLI 参数静默失效。未显式传入时不修改 Goal。
        if getattr(args, "goal_max_resume_count_explicit", False):
            from loop_goal import GoalRegistry

            registry = GoalRegistry(
                storage_root=str(ctx.project_root / ".trae" / "goals")
            )
            try:
                goal = registry.get_goal_or_raise(goal_id)
                goal.max_resume_count = max_resume_count
                registry.update_goal(goal)
                ctx.log(
                    f"⚙️ 已设置 Goal {goal_id} 续跑上限：{max_resume_count}",
                    "INFO",
                )
            except Exception as exc:
                ctx.log(f"❌ 更新 Goal 续跑上限失败：{exc}", "ERROR")
                ctx.extra["exit_code"] = 1
                return False

        ctx.log(
            f"🔄 Phase 16 检测到续跑模式：goal={goal_id} "
            f"force={getattr(args, 'goal_resume_force', False)} "
            f"max_resume_count={max_resume_count}",
            "INFO",
        )
        return dispatch_agent_v2_with_goal_resume(
            goal_id=goal_id,
            force=getattr(args, "goal_resume_force", False),
            max_resume_count=max_resume_count,
            project_root=str(ctx.project_root),
        )
