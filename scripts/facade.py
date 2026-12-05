"""V3 兼容层：保持旧 API 100% 工作。

设计原则：
- 完整 re-export 11 个旧符号（B-2 修复：不是 5 个）
- 旧 CLI 入口（main_compat）继续可用
- 旧 import 路径（from trae_agent_dispatch_v2 import ...）通过薄壳 re-export 工作
- 风险-2 修正：恢复与 god module 同等 6 模式豁免的 --task 必填校验
- 风险-5 修正：dry_run 短路在 dispatcher 内部实现（PluginContext.dry_run 字段驱动）
- Phase 17：_start_hot_reload_if_enabled（v3 §2.9）— 启动 HotReloadWatcher
  + atexit 清理 + weakref 防重复（v3 P1-8）
"""

import atexit
import logging
import weakref
from pathlib import Path
from threading import RLock
from typing import Optional

# 1. re-export 11 个符号（B-2 完整列表）
from dispatch.legacy import (  # noqa: F401
    log,  # 多处 test 引用
    dispatch_agent_v2,  # 2 处 test
    dispatch_agent,  # plan 列入
    dispatch_agent_v2_with_loop_goal,  # 4 处 test
    dispatch_agent_v2_with_goal_resume,  # 1 处 test
    dispatch_agent_v2_with_multi_goal,  # 1 处 test
    dispatch_agent_v2_with_goal_cancel,  # 1 处 test
    dispatch_agent_v2_with_goal_graph,  # 4 处 dag_visualizer_integration test
    _is_overall_success,  # 3 处 test_loop_goal
    _module_level_single_dispatch,  # 2 处 test_goal_orchestrator
)
from cli.parser import (  # 4 处 test 引用  # noqa: F401
    parse_arguments,
    validate_auto_stage_order,
    validate_fusion_args,
)


# Phase 17 v3 P1-8：模块级跟踪所有已启动的 watcher（weakref 防泄漏）
_watcher_refs: "set[weakref.ref]" = set()
_watcher_tracking_lock: RLock = RLock()
_facade_logger: logging.Logger = logging.getLogger("facade")


# 2. 旧 main 入口（保证 19 处外部 import 站点继续工作）
def main_compat() -> int:
    """兼容旧 main() — 走新 dispatcher 路径。

    Returns:
        int: 进程退出码（0=成功，1=执行失败，2=预检/参数错误，
        3=旧 autonomous stop_when，4=等待用户补充信息）
    """
    args = parse_arguments()
    return _dispatch_through_v3(args)


def _dispatch_through_v3(args) -> int:
    """通过 V3 dispatcher 执行（与旧 main() 行为一致）。

    风险-2 修正：恢复与 god module 同等 6 模式豁免的 --task 必填校验
    风险-5 修正：dry_run 短路在 dispatcher 内部实现（ctx.dry_run 字段）

    Args:
        args: argparse.Namespace

    Returns:
        int: 进程退出码
    """
    from dispatcher.goal_dispatcher import GoalDispatcher
    from dispatcher.plugin_context import PluginContext
    from dispatcher.errors import MutexViolationError
    from plugins import BUILTIN_PLUGINS

    # 项目根目录校验（与 god module line 1317-1322 行为一致）
    project_root = Path(args.project_root).resolve()
    if not project_root.exists() or not project_root.is_dir():
        log(f"❌ 项目根目录不存在或不是目录：{project_root}", "ERROR")
        return 2

    # 单独使用 --lifecycle-resume 也显式选择八阶段模式；必须在文档预检和
    # dispatcher.matches 之前设置，且不激活 autonomous。
    lifecycle_resume_present = bool(getattr(args, "resume_run_id", None))
    if lifecycle_resume_present:
        args.project_full_lifecycle = True

    fusion_error = validate_fusion_args(args, project_root)
    if fusion_error:
        log(f"❌ CLI 参数预检失败：{fusion_error}", "ERROR")
        return 2
    auto_mode_present = bool(
        getattr(args, "autonomous", False)
        or (getattr(args, "auto_resume", None) and not lifecycle_resume_present)
        or getattr(args, "auto_resume_latest", False)
    )
    stage_error = validate_auto_stage_order(args)
    if stage_error:
        # 架构 §5.1：未知 auto-stage-order 属运行参数错误，退出 1。
        log(f"❌ 执行参数无效：{stage_error}", "ERROR")
        return 1
    if getattr(args, "auto_review", False) and auto_mode_present:
        # 显式 auto-review 等价于在 Ralph 阶段序列末尾加入 review；
        # 已存在时不重复追加，后续 _build_stage_handlers 会构造 ReviewHandler。
        raw_stages = getattr(args, "auto_stage_order", None) or "plan,dev,verify,fix"
        stages = [part.strip() for part in raw_stages.split(",") if part.strip()]
        if "review" not in stages:
            stages.append("review")
        args.auto_stage_order = ",".join(stages)
    confirm_mode = getattr(args, "auto_confirm_mode", "smart")
    if confirm_mode != "smart":
        # 当前 SmartConfirmation 只有统一风险策略，没有等价的纯白名单/
        # 黑名单模式；明确报不支持，不能静默按 smart 执行。
        log(
            f"❌ --auto-confirm-mode={confirm_mode} 当前未接入执行策略；"
            "仅支持 smart，或通过 --approval-file 提供显式审批",
            "ERROR",
        )
        return 2
    if getattr(args, "test_command", None):
        # 独立 lifecycle 入口约定 test_command 优先；同步给 Ralph 旧字段，
        # 使同一参数在两条执行链上具有一致含义。
        args.auto_test_command = args.test_command
    if getattr(args, "auto_resume", None) and getattr(args, "auto_resume_latest", False):
        log("❌ --auto-resume 与 --auto-resume-latest 互斥", "ERROR")
        return 2
    if getattr(args, "auto_commit", False) and getattr(args, "auto_no_commit", False):
        log(
            "⚠️ --auto-commit 与 --auto-no-commit 同时出现："
            "no-commit 优先，本次不自动提交",
            "WARNING",
        )
        args.auto_commit = False

    review_base = getattr(args, "review_base", None)
    if review_base:
        if review_base.startswith("-"):
            log("❌ --review-base 必须是有效 commit-ish，不能以 '-' 开头（防选项注入）", "ERROR")
            return 1
        import subprocess

        try:
            resolved_base = subprocess.run(
                ["git", "rev-parse", "--verify", f"{review_base}^{{commit}}", "--"],
                cwd=str(project_root),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log(f"❌ --review-base 解析失败：{exc}", "ERROR")
            return 1
        if resolved_base.returncode != 0:
            detail = (resolved_base.stderr or resolved_base.stdout or "").strip()
            log(f"❌ --review-base 不是有效 commit-ish：{review_base}（{detail}）", "ERROR")
            return 1

    # 构建 PluginContext（风险-5 修正：dry_run 由 dispatcher 内部检查）
    ctx = PluginContext(
        project_root=project_root,
        log=log,
        dry_run=getattr(args, "dry_run", False),
        verbose=getattr(args, "verbose", False),
        agent_type=getattr(args, "agent", "auto"),
    )

    # 互斥预校验（替代 god module line 1326-1334 的硬编码 if-elif 链）
    dispatcher = GoalDispatcher(plugins=list(BUILTIN_PLUGINS))
    try:
        dispatcher.validate_mutex(args)
    except MutexViolationError as e:
        log(f"❌ {e}", "ERROR")
        return 2

    # v2.10 + v2.11：特殊模式 flag 的统一互斥校验（放在路由分发之前，确保任何顺序下互斥都生效）
    proposal_mode = getattr(args, "proposal_review", False)
    research_only = getattr(args, "industry_research_only", False)
    review_only = getattr(args, "proposal_review_only", False)
    proposal_flags_present = proposal_mode or research_only or review_only

    bfa_mode = getattr(args, "business_flow_analysis", False)
    bfa_design_only = getattr(args, "business_flow_design_only", False)
    bfa_flags_present = bfa_mode or bfa_design_only

    bt_mode = getattr(args, "browser_test", False)
    bt_plan_only = getattr(args, "browser_test_plan_only", False)
    bt_exec_only = getattr(args, "browser_test_exec_only", False)
    bt_flags_present = bt_mode or bt_plan_only or bt_exec_only

    autonomous_present = auto_mode_present
    lifecycle_present = getattr(args, "project_full_lifecycle", False)
    long_task_present = autonomous_present or lifecycle_present
    loop_present = getattr(args, "loop", 1) and getattr(args, "loop", 1) > 1
    multi_goal_present = bool(getattr(args, "multi_goal", None))

    lifecycle_doc_flags = (
        ("prd_path", "--prd-path"),
        ("architecture_path", "--architecture-path"),
        ("ui_design_path", "--ui-design-path"),
        ("test_plan_path", "--test-plan-path"),
        ("spec_path", "--spec-path"),
    )
    if not lifecycle_present:
        ignored_docs = [flag for attr, flag in lifecycle_doc_flags if getattr(args, attr, None)]
        if ignored_docs:
            log(
                "❌ 以下输入参数仅由 --project-full-lifecycle 消费，请显式启用该模式："
                + "、".join(ignored_docs),
                "ERROR",
            )
            return 2

    if lifecycle_present:
        lifecycle_conflicts = (
            ("autonomous", autonomous_present),
            ("loop-engineering", getattr(args, "loop_engineering", False)),
            ("multi-goal", multi_goal_present),
            ("goal-resume", bool(getattr(args, "goal_resume", None))),
            ("goal-cancel", bool(getattr(args, "goal_cancel", None))),
            ("goal-graph", bool(getattr(args, "goal_graph", None))),
            ("loop", loop_present),
            ("goal", getattr(args, "goal", None) is not None),
        )
        conflict_names = [name for name, present in lifecycle_conflicts if present]
        if conflict_names:
            log(
                "❌ --project-full-lifecycle 与以下模式互斥："
                + "、".join(conflict_names),
                "ERROR",
            )
            return 2

    unsupported_goal_relations = []
    if getattr(args, "goal_parent", None):
        unsupported_goal_relations.append("--goal-parent")
    if getattr(args, "goal_depends_explicit", False) or getattr(args, "goal_depends", None):
        unsupported_goal_relations.append("--goal-depends")
    if (
        getattr(args, "goal_aggregation_explicit", False)
        or getattr(args, "goal_aggregation", "AND") != "AND"
    ):
        unsupported_goal_relations.append("--goal-aggregation")
    if unsupported_goal_relations:
        log(
            "❌ 当前单 Goal 创建路径不支持 "
            + "、".join(unsupported_goal_relations)
            + "；这些参数仅用于已有多 Goal DAG，请先通过 GoalRegistry/TaskList 建立关系",
            "ERROR",
        )
        return 2

    # proposal-review 与 business-flow-analysis 互斥
    if proposal_flags_present and bfa_flags_present:
        log("❌ --proposal-review 系列与 --business-flow-analysis 系列互斥，不能同时使用", "ERROR")
        return 2

    # v2.12：browser-test 系列与 proposal-review / business-flow-analysis 互斥
    if bt_flags_present and (proposal_flags_present or bfa_flags_present):
        log("❌ --browser-test 系列与 --proposal-review / --business-flow-analysis 系列互斥，不能同时使用", "ERROR")
        return 2

    # 特殊模式之间内部互斥（browser-test 三个子模式只能选一个）
    if sum([bt_mode, bt_plan_only, bt_exec_only]) > 1:
        log("❌ --browser-test / --browser-test-plan-only / --browser-test-exec-only 三者互斥，只能选一个", "ERROR")
        return 2

    # proposal-review 与长任务 / --loop / --multi-goal 互斥
    if proposal_flags_present:
        if long_task_present:
            log("❌ --proposal-review 系列与 autonomous/project-full-lifecycle 互斥", "ERROR"); return 2
        if loop_present:
            log("❌ --proposal-review 系列与 --loop 互斥", "ERROR"); return 2
        if multi_goal_present:
            log("❌ --proposal-review 系列与 --multi-goal 互斥", "ERROR"); return 2

    # business-flow-analysis 与长任务 / --loop / --multi-goal 互斥
    if bfa_flags_present:
        if long_task_present:
            log("❌ --business-flow-analysis 与 autonomous/project-full-lifecycle 互斥", "ERROR"); return 2
        if loop_present:
            log("❌ --business-flow-analysis 与 --loop 互斥", "ERROR"); return 2
        if multi_goal_present:
            log("❌ --business-flow-analysis 与 --multi-goal 互斥", "ERROR"); return 2

    # v2.12：browser-test 与长任务 / --loop / --multi-goal 互斥
    if bt_flags_present:
        if long_task_present:
            log("❌ --browser-test 系列与 autonomous/project-full-lifecycle 互斥", "ERROR"); return 2
        if loop_present:
            log("❌ --browser-test 系列与 --loop 互斥", "ERROR"); return 2
        if multi_goal_present:
            log("❌ --browser-test 系列与 --multi-goal 互斥", "ERROR"); return 2

    # --- 路由分发 ---

    # v2.10：proposal-review 系列路由
    if proposal_flags_present:
        return _handle_proposal_review_mode(
            args, project_root, proposal_mode, research_only, review_only
        )

    # v2.11：business-flow-analysis 系列路由
    if bfa_flags_present:
        return _handle_business_flow_analysis_mode(
            args, project_root, bfa_mode, bfa_design_only
        )

    # v2.12：browser-test 系列路由
    if bt_flags_present:
        return _handle_browser_test_mode(
            args, project_root, bt_mode, bt_plan_only, bt_exec_only
        )

    # Phase 17 v3 §2.9：启动 hot reload watcher（如启用）
    # 关键：放在 validate_mutex 之后（避免无效 args 启动 watcher）
    _start_hot_reload_if_enabled(dispatcher, args, project_root)

    # 风险-2 修正：--task 必填校验（与 god module line 1339-1348 行为一致）
    # 排除模式：goal_graph / goal_cancel / goal_resume / multi_goal /
    #          loop > 1 / goal 不为 None
    if not getattr(args, "task", "") and not (
        getattr(args, "goal_graph", None)
        or getattr(args, "goal_cancel", None)
        or getattr(args, "goal_resume", None)
        or getattr(args, "multi_goal", None)
        or getattr(args, "loop", 1) > 1
        or getattr(args, "goal", None) is not None
        or getattr(args, "loop_engineering", False)
        or lifecycle_present
        or auto_mode_present
    ):
        log(
            "❌ --task 必填（除非使用 --goal-graph / --goal-cancel / "
            "--goal-resume / --multi-goal / --loop / --goal / "
            "--loop-engineering / --project-full-lifecycle / --autonomous 模式）",
            "ERROR",
        )
        return 2

    # 任务文件校验（相对路径统一基于 project_root；绝对路径须位于项目内）
    if getattr(args, "task_file", None):
        task_file = _resolve_project_input(
            project_root, args.task_file, "--task-file", must_exist=True
        )
        if task_file is None:
            return 2
        if not task_file.is_file():
            log(f"❌ 任务文件不是普通文件：{task_file}", "ERROR")
            return 2

    # 调度（V3 dispatcher 入口）
    result = dispatcher.dispatch(args, ctx)

    if result.skipped_reason == "dry_run":
        # 风险-5 修正：dispatcher 内部 dry_run 短路
        log("🔄 模拟模式：不实际调用智能体", "WARNING")
        log(f"   将调度智能体：{args.agent}", "WARNING")
        log(f"   任务：{args.task}", "WARNING")
        log("✅ 模拟完成", "SUCCESS")
        return 0

    if result.skipped_reason == "no_match":
        # 无插件匹配 → 默认 dispatch_agent_v2（与 god module line 1446-1453 行为一致）
        success = dispatch_agent_v2(
            agent_type=args.agent,
            task=args.task,
            project_root=str(project_root),
        )
        return 0 if success else 1

    # 有 plugin 匹配：插件显式 exit_code 优先（0/1/2/3/4/130）；
    # 未写 ctx.extra 的旧插件继续按 bool(result.success) 映射 0/1。
    explicit_exit_code = ctx.extra.get("exit_code")
    if explicit_exit_code is not None:
        try:
            return int(explicit_exit_code)
        except (TypeError, ValueError):
            log(f"❌ 插件返回非法 exit_code：{explicit_exit_code!r}", "ERROR")
            return 1
    return 0 if result.success else 1


# === Phase 17 v3 §2.9：hot reload watcher 启动 + 清理 ===


def _start_hot_reload_if_enabled(
    dispatcher: "object",  # GoalDispatcher
    args,
    project_root: Path,
) -> "Optional[object]":  # Optional[HotReloadWatcher]
    """Phase 17 v3：根据 args 启动 hot reload watcher。

    行为：
    - args.hot_reload == False → 不启动，返回 None
    - args.hot_reload == True → 启动 watcher + atexit 注册清理
    - args.hot_reload is None → assert 兜底（v3 P1-5）

    Args:
        dispatcher: 已构造的 GoalDispatcher
        args: parse_arguments() 结果
        project_root: 项目根目录（Path；用于 drop-in 路径安全校验）

    Returns:
        HotReloadWatcher 实例 or None
    """
    # v3 P1-5 兜底
    enabled = getattr(args, "hot_reload", None)
    assert enabled is not None, (
        "args.hot_reload is None — parser 解析异常，"
        "请检查 --hot-reload/--no-hot-reload 配置"
    )
    if not enabled:
        _facade_logger.info("[facade] hot reload 显式禁用（--no-hot-reload）")
        return None

    # v3 P0-7 第三层：facade 串联（即使 parser 漏过 + watcher 兜底）
    # 注解：args.hot_reload_dir 已被 parser type 校验（CLI 第一层）
    drop_in_dir = Path(getattr(args, "hot_reload_dir", "plugins_extra"))
    poll_interval = float(getattr(args, "hot_reload_interval", 5.0))

    try:
        # 延迟 import：避免 HotReloadWatcher 自身 import 异常阻断 facade 加载
        from dispatcher.hot_reload_watcher import HotReloadWatcher

        watcher = HotReloadWatcher(
            dispatcher=dispatcher,
            drop_in_dir=drop_in_dir,
            project_root=project_root,
            poll_interval=poll_interval,
        )
    except Exception as e:
        # watcher 构造失败不阻断 main 流程（生产友好）
        _facade_logger.error(f"[facade] watcher 启动失败：{e}")
        return None

    # 启动 + 等待首次扫描完成（v3 P0-4：避免 dispatch 早于首次扫描）
    watcher.start()
    if not watcher.wait_initial_scan(timeout=30.0):
        _facade_logger.warning(
            "[facade] watcher 初始扫描 30s 超时（drop-in 目录异常大？）"
        )

    # v3 P1-8：weakref 跟踪 + atexit 注册（多 dispatcher 防重复）
    with _watcher_tracking_lock:
        _watcher_refs.add(weakref.ref(watcher, _watcher_refs.discard))
        # 只对第一个 watcher 注册 atexit（避免重复 cleanup）
        if len(_watcher_refs) == 1:
            atexit.register(_cleanup_all_watchers)
    return watcher


def _cleanup_all_watchers() -> None:
    """Phase 17 v3 P1-8：atexit hook，清理所有活跃 watcher。"""
    with _watcher_tracking_lock:
        refs = list(_watcher_refs)
    for ref in refs:
        watcher = ref()
        if watcher is not None:
            _safe_watcher_stop(watcher)


def _safe_watcher_stop(watcher) -> None:
    """Phase 17 v3 P1-7：异常隔离的 stop，atexit 不能抛异常。"""
    try:
        watcher.stop(timeout=5.0)
    except Exception as e:
        _facade_logger.warning(f"[facade] watcher.stop 异常：{e}")


def _resolve_project_input(
    project_root: Path,
    value: str,
    flag: str,
    *,
    must_exist: bool = True,
    expect_dir: bool = False,
) -> Optional[Path]:
    """解析 CLI 文件/目录输入；相对路径不得越出 project_root。

    显式绝对路径按架构 §5.1 作为用户只读输入允许读取；相对路径统一以
    project_root 为基准，而不是启动 shell 的 cwd。失败时记录日志并返回 None。
    """
    raw = Path(value).expanduser()
    if raw.is_absolute():
        candidate = raw.resolve()
    else:
        root = project_root.resolve()
        candidate = (root / raw).resolve()
        if candidate != root and root not in candidate.parents:
            log(f"❌ {flag} 相对路径越出项目根：{value} → {candidate}", "ERROR")
            return None

    if must_exist and not candidate.exists():
        log(f"❌ {flag} 指定路径不存在：{candidate}", "ERROR")
        return None
    if expect_dir and not candidate.is_dir():
        log(f"❌ {flag} 必须是目录：{candidate}", "ERROR")
        return None
    if not expect_dir and not candidate.is_file():
        log(f"❌ {flag} 必须是普通文件：{candidate}", "ERROR")
        return None
    return candidate


# === v2.10：方案撰写全流程 Proposal Review 工作流处理 ===


def _handle_proposal_review_mode(
    args,
    project_root: Path,
    proposal_mode: bool,
    research_only: bool,
    review_only: bool,
) -> int:
    """v2.10：处理 proposal-review 系列 flag；返回 0 或预检码 2。

    此工作流是提示词层执行的——宿主 LLM 负责按 SKILL.md 的五阶段定义
    执行业界调研→方案撰写→多角色交叉评审→共识收敛→闭环修改。
    脚本层仅做最小拦截，输出结构化指令供宿主 LLM 接管。

    Args:
        args: argparse.Namespace — CLI 解析结果
        project_root: Path — 项目根目录
        proposal_mode: bool — 完整五阶段工作流
        research_only: bool — 仅 Phase 0 业界调研
        review_only: bool — 仅 Phase 2-3 多角色评审
    """
    task_desc = args.task or "(未指定任务)"
    max_iterations = getattr(args, "proposal_max_iterations", 3)
    consensus_threshold = getattr(args, "proposal_consensus_threshold", 2)
    proposal_doc = getattr(args, "proposal_doc", None)

    log("=" * 60, "INFO")
    log("📋 v2.10 方案撰写全流程（Proposal Review Workflow）已启动", "INFO")
    log("=" * 60, "INFO")
    log(f"📌 项目根目录: {project_root}", "INFO")
    log(f"📌 任务描述: {task_desc}", "INFO")

    # 根据模式输出对应的工作流指令
    if research_only:
        log("\n【模式】仅执行 Phase 0：业界最佳实践调研", "INFO")
        log("=" * 40, "INFO")
        log("📖 宿主 LLM 执行指令：", "INFO")
        log("  请读取 docs/spec/role-prompts/industry-research-prompt.md", "INFO")
        log("  按其中定义的五步骤执行业界调研：", "INFO")
        log("    Step 1 - 关键词提取（从任务描述中提取核心技术关键词）", "INFO")
        log("    Step 2 - 多路径并行搜索（WebSearch + 浏览器深度阅读）", "INFO")
        log("    Step 3 - 信息交叉验证（至少 2-3 个独立来源确认）", "INFO")
        log("    Step 4 - 结构化整理（主流方案对比矩阵 + 项目适配分析）", "INFO")
        log("    Step 5 - 产出调研报告（docs/proposals/{task-id}/industry-research.md）", "INFO")
        log("", "INFO")
        log("  ⚠️ 强制约束：所有结论必须有真实来源支撑（禁止凭空生成）", "WARNING")

    elif review_only:
        log("\n【模式】仅执行 Phase 2-3：多角色交叉评审 + 共识收敛", "INFO")
        log("=" * 40, "INFO")

        if not proposal_doc:
            log("❌ --proposal-review-only 需要配合 --proposal-doc 指定待评审方案路径", "ERROR")
            return 2

        proposal_path = _resolve_project_input(
            project_root, proposal_doc, "--proposal-doc"
        )
        if proposal_path is None:
            return 2

        log(f"📖 待评审方案: {proposal_path}", "INFO")
        log("📖 宿主 LLM 执行指令：", "INFO")
        log("  Phase 2 - 4 角色独立评审（必须扫描项目最新代码）", "INFO")
        log("    角色 1: 架构师 — docs/spec/role-prompts/proposal-architect-review.md", "INFO")
        log("    角色 2: 产品经理 — docs/spec/role-prompts/proposal-pm-review.md", "INFO")
        log("    角色 3: 测试专家 — docs/spec/role-prompts/proposal-test-review.md", "INFO")
        log("    角色 4: 独立开发者 — docs/spec/role-prompts/proposal-coder-review.md", "INFO")
        log("", "INFO")
        log("  Phase 3 - 共识收敛", "INFO")
        log(f"    共识阈值: ≥ {consensus_threshold} 个角色同时提出 = 共识问题", "INFO")
        log("", "INFO")
        log("  ⚠️ 强制约束：每个评审必须扫描项目最新代码并引用具体文件路径/行号", "WARNING")

    else:  # proposal_mode（完整五阶段）
        log("\n【模式】完整五阶段方案撰写全流程", "INFO")
        log("=" * 40, "INFO")
        log(f"📖 宿主 LLM 执行指令（按 SKILL.md 「方案撰写全流程」章节）：", "INFO")
        log("", "INFO")
        log("  Phase 0 — 业界调研（真实执行，禁止凭空生成）", "INFO")
        log("    Prompt: docs/spec/role-prompts/industry-research-prompt.md", "INFO")
        log("    工具: WebSearch 多路并行搜索 + 浏览器插件深度阅读", "INFO")
        log("", "INFO")
        log("  Phase 1 — 方案撰写（结合调研 + 项目代码）", "INFO")
        log("    必须扫描项目最新代码，引用业界调研结论，定义清晰验收标准", "INFO")
        log("", "INFO")
        log("  Phase 2 — 多角色交叉评审（4 角色并行）", "INFO")
        log("    架构师 / 产品经理 / 测试专家 / 独立开发者", "INFO")
        log("    每个角色必须扫描项目最新代码并引用具体文件路径/行号", "INFO")
        log("", "INFO")
        log("  Phase 3 — 共识收敛", "INFO")
        log(f"    共识阈值: ≥ {consensus_threshold} 个角色同时提出 = 共识问题", "INFO")
        log("", "INFO")
        log("  Phase 4 — 根据共识修改 + 闭环判定", "INFO")
        log(f"    最大迭代次数: {max_iterations}（超过则输出当前方案交由用户裁决）", "INFO")
        log("", "INFO")
        log("  ⚠️ 强制约束清单（v2.10 绝对禁止）：", "WARNING")
        log("    ❌ 跳过业界调研直接开始写方案", "WARNING")
        log("    ❌ 凭空捏造业界最佳实践", "WARNING")
        log("    ❌ 评审时不结合项目代码", "WARNING")
        log("    ❌ 跳过共识收敛直接修改", "WARNING")
        log("    ❌ 无限循环不收敛", "WARNING")

    log("", "INFO")
    log("✅ 工作流指令已输出，宿主 LLM 请按以上指令执行。", "SUCCESS")
    log("   详细说明见 SKILL.md 「方案撰写全流程」章节", "INFO")
    return 0


# === v2.11：业务动线分析与页面设计闭环 ===


def _handle_business_flow_analysis_mode(
    args,
    project_root: Path,
    bfa_mode: bool,
    bfa_design_only: bool,
) -> int:
    """v2.11：处理 business-flow-analysis 系列 flag；返回 0 或预检码 2。

    此工作流是提示词层执行的——宿主 LLM 负责按 SKILL.md 六阶段定义
    执行业务动线分析和页面设计闭环。脚本层仅做最小拦截，输出结构化指令。

    架构复用：
    - Phase 0 SU 页面发现 → 复用 v2.9 SU BFS 遍历
    - Phase 3 多角色评审 → 复用 v2.10 proposal-review 闭环
    - Phase 5 UI/UX 测试 → 复用 v2.7 uiux_analyzer + visual_regression

    Args:
        args: argparse.Namespace — CLI 解析结果
        project_root: Path — 项目根目录
        bfa_mode: bool — 完整六阶段工作流（SU→分析→设计→评审→开发→测试）
        bfa_design_only: bool — 跳过分析，直接设计（需 --analysis-report）
    """
    task_desc = args.task or "(未指定任务)"
    skip_su = getattr(args, "skip_su", False)
    su_json_path = getattr(args, "su_json_path", None)
    skip_design = getattr(args, "skip_design", False)
    analysis_report = getattr(args, "analysis_report", None)

    # 显式输入先校验，避免输出“成功”指令后宿主才发现文件不存在。
    resolved_analysis_report = None
    if bfa_design_only:
        if not analysis_report:
            log("❌ --business-flow-design-only 需要配合 --analysis-report 指定分析报告路径", "ERROR")
            return 2
        resolved_analysis_report = _resolve_project_input(
            project_root, analysis_report, "--analysis-report"
        )
        if resolved_analysis_report is None:
            return 2
    if skip_su and su_json_path:
        if _resolve_project_input(project_root, su_json_path, "--su-json-path") is None:
            return 2

    log("=" * 60, "INFO")
    log("🔍 v2.11 业务动线分析与页面设计闭环已启动", "INFO")
    log("=" * 60, "INFO")
    log(f"📌 项目根目录: {project_root}", "INFO")
    log(f"📌 任务描述: {task_desc}", "INFO")

    # 根据模式输出对应的工作流指令
    if bfa_design_only:
        log("\n【模式】跳动线分析，直接进入页面设计", "INFO")
        log("=" * 40, "INFO")

        report_path = resolved_analysis_report
        log(f"📖 分析报告: {report_path}", "INFO")
        log("📖 宿主 LLM 执行指令：", "INFO")
        log("  Phase 2 — 缺失页面详细设计（GAP-DESIGN 9 段式）", "INFO")
        log("    Prompt: docs/spec/role-prompts/page-gap-design.md", "INFO")
        log("    按其中定义的模板，为每个 GAP/BREAK 输出完整设计：", "INFO")
        log("      1. 页面目标（填补哪个断点？）", "INFO")
        log("      2. 用户旅程（来自现有页面 → 跳转回现有页面）", "INFO")
        log("      3. 页面信息架构（独立页/对话框/侧边抽屉？）", "INFO")
        log("      4. 交互流程（加载/空/正常/异常 4 状态）", "INFO")
        log("      5. 数据模型（前端 state + API 契约 + DB 变更）", "INFO")
        log("      6. 路由守卫与权限", "INFO")
        log("      7. 与现有页面的衔接点（★ 强制：精准到代码位置）", "INFO")
        log("      8. 改动范围评估（新增/修改文件数 + 行数）", "INFO")
        log("      9. 验收标准（可测 checklist）", "INFO")
        log("", "INFO")
        log("  ⚠️ Karpathy + Ponytail 约束：", "WARNING")
        log("    优先复用现有组件/API/类型，能用对话框解决不新建页面", "WARNING")
        log("    修改现有文件不超过 5 处，精准到路径和行号范围", "WARNING")

    else:  # bfa_mode（完整六阶段）
        log("\n【模式】完整六阶段业务动线分析闭环", "INFO")
        log("=" * 40, "INFO")
        log("📖 宿主 LLM 执行指令（按 SKILL.md 「业务动线分析」章节）：", "INFO")
        log("", "INFO")

        # Phase 0
        if skip_su:
            log("  Phase 0 — SU 页面发现（已跳过，使用现有产物）", "INFO")
            if su_json_path:
                log(f"    使用产物: {su_json_path}", "INFO")
            log("    从 understanding.json 的 ui.pages + navigation 作为页面全景盘点的数据源", "INFO")
        else:
            log("  Phase 0 — SU 页面发现（复用 v2.9）", "INFO")
            log("    已有 SU 产物 → 直接使用，跳过采集", "INFO")
            log("    无产物时执行：python3 scripts/system_understanding.py --config ... --skip-llm-phase", "INFO")
            log("    产出: understanding.json（含 ui.pages + navigation）", "INFO")
        log("", "INFO")

        # Phase 1
        log("  Phase 1 — 业务动线分析", "INFO")
        log("    Prompt: docs/spec/role-prompts/business-flow-analysis.md", "INFO")
        log("    5 Step：", "INFO")
        log("      Step 1 — 页面全景盘点（SU + 代码扫描 → 完整页面清单 + 业务域分组）", "INFO")
        log("      Step 2 — 流转路径梳理（入口 → 操作 → API → DB → 出口）", "INFO")
        log("      Step 3 — 5 类断点检测（BREAK-1 入口断裂 / BREAK-2 出口断裂 /", "INFO")
        log("                 BREAK-3 前置条件缺失 / BREAK-4 数据衔接断裂 / BREAK-5 业务闭环断裂）", "INFO")
        log("      Step 4 — 5 类漏洞扫描（VULN-1 数据泄漏 / VULN-2 状态不一致 /", "INFO")
        log("                 VULN-3 操作不可达 / VULN-4 边界缺失 / VULN-5 导航不一致）", "INFO")
        log("      Step 5 — 欠缺页面清单（GAP-001 ~ N）", "INFO")
        log("", "INFO")
        log("    ⚠️ 强制约束：每个页面/断点/漏洞必须有 SU 采集或代码证据", "WARNING")
        log("", "INFO")

        if skip_design:
            log("  （--skip-design 已设置，Phase 2-5 跳过）", "WARNING")
        else:
            # Phase 2
            log("  Phase 2 — 缺失页面详细设计（GAP-DESIGN 9 段式）", "INFO")
            log("    Prompt: docs/spec/role-prompts/page-gap-design.md", "INFO")
            log("    为每个 GAP/BREAK 输出完整设计（页面目标→用户旅程→...→验收标准）", "INFO")
            log("", "INFO")

            # Phase 3
            log("  Phase 3 — 多角色交叉评审（复用 v2.10 proposal-review）", "INFO")
            log("    4 角色独立评审 + 共识收敛（≥2 角色同时提出 = 共识问题）", "INFO")
            log("    最多 3 轮闭环修改", "INFO")
            log("", "INFO")

            # Phase 4
            log("  Phase 4 — 执行开发", "INFO")
            log("    独立开发者按 GAP-DESIGN 逐条实现", "INFO")
            log("    验收标准必须全部通过 + 新增代码必须有单元测试", "INFO")
            log("", "INFO")

            # Phase 5
            log("  Phase 5 — UI/UX 视觉测试（复用 v2.7）", "INFO")
            log("    python3 scripts/uiux_analyzer.py --url {test_url} --out uiux_report.json", "INFO")
            log("    python3 scripts/visual_regression.py --baseline ... --current ... --out diff_report.json", "INFO")
            log("    测试维度：可访问性/交互质量/布局响应式/UX 反模式/视觉回归", "INFO")
            log("", "INFO")

        log("  ⚠️ 强制约束清单（v2.11 绝对禁止）：", "WARNING")
        log("    ❌ 凭空分析/设计（必须有 SU 产物或代码证据）", "WARNING")
        log("    ❌ 断点/漏洞描述模糊（必须精准到具体页面/组件/API）", "WARNING")
        log("    ❌ 设计不标注与现有页面的衔接点（入口/出口必须到代码位置）", "WARNING")
        log("    ❌ 复用路径上新增不必要的组件/API", "WARNING")
        if not skip_design:
            log("    ❌ 跳过 UI/UX 测试就认定完成", "WARNING")

    log("", "INFO")
    log("✅ 工作流指令已输出，宿主 LLM 请按以上指令执行。", "SUCCESS")
    log("   详细说明见 SKILL.md 「业务动线分析与页面设计闭环」章节", "INFO")
    return 0


# === v2.12：浏览器端页面功能与视觉测试闭环 ===


def _handle_browser_test_mode(
    args,
    project_root: Path,
    bt_mode: bool,
    bt_plan_only: bool,
    bt_exec_only: bool,
) -> int:
    """v2.12：处理 browser-test 系列 flag；返回 0 或预检码 2。

    提示词层工作流——测试规划/评审/执行由宿主 LLM 驱动浏览器工具完成，
    脚本层输出结构化工作流指令 + 提供 browser_test_recorder.py 确定性记录器。

    三宿主：agent-browser / Trae 内置浏览器 / Chrome DevTools MCP，
    auto 模式按 agent-browser → chrome-devtools → trae-internal 降级。

    Args:
        args: argparse.Namespace — CLI 解析结果
        project_root: Path — 项目根目录
        bt_mode: bool — 完整闭环（梳理→数据集→用例→评审→执行→记录）
        bt_plan_only: bool — 仅规划（跳评审与执行）
        bt_exec_only: bool — 仅执行已有计划（需 --test-plan-dir）
    """
    task_desc = args.task or "(未指定任务)"
    target_url = getattr(args, "target_url", None)
    hosts = getattr(args, "browser_hosts", "auto")
    plan_dir = getattr(args, "test_plan_dir", None)
    reuse_flow = getattr(args, "reuse_flow_analysis", None)

    resolved_plan_dir = None
    if bt_exec_only:
        if not plan_dir:
            log("❌ --browser-test-exec-only 必须配合 --test-plan-dir 指定计划目录", "ERROR")
            return 2
        resolved_plan_dir = _resolve_project_input(
            project_root, plan_dir, "--test-plan-dir", expect_dir=True
        )
        if resolved_plan_dir is None:
            return 2
        if not target_url:
            log("❌ 执行模式必须提供 --target-url", "ERROR")
            return 2
    if reuse_flow:
        if _resolve_project_input(project_root, reuse_flow, "--reuse-flow-analysis") is None:
            return 2

    log("=" * 60, "INFO")
    log("🌐 v2.12 浏览器端页面功能与视觉测试闭环已启动", "INFO")
    log("=" * 60, "INFO")
    log(f"📌 项目根目录: {project_root}", "INFO")
    log(f"📌 任务描述: {task_desc}", "INFO")
    log(f"📌 被测 URL: {target_url or '未指定（执行阶段必填）'}", "INFO")
    log(f"📌 浏览器宿主: {hosts}（auto=agent-browser→chrome-devtools→trae-internal 降级）", "INFO")

    if bt_exec_only:
        # 仅执行：校验已有计划四件套
        log("\n【模式】跳过规划与评审，直接执行已有测试计划", "INFO")
        pd = resolved_plan_dir
        required = ["test-plan.md", "test-datasets.json", "test-cases.json",
                    "test-execution-plan.json"]
        missing = [f for f in required if not (pd / f).is_file()]
        if missing:
            log(f"❌ 测试计划目录缺文件: {missing}（目录: {pd}）", "ERROR")
            return 2
        log(f"📖 计划目录校验通过: {pd}", "INFO")
        log("📖 宿主 LLM 执行指令：", "INFO")
        log("  按 docs/spec/role-prompts/browser-test-execution.md 执行：", "INFO")
        log("    1. 环境预检（URL 可达 / 宿主探针 / 数据前置就绪）", "INFO")
        log("    2. recorder run 初始化运行目录", "INFO")
        log("    3. 按执行序逐用例执行，每步 recorder step/assert/error/shot", "INFO")
        log("    4. 阻碍按六类协议处理（选择器/数据/环境/宿主/用例/疑似缺陷）", "INFO")
        log("    5. recorder finalize 生成 summary.json + summary.md", "INFO")
        log("    6. 视觉基线用例 → scripts/visual_regression.py 对比", "INFO")
        log("", "INFO")
        log("  记录器命令入口：python3 scripts/browser_test_recorder.py --help", "INFO")

    elif bt_plan_only:
        log("\n【模式】仅做测试规划（操作点 + 数据测试集 + 用例），不评审不执行", "INFO")
        log("📖 宿主 LLM 执行指令：", "INFO")
        log("  按 docs/spec/role-prompts/browser-test-planner.md 五步执行：", "INFO")
        if reuse_flow:
            log(f"  Step 1 — 复用业务动线分析结果做增量校验: {reuse_flow}", "INFO")
        log("    Step 1 — 功能与流程梳理（复用 v2.11 结果或扫描前后端代码+文档）", "INFO")
        log("    Step 2 — 操作点细化（OP-*：一次用户可感知动作 + 代码位置 + 可断言预期）", "INFO")
        log("    Step 3 — 六类数据测试集（DT-P/B/N/E/A/T，缺一须书面说明理由）", "INFO")
        log("    Step 4 — 测试用例 TC-*（P0 覆盖全部流程主路径）", "INFO")
        log("    Step 5 — 执行序 + 三宿主分派 + 破坏性用例回滚方案", "INFO")
        log("  产出: test-plan.md / test-datasets.json / test-cases.json / test-execution-plan.json", "INFO")

    else:  # bt_mode 完整闭环
        log("\n【模式】完整闭环：梳理→数据集→用例→评审→执行→详细记录", "INFO")
        log("📖 宿主 LLM 执行指令：", "INFO")
        log("", "INFO")
        log("  Phase 1 — 测试规划", "INFO")
        log("    Prompt: docs/spec/role-prompts/browser-test-planner.md", "INFO")
        if reuse_flow:
            log(f"    复用动线分析结果（增量校验）: {reuse_flow}", "INFO")
        log("    产出四件套: test-plan.md + test-datasets.json + test-cases.json", "INFO")
        log("              + test-execution-plan.json", "INFO")
        log("", "INFO")
        log("  Phase 2 — 测试用例多角色评审（复用 v2.10 共识收敛，最多 3 轮）", "INFO")
        log("    Prompt: docs/spec/role-prompts/browser-test-review.md", "INFO")
        log("    四角色: 测试专家(一票否决:P0 覆盖) / 独立开发者(选择器真实性抽查)", "INFO")
        log("            / 产品经理(业务真实性) / 架构师(环境依赖与隔离性)", "INFO")
        log("    门禁: 共识问题清零 + BLOCKER 清零 + 全部 FLOW 主路径 P0 覆盖", "INFO")
        log("", "INFO")
        log("  Phase 3 — 浏览器逐一执行 + 全程详细记录", "INFO")
        log("    Prompt: docs/spec/role-prompts/browser-test-execution.md", "INFO")
        log("    三宿主: agent-browser / Trae 内置浏览器 / Chrome DevTools MCP", "INFO")
        log(f"    宿主策略: {hosts}", "INFO")
        log("    每步记录: recorder step/assert/error/shot（schema 强制校验）", "INFO")
        log("    阻碍协议: 六类阻碍先解决再推进；环境故障即停并报告", "INFO")
        log("    记录器: python3 scripts/browser_test_recorder.py", "INFO")
        log("", "INFO")
        log("  Phase 4 — 汇总与闭环衔接", "INFO")
        log("    recorder finalize → summary.json + summary.md（P0 通过率门禁）", "INFO")
        log("    视觉基线 → scripts/visual_regression.py", "INFO")
        log("    疑似 UI/UX 问题 → scripts/uiux_analyzer.py 深度巡检（v2.7）", "INFO")
        log("    新发现操作断点 → 回填 v2.11 business-flow 报告 BREAK 清单", "INFO")
        log("", "INFO")
        log("  ⚠️ 强制约束清单（v2.12 绝对禁止）：", "WARNING")
        log("    ❌ 凭空编造页面/路由/选择器（必须有代码位置证据）", "WARNING")
        log("    ❌ 数据测试集只有正向数据（六类缺一须书面说明）", "WARNING")
        log("    ❌ P0 未覆盖全部流程主路径就进入评审", "WARNING")
        log("    ❌ 疑似产品缺陷被当作'用例问题'悄悄改断言放行", "WARNING")
        log("    ❌ 跳步骤执行 / 断言失败无 expected-actual 对比 / 失败无截图", "WARNING")

    log("", "INFO")
    log("✅ 工作流指令已输出，宿主 LLM 请按以上指令执行。", "SUCCESS")
    log("   详细说明见 SKILL.md 「浏览器端页面功能与视觉测试闭环」章节", "INFO")
    return 0


__all__ = [
    "main_compat",
    "_dispatch_through_v3",
    "log",
    "dispatch_agent_v2",
    "dispatch_agent",
    "dispatch_agent_v2_with_loop_goal",
    "dispatch_agent_v2_with_goal_resume",
    "dispatch_agent_v2_with_multi_goal",
    "dispatch_agent_v2_with_goal_cancel",
    "dispatch_agent_v2_with_goal_graph",
    "_is_overall_success",
    "_module_level_single_dispatch",
    "parse_arguments",
    # Phase 17 v3 新增：hot reload 集成
    "_start_hot_reload_if_enabled",
    "_cleanup_all_watchers",
    "_safe_watcher_stop",
    # v2.10 新增：方案撰写全流程
    "_handle_proposal_review_mode",
    # v2.11 新增：业务动线分析与页面设计闭环
    "_handle_business_flow_analysis_mode",
    # v2.12 新增：浏览器端页面功能与视觉测试闭环
    "_handle_browser_test_mode",
]
