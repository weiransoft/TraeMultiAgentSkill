"""V3 CLI 解析层：从 trae_agent_dispatch_v2.py line 72-318 完整搬迁 parse_arguments()。

约束：
- 保持所有 CLI flag 与 god module 100% 等价
- 保持 --task 非必填（Phase 15 B-3 修复）
- 保持 --dry-run 行为
- 风险-11：plugin 通过 `from plugins.X import X` 引用
  dispatcher 内部用 f"--{plugin.name}" 派生 CLI flag（B-4 修复）
- Phase 17：hot-reload 互斥 group + --hot-reload-dir 路径校验
  （P0-1 互斥 + P0-7 路径安全第一层防护）
"""

import argparse
from pathlib import Path
from typing import Optional


def _str_to_bool(value: str) -> bool:
    """将字符串形式的布尔值转换为 bool。

    支持：true / false / 1 / 0 / yes / no（大小写不敏感）。
    用于兼容旧版 CLI 中 `--flag true` 的传参风格。

    Args:
        value: 待转换的字符串。

    Returns:
        bool: 转换后的布尔值。

    Raises:
        argparse.ArgumentTypeError: 无法识别为布尔值时抛出。
    """
    lower = value.strip().lower()
    if lower in ("true", "1", "yes"):
        return True
    if lower in ("false", "0", "no"):
        return False
    raise argparse.ArgumentTypeError(f"无效布尔值：{value}（期望 true/false）")


def _bounded_int(minimum: int, maximum: int):
    """生成闭区间整数参数校验器（argparse 错误码为 2）。"""

    def parse(value: str) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise argparse.ArgumentTypeError(f"必须是整数：{value}") from exc
        if not minimum <= parsed <= maximum:
            raise argparse.ArgumentTypeError(
                f"必须在 [{minimum}, {maximum}] 范围内：{parsed}"
            )
        return parsed

    parse.__name__ = f"int_{minimum}_{maximum}"
    return parse


def validate_fusion_args(args, project_root: Optional[Path] = None):
    """校验编程式 Namespace 中的 Fusion 参数，返回错误信息或 None。

    argparse 的 type 已覆盖真实 CLI；此辅助函数让 facade 对旧测试构造的
    Namespace 和第三方调用方执行同样的范围/路径检查。
    """
    ranges = (
        ("claim_lease_seconds", 1800, 60, 86400),
        ("task_max_attempts", 3, 1, 20),
        ("max_fix_attempts", 2, 0, 5),
        ("max_review_rounds", 2, 1, 5),
        ("lifecycle_max_iterations", 3, 1, 10),
    )
    for name, default, minimum, maximum in ranges:
        value = getattr(args, name, default)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            return f"--{name.replace('_', '-')} 必须是整数，收到 {value!r}"
        if not minimum <= value <= maximum:
            return (
                f"--{name.replace('_', '-')} 必须在 "
                f"[{minimum}, {maximum}] 范围内：{value}"
            )

    tasklist_file = getattr(args, "tasklist_file", None)
    if tasklist_file and getattr(args, "tasklist_id", None):
        return "--tasklist-file 与 --tasklist-id 互斥，不能同时使用"
    explicit_tasklist_id = getattr(args, "tasklist_id", None)
    if explicit_tasklist_id:
        # 与 TaskListManager 使用同一路径组件规则，在创建 run 前把非法
        # 存储 ID 归类为参数错误 2，而不是执行期错误 1。
        try:
            from task_list_manager import safe_tasklist_id

            safe_tasklist_id(str(explicit_tasklist_id))
        except (ValueError, TypeError) as exc:
            return "--tasklist-id 非法：%s" % exc
    if tasklist_file:
        source_path = Path(tasklist_file).expanduser()
        if project_root is not None and not source_path.is_absolute():
            source_path = project_root / source_path
        if not source_path.is_file():
            return (
                "--tasklist-file 指定文件不存在或不是普通文件："
                f"{source_path}"
            )

    if project_root is not None:
        root = project_root.resolve()

        def _inside_root(path_value: str, flag: str, *, allow_external_absolute: bool):
            path = Path(path_value).expanduser()
            if path.is_absolute():
                if allow_external_absolute:
                    return None
                candidate = path.resolve()
            else:
                candidate = (root / path).resolve()
            if not allow_external_absolute and root not in candidate.parents and candidate != root:
                return f"{flag} 不能通过 '..' 或绝对路径越出项目根：{path_value}"
            if not path.is_absolute() and ".." in path.parts:
                # resolve 已能捕获越界；这里也拒绝仍在 root 内的显式 ..，保持审计路径直观。
                if root not in candidate.parents:
                    return f"{flag} 不得越出项目根：{path_value}"
            return None

        store = getattr(args, "tasklist_store", ".gnhf/tasklists")
        if store:
            error = _inside_root(store, "--tasklist-store", allow_external_absolute=False)
            if error:
                return error
        lifecycle_mode = bool(getattr(args, "project_full_lifecycle", False))
        for name in ("spec_doc", "standards_doc"):
            value = getattr(args, name, None)
            if value:
                flag = f"--{name.replace('_', '-')}"
                error = _inside_root(
                    value,
                    flag,
                    allow_external_absolute=True,
                )
                if error:
                    return error
                doc_path = Path(value).expanduser()
                if not doc_path.is_absolute():
                    doc_path = root / doc_path
                resolved_doc = doc_path.resolve()
                if not resolved_doc.exists():
                    if lifecycle_mode:
                        # 生命周期把缺失/空文档作为审查输入缺口，由
                        # ReviewService 生成 na_pending，最终退出 4；
                        # 不能在通用预检中提前返回 2。
                        continue
                    return f"{flag} 指定文档不存在：{resolved_doc}"
                if not resolved_doc.is_file():
                    # 目录等类型错误始终是 CLI/路径预检错误，不交给 N/A。
                    return f"{flag} 必须是普通文件：{resolved_doc}"
    return None


def validate_auto_stage_order(args) -> Optional[str]:
    """校验 autonomous 阶段顺序；未知阶段按架构 §5.1 返回执行参数错误。"""
    raw = getattr(args, "auto_stage_order", "plan,dev,verify,fix") or ""
    valid = {"plan", "dev", "verify", "fix", "review"}
    stages = [part.strip() for part in raw.split(",") if part.strip()]
    unknown = [stage for stage in stages if stage not in valid]
    if unknown or not stages:
        return (
            "--auto-stage-order 含未知/空阶段："
            f"{unknown or raw!r}；合法值为 {', '.join(sorted(valid))}"
        )
    return None


def _validate_drop_in_dir(value: str) -> str:
    """Phase 17 v3 P0-7 第一层：CLI 层早期校验 drop-in 目录路径。

    拒绝：
    - 绝对路径（任何操作系统均拒绝，强制相对路径）
    - 包含 '..' 的相对路径（粗略检查；watcher 还会 resolve() 二次校验）

    Args:
        value: CLI 传入的字符串路径

    Returns:
        通过校验的原始字符串（保持 str 类型，避免 Path 转换的兼容性问题）

    Raises:
        argparse.ArgumentTypeError: 路径不安全
    """
    p = Path(value)
    if p.is_absolute():
        raise argparse.ArgumentTypeError(
            f"--hot-reload-dir 必须为相对路径（绝对路径被拒绝）：{value}"
        )
    if ".." in p.parts:
        raise argparse.ArgumentTypeError(f"--hot-reload-dir 不能包含 '..'：{value}")
    return value


class _StoreExplicitAction(argparse.Action):
    """同时记录选项是否显式出现，避免把默认值误判为用户输入。"""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, f"{self.dest}_explicit", True)


class _AppendExplicitAction(argparse.Action):
    """append 系列参数的显式出现标记。"""

    def __call__(self, parser, namespace, values, option_string=None):
        items = getattr(namespace, self.dest, None)
        if items is None:
            items = []
        else:
            items = list(items)
        items.append(values)
        setattr(namespace, self.dest, items)
        setattr(namespace, f"{self.dest}_explicit", True)


def parse_arguments():
    """解析 CLI 参数（保持与 god module 100% 等价）。

    Returns:
        argparse.Namespace: 解析后的参数
    """
    parser = argparse.ArgumentParser(
        description="Trae Agent 调度脚本 v2.0 - 调度不同的智能体角色来实现任务",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # 修复 Phase 15 B-3：--task 改为非必需（--goal-graph / --goal-cancel 等
    # 只读 / 状态变更模式不需要 --task）
    parser.add_argument(
        "--task",
        type=str,
        required=False,
        default="",
        help='任务描述，例如："实现 SOUL-007 专注模式切换测试用例"',
    )

    parser.add_argument(
        "--agent",
        type=str,
        choices=[
            "architect",
            "product-manager",
            "test-expert",
            "solo-coder",
            "ui-designer",
            "auto",
        ],
        default="auto",
        help="指定要调度的智能体角色（默认：auto - 自动匹配）",
    )

    # 旧版 / Claude Code 触发器兼容性 flag：
    # --consensus / --explain / --match-strategy 在 autonomous dispatcher_adapter
    # 构造 Namespace 时使用；直接调用 trae_agent_dispatch.py 时需解析通过。
    parser.add_argument(
        "--consensus",
        type=_str_to_bool,
        default=False,
        help="多角色代码审查是否启用共识汇总（true/false；默认 false）",
    )
    parser.add_argument(
        "--explain",
        type=_str_to_bool,
        default=False,
        help="是否输出解释性分析（true/false；默认 false）",
    )
    parser.add_argument(
        "--match-strategy",
        type=str,
        default="auto",
        choices=["auto", "exact", "fuzzy", "semantic"],
        help="角色匹配策略（auto/exact/fuzzy/semantic；默认 auto）",
    )

    parser.add_argument(
        "--project-root", type=str, default=".", help="项目根目录路径（默认：当前目录）"
    )

    parser.add_argument("--task-file", type=str, help="任务文件路径")

    # Engineering Fusion §5.1：TaskList / 票据执行参数（显式声明，禁止静默忽略）
    tasklist_source = parser.add_mutually_exclusive_group()
    tasklist_source.add_argument(
        "--tasklist-file",
        type=str,
        default=None,
        help="导入既有 TaskList JSON（与 --tasklist-id 互斥；不修改源文件）",
    )
    tasklist_source.add_argument(
        "--tasklist-id",
        type=str,
        default=None,
        help="使用当前 store 中指定 ID 的 TaskList（与 --tasklist-file 互斥）",
    )
    parser.add_argument(
        "--tasklist-store",
        type=str,
        default=".gnhf/tasklists",
        help="TaskList 存储根目录（相对 project_root，禁止越出；默认 .gnhf/tasklists）",
    )
    parser.add_argument(
        "--claim-lease-seconds",
        type=_bounded_int(60, 86400),
        default=1800,
        help="票据租约秒数（60–86400；默认 1800，心跳自动续约）",
    )
    parser.add_argument(
        "--task-max-attempts",
        type=_bounded_int(1, 20),
        default=3,
        help="单个 TaskItem 领取/执行上限（1–20；默认 3）",
    )
    parser.add_argument(
        "--max-fix-attempts",
        type=_bounded_int(0, 5),
        default=2,
        help="同轮 verify 失败后的 fix/reverify 上限（0–5；默认 2，0=禁用）",
    )
    parser.add_argument(
        "--max-review-rounds",
        type=_bounded_int(1, 5),
        default=2,
        help="有代码变化时的最大复审轮数（1–5；默认 2）",
    )
    parser.add_argument(
        "--review-base",
        type=str,
        default=None,
        help="review 基线 commit-ish；默认使用 run 开始时的 base_sha，不得以 '-' 开头",
    )
    parser.add_argument(
        "--prd-path",
        type=str,
        default=None,
        help="生命周期 PRD 输入路径（相对 project_root；不存在时可由需求阶段生成）",
    )
    parser.add_argument(
        "--architecture-path",
        type=str,
        default=None,
        help="生命周期架构文档输入路径（相对 project_root；可由架构阶段生成）",
    )
    parser.add_argument(
        "--ui-design-path",
        type=str,
        default=None,
        help="生命周期 UI 设计文档输入路径（相对 project_root）",
    )
    parser.add_argument(
        "--test-plan-path",
        type=str,
        default=None,
        help="生命周期测试计划输入路径（相对 project_root；可由测试设计阶段生成）",
    )
    parser.add_argument(
        "--spec-path",
        type=str,
        default=None,
        help="生命周期 SPEC 规格路径（相对 project_root；同时进入 doc_paths['spec']）",
    )
    parser.add_argument(
        "--test-command",
        "--lifecycle-test-command",
        dest="test_command",
        type=str,
        default=None,
        help="生命周期/Ralph 测试命令；优先于 --auto-test-command，"
        "--lifecycle-test-command 为等价别名。未提供时沿用 --auto-test-command",
    )
    parser.add_argument(
        "--spec-doc",
        type=str,
        default=None,
        help="Spec 审查输入文档（相对 project_root；也允许显式绝对只读路径）",
    )
    parser.add_argument(
        "--standards-doc",
        type=str,
        default=None,
        help="Standards 审查输入文档（默认 docs/spec/CONSTITUTION.md）",
    )
    parser.add_argument(
        "--spec-na-reason",
        type=str,
        default=None,
        help="用户显式批准 Spec 轴 N/A 的理由（不能由 Agent 输出代替）",
    )
    parser.add_argument(
        "--standards-na-reason",
        type=str,
        default=None,
        help="用户显式批准 Standards 轴 N/A 的理由；空字符串等同未批准",
    )
    parser.add_argument(
        "--approve-no-tests",
        type=str,
        default=None,
        help="用户对无测试/不可验证测试项目的显式 N/A 批准理由（默认不批准）",
    )
    parser.add_argument("--output", type=str, default=None, help="输出文件路径（可选）")

    parser.add_argument("--verbose", action="store_true", help="启用详细输出模式")

    parser.add_argument(
        "--dry-run", action="store_true", help="仅模拟执行，不实际调用智能体"
    )

    parser.add_argument(
        "--use-v1", action="store_true", help="使用 v1.0 版本逻辑（不使用新组件）"
    )

    parser.add_argument(
        "--project-full-lifecycle",
        action="store_true",
        help="启用项目全生命周期八阶段模式（不实现嵌套 Ralph 循环；默认 no-commit）",
    )
    parser.add_argument(
        "--lifecycle-max-iterations",
        "--max-iterations",
        dest="lifecycle_max_iterations",
        type=_bounded_int(1, 10),
        default=3,
        help="八阶段 WorkflowLoopController 回退迭代上限（1–10；默认 3）；"
        "--max-iterations 为兼容别名，不改变 --loop 的循环次数",
    )
    parser.add_argument(
        "--lifecycle-resume",
        "--resume-run-id",
        dest="resume_run_id",
        type=str,
        default=None,
        help="恢复指定 project-full-lifecycle run；从持久化阶段和任务游标继续，"
        "不会激活 autonomous 或与其互斥",
    )
    parser.add_argument(
        "--approval-file",
        type=str,
        default=None,
        help="同 run 的命令/风险审批 JSON；路径相对 project_root，用于恢复等待中的命令",
    )
    parser.add_argument(
        "--auto-review",
        action="store_true",
        default=False,
        help="在 --auto-stage-order 显式加入 review 之外启用每轮 review（默认 false）",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        default=False,
        help="显式允许在已有改动的工作区继续（须保存基线与路径所有权；默认 false）",
    )
    parser.add_argument(
        "--allow-non-git",
        action="store_true",
        default=False,
        help="显式允许无 Git 项目受限写入；禁用 checkout/clean/add/commit/rollback（默认 false）",
    )
    parser.add_argument(
        "--auto-commit",
        action="store_true",
        default=False,
        help="唯一正向本地提交开关（默认 no-commit；仍须通过所有权/暂存区/审计门禁，永不 push）",
    )

    # Phase 11 新增：/loop + /goal 集成
    parser.add_argument(
        "--loop",
        type=int,
        default=1,
        help="循环执行次数（默认 1 = 不循环；范围 [1, 100]）",
    )

    parser.add_argument(
        "--goal",
        type=str,
        default=None,
        help="目标 ID（kebab-case，例如：fix-tests / refactor-auth）",
    )

    parser.add_argument(
        "--goal-desc",
        type=str,
        default=None,
        help="目标描述（创建新目标时必填；已存在目标可省略）",
    )

    parser.add_argument(
        "--criteria",
        action="append",
        default=[],
        help='验收标准（可多次传入，例如：--criteria "tests pass" --criteria "no warnings"）',
    )

    parser.add_argument(
        "--convergence-window",
        type=int,
        default=3,
        help="收敛窗口：连续 N 次无新产出则提前退出（默认 3）",
    )

    # Phase 13 新增：多 Goal 编排 CLI 标志
    parser.add_argument(
        "--multi-goal",
        type=str,
        default=None,
        help="以指定 root Goal ID 为入口执行多 Goal 编排（触发 DAG 调度器）",
    )
    parser.add_argument(
        "--goal-parent",
        type=str,
        default=None,
        action=_StoreExplicitAction,
        help="创建新 Goal 时指定 parent_goal_id（多 Goal 树）",
    )
    parser.add_argument(
        "--goal-depends",
        action=_AppendExplicitAction,
        default=[],
        help="为新 Goal 增加 depends_on 依赖（可多次传入，例如：--goal-depends g1 --goal-depends g2）",
    )
    parser.add_argument(
        "--goal-aggregation",
        type=str,
        default="AND",
        choices=["AND", "OR", "MAJORITY"],
        action=_StoreExplicitAction,
        help="子 Goal 聚合策略（AND=全部成功 / OR=任一成功 / MAJORITY=多数成功；默认 AND）",
    )
    parser.add_argument(
        "--goal-resume",
        type=str,
        default=None,
        help="续跑指定 Goal（不带 --force 时仅续可续跑 goal）",
    )
    parser.add_argument(
        "--goal-resume-force",
        action="store_true",
        help="强制续跑（包括 ABANDONED 状态的 Goal / FAILED 续跑超限）",
    )
    parser.add_argument(
        "--goal-max-resume-count",
        type=int,
        default=3,
        action=_StoreExplicitAction,
        help="覆盖单 Goal 续跑上限（默认 3；显式传入时持久化到该 Goal）",
    )
    parser.add_argument(
        "--reuse-threshold",
        type=float,
        default=0.85,
        help="跨 Goal 复用相似度阈值（0.0-1.0；默认 0.85）",
    )
    parser.add_argument(
        "--disable-iteration-reuse",
        action="store_true",
        help="禁用跨 Goal iteration 语义复用",
    )
    parser.add_argument(
        "--max-concurrent",
        type=int,
        default=10,
        help="多 Goal 编排时 DAG 并发 worker 数（默认 10）",
    )
    parser.add_argument(
        "--goal-report",
        type=str,
        default=None,
        choices=["json", "md"],
        help="多 Goal 编排完成后输出报告（json / md）",
    )

    # Phase 14 新增：--goal-cancel <goal_id>
    parser.add_argument(
        "--goal-cancel",
        type=str,
        default=None,
        help="取消指定 root Goal 及其所有子 Goal（Phase 14 完善："
        "终止运行中子进程 + 标记 ABANDONED + 释放资源）",
    )

    # Phase 15 新增：DAG 依赖图可视化
    parser.add_argument(
        "--goal-graph",
        type=str,
        default=None,
        help="可视化指定 root Goal 的 DAG（Phase 15 新增；只读，"
        "不修改任何 Goal 状态）",
    )
    parser.add_argument(
        "--goal-graph-format",
        type=str,
        default="mermaid",
        choices=["mermaid", "json", "dot"],
        help="DAG 可视化格式（mermaid / json / dot；默认 mermaid）",
    )
    parser.add_argument(
        "--goal-graph-output",
        type=str,
        default=None,
        help="DAG 可视化输出文件路径（默认 stdout；" "路径必须在 project_root 内）",
    )
    parser.add_argument(
        "--goal-graph-desc-max",
        type=int,
        default=100,
        help="节点 description 截断长度（默认 100）",
    )

    # Phase 17 v3 新增：hot-reload 互斥 group + 路径校验 + 轮询间隔
    # v3 P0-1：--hot-reload 与 --no-hot-reload 必须互斥（argparse 强制）
    hot_reload_group = parser.add_mutually_exclusive_group()
    hot_reload_group.add_argument(
        "--hot-reload",
        dest="hot_reload",
        action="store_true",
        default=True,
        help="Phase 17 启用插件热加载（默认开启；与 --no-hot-reload 互斥）",
    )
    hot_reload_group.add_argument(
        "--no-hot-reload",
        dest="hot_reload",
        action="store_false",
        help="禁用插件热加载（生产环境推荐；与 --hot-reload 互斥）",
    )
    # v3 P0-7 第一层防护：CLI 校验路径（绝对 / '..' 拒绝）
    parser.add_argument(
        "--hot-reload-dir",
        type=_validate_drop_in_dir,
        default="plugins_extra",
        help="drop-in 目录路径（相对 project_root；不含 ..；默认 plugins_extra/）",
    )
    parser.add_argument(
        "--hot-reload-interval",
        type=float,
        default=5.0,
        help="轮询间隔（秒；默认 5.0；范围 [0.5, 60.0]，由 watcher 钳制）",
    )

    # Phase 18 新增：Ralph 风格 autonomous 模式
    # --autonomous：启用自主迭代执行器
    parser.add_argument(
        "--autonomous",
        action="store_true",
        default=False,
        help="Phase 18 启用 Ralph 风格 autonomous 模式（与 --loop / --multi-goal "
        "/ --goal-cancel / --goal-graph / --goal-resume 互斥）。"
        "autonomous 模式让多角色团队在用户睡眠时自动完成全部任务"
        "（自动运行、自动确认、自动使用 skill、自动测试、自动提交）。",
    )
    parser.add_argument(
        "--auto-max-iterations",
        type=int,
        default=50,
        help="autonomous 模式最大迭代次数（硬上限；默认 50，范围 [1, 1000]）",
    )
    parser.add_argument(
        "--auto-max-tokens",
        type=int,
        default=0,
        help="autonomous 模式 token 预算（0=不限制，默认 0；正整数=显式预算上限）",
    )
    parser.add_argument(
        "--auto-stop-when",
        type=str,
        default="",
        help='autonomous 模式自然语言停止条件（如 "all tests pass"）',
    )
    parser.add_argument(
        "--auto-test-command",
        type=str,
        default='python3 -m unittest discover -s tests -p "test_*.py"',
        help="autonomous 模式测试命令（默认：python3 -m unittest discover）",
    )
    parser.add_argument(
        "--auto-stage-order",
        type=str,
        default="plan,dev,verify,fix",
        help="autonomous 模式阶段顺序（CSV；默认 plan,dev,verify,fix）",
    )
    parser.add_argument(
        "--auto-backoff-base",
        type=float,
        default=1.0,
        help="autonomous 模式失败退避基数（秒；默认 1.0）",
    )
    parser.add_argument(
        "--auto-backoff-max",
        type=float,
        default=60.0,
        help="autonomous 模式退避上限（秒；默认 60.0）",
    )
    parser.add_argument(
        "--auto-failure-abort",
        type=int,
        default=3,
        help="autonomous 模式连续失败 abort 阈值（默认 3）",
    )
    parser.add_argument(
        "--auto-resume",
        type=str,
        default=None,
        help="autonomous 模式 resume 指定 run_id（None = 新建）",
    )
    parser.add_argument(
        "--auto-resume-latest",
        action="store_true",
        default=False,
        help="autonomous 模式 resume 最新可续跑的 run（与 --auto-resume 互斥）",
    )
    parser.add_argument(
        "--auto-no-caffeinate",
        action="store_true",
        default=False,
        help="autonomous 模式禁用 caffeinate / systemd-inhibit（CI 环境）",
    )
    parser.add_argument(
        "--auto-no-commit",
        action="store_true",
        default=False,
        help="autonomous 模式禁用自动 git commit（仅记录，不提交）",
    )
    parser.add_argument(
        "--auto-confirm-mode",
        type=str,
        default="smart",
        choices=["smart", "whitelist-only", "blacklist-only"],
        help="autonomous 模式确认模式（smart/whitelist-only/blacklist-only；默认 smart）",
    )
    parser.add_argument(
        "--auto-run-dir",
        type=str,
        default=".gnhf/runs",
        help="autonomous 模式 run 状态目录（相对 project_root；默认 .gnhf/runs）",
    )
    parser.add_argument(
        "--auto-git-author-name",
        type=str,
        default="Ralph Autonomous Agent",
        help='autonomous 模式 git commit 作者名（默认 "Ralph Autonomous Agent"）',
    )
    parser.add_argument(
        "--auto-git-author-email",
        type=str,
        default="ralph@trae-multi-agent.local",
        help="autonomous 模式 git commit 作者邮箱（默认 ralph@trae-multi-agent.local）",
    )
    parser.add_argument(
        "--auto-security-analyzer",
        type=str,
        default="builtin",
        choices=["builtin", "bandit", "semgrep"],
        help="autonomous 模式安全分析器（builtin/bandit/semgrep；默认 builtin）",
    )
    parser.add_argument(
        "--auto-notes-path",
        type=str,
        default="notes.md",
        help="autonomous 模式 notes 文件名（默认 notes.md）",
    )
    parser.add_argument(
        "--auto-max-size-kb",
        type=int,
        default=1024,
        help="autonomous 模式 notes.md 最大大小（KB；超过则 trim；默认 1024）",
    )
    parser.add_argument(
        "--auto-trim-keep-last-n",
        type=int,
        default=20,
        help="autonomous 模式 trim 时保留最近 N 段（默认 20）",
    )
    # Loop Engineering 模式 flags
    parser.add_argument(
        "--loop-engineering",
        action="store_true",
        default=False,
        help="启用 Loop Engineering 五步闭环模式",
    )
    parser.add_argument(
        "--loop-type",
        type=str,
        default="coding",
        choices=["design", "coding", "testing"],
        help="Loop 类型（默认 coding）",
    )
    parser.add_argument(
        "--loop-discovery",
        type=str,
        default="auto",
        choices=["auto", "manual", "off"],
        help="Discovery 模式（默认 auto）",
    )
    parser.add_argument(
        "--loop-evaluator",
        type=str,
        default="strict",
        choices=["strict", "standard", "off"],
        help="Evaluator 严格程度（默认 strict）",
    )
    parser.add_argument(
        "--loop-human-checkpoint-every",
        type=int,
        default=5,
        help="人类检查点间隔轮数（0=关闭；默认 5）",
    )
    parser.add_argument(
        "--loop-max-iterations",
        type=int,
        default=50,
        help="Loop Engineering 最大迭代次数（默认 50）",
    )
    parser.add_argument(
        "--loop-max-tokens",
        type=int,
        default=0,
        help="Loop Engineering Token 预算（0=不限制，默认 0；正整数=显式预算上限）",
    )
    parser.add_argument(
        "--loop-sampling-read-ratio",
        type=float,
        default=0.1,
        help="抽样阅读比例（默认 0.1）",
    )
    parser.add_argument(
        "--loop-stop-when",
        type=str,
        default="",
        help="Loop Engineering 自然语言停止条件",
    )

    # v2.10 新增：方案撰写全流程（Proposal Review Workflow）flags
    parser.add_argument(
        "--proposal-review",
        action="store_true",
        default=False,
        help="v2.10 启用方案撰写全流程：业界调研→方案撰写→多角色交叉评审→共识收敛→闭环修改",
    )
    parser.add_argument(
        "--industry-research-only",
        action="store_true",
        default=False,
        help="v2.10 仅执行业界最佳实践调研（Phase 0，用于预研）",
    )
    parser.add_argument(
        "--proposal-review-only",
        action="store_true",
        default=False,
        help="v2.10 仅执行多角色方案评审（Phase 2-3，用于评审已有方案文档）",
    )
    parser.add_argument(
        "--proposal-doc",
        type=str,
        default=None,
        help="v2.10 待评审方案文档路径（配合 --proposal-review-only 使用）",
    )
    parser.add_argument(
        "--proposal-max-iterations",
        type=int,
        default=3,
        help="v2.10 方案评审闭环最大迭代次数（默认 3，范围 [1, 10]）",
    )
    parser.add_argument(
        "--proposal-consensus-threshold",
        type=int,
        default=2,
        help="v2.10 共识问题判定阈值（默认 2，≥N 个角色同时提出则升级为共识问题）",
    )

    # v2.11 新增：业务动线分析与页面设计闭环 flags
    parser.add_argument(
        "--business-flow-analysis",
        action="store_true",
        default=False,
        help="v2.11 执行业务动线分析与页面设计闭环：SU 页面发现→断点检测→漏洞扫描→缺失页面设计→评审→开发→UI/UX 测试",
    )
    parser.add_argument(
        "--skip-design",
        action="store_true",
        default=False,
        help="v2.11 仅做动线分析，跳过设计/评审/开发/测试阶段（配合 --business-flow-analysis）",
    )
    parser.add_argument(
        "--business-flow-design-only",
        action="store_true",
        default=False,
        help="v2.11 跳过分析，直接对已有动线报告做页面设计",
    )
    parser.add_argument(
        "--analysis-report",
        type=str,
        default=None,
        help="v2.11 业务动线分析报告路径（配合 --business-flow-design-only 使用）",
    )
    parser.add_argument(
        "--skip-su",
        action="store_true",
        default=False,
        help="v2.11 跳过 SU 页面发现阶段（已有 understanding.json 产物时使用）",
    )
    parser.add_argument(
        "--su-json-path",
        type=str,
        default=None,
        help="v2.11 已有 SU understanding.json 路径（配合 --skip-su 使用）",
    )

    # v2.12 新增：浏览器端页面功能与视觉测试闭环 flags
    parser.add_argument(
        "--browser-test",
        action="store_true",
        default=False,
        help="v2.12 浏览器测试闭环：代码/文档梳理→操作点细化→数据测试集→用例规划→多角色评审→浏览器执行→详细记录",
    )
    parser.add_argument(
        "--browser-test-plan-only",
        action="store_true",
        default=False,
        help="v2.12 仅做测试规划（操作点+数据集+用例），不评审不执行",
    )
    parser.add_argument(
        "--browser-test-exec-only",
        action="store_true",
        default=False,
        help="v2.12 跳过规划与评审，直接执行已有测试计划（需 --test-plan-dir）",
    )
    parser.add_argument(
        "--test-plan-dir",
        type=str,
        default=None,
        help="v2.12 已有测试计划目录（含 test-plan.md/test-datasets.json/test-cases.json/test-execution-plan.json）",
    )
    parser.add_argument(
        "--target-url",
        type=str,
        default=None,
        help="v2.12 被测系统 URL（执行阶段必填）",
    )
    parser.add_argument(
        "--browser-hosts",
        type=str,
        default="auto",
        help="v2.12 浏览器宿主清单，逗号分隔：agent-browser,trae-internal,chrome-devtools,auto（默认 auto 自动降级）",
    )
    parser.add_argument(
        "--reuse-flow-analysis",
        type=str,
        default=None,
        help="v2.12 复用 v2.11 业务动线分析报告路径（跳过 Step 1 流程梳理，做增量校验）",
    )

    return parser.parse_args()


__all__ = ["parse_arguments"]
