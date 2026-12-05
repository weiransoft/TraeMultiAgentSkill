"""Loop Engineering 配置加载器。

将 CLI 参数、项目级 `.trae/autonomous.yml` 中的 loop_* 字段、以及默认值
合并为统一的 `LoopEngineeringConfig`。

复用 `autonomous.config_loader` 中的 `AutonomousConfig` 和 `SimpleYAMLParser`，
避免重复实现 YAML 解析逻辑。
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Dict, Optional, Type

from autonomous.config_loader import AutonomousConfig, SimpleYAMLParser, load_config
from autonomous.smart_confirmation import SmartConfirmation
from loop_engineering.models import (
    DiscoveryMode,
    EvaluatorMode,
    LoopEngineeringConfig,
    LoopType,
)


def _coerce_enum(value: Any, enum_cls: Type[Any], default: Any) -> Any:
    """将输入值强制转换为指定 Enum 类型。

    Args:
        value: 原始值（字符串或 Enum 实例）。
        enum_cls: 目标 Enum 类。
        default: 转换失败时的默认值。

    Returns:
        enum_cls 实例。
    """
    if isinstance(value, enum_cls):
        return value
    if value is None:
        return default
    try:
        return enum_cls(str(value).lower())
    except ValueError:
        return default


def _yaml_explicit_auto_commit(root: Path) -> bool:
    """仅当用户/项目 YAML 显式配置 auto_commit 时返回其布尔值。

    load_config() 会把缺失字段填成旧默认 True，因此不能用加载结果判断
    “是否显式授权”。这里只读取同一组配置文件中的显式键；项目级覆盖用户级。
    解析/读取失败时 fail closed（False），不影响其余配置加载。
    """
    parser = SimpleYAMLParser()
    merged_value: Optional[bool] = None
    paths = [Path.home() / ".trae" / "autonomous.yml", root / ".trae" / "autonomous.yml"]
    for path in paths:
        if not path.is_file():
            continue
        try:
            data = parser.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            continue
        if "auto_commit" in data:
            merged_value = bool(data["auto_commit"])
    return bool(merged_value)


def build_loop_config(
    args: Optional[argparse.Namespace] = None,
    project_root: Optional[Path] = None,
    autonomous_config: Optional[AutonomousConfig] = None,
) -> LoopEngineeringConfig:
    """构建 LoopEngineeringConfig。

    优先级（从高到低）：
    1. CLI args（如果提供且非 None）
    2. 项目级 autonomous.yml 中的 loop_* 字段
    3. LoopEngineeringConfig 默认值

    Args:
        args: argparse 解析后的 CLI 参数（可选）。
        project_root: 项目根目录（可选，默认当前目录）。
        autonomous_config: 已加载的 AutonomousConfig（可选，避免重复加载）。

    Returns:
        LoopEngineeringConfig: 合并后的配置。
    """
    root_from_argument = project_root is not None
    if root_from_argument:
        root = Path(project_root).resolve()
    elif args is not None and getattr(args, "project_root", None):
        # 兼容直接调用 build_loop_config(args) 的旧行为：保留该路径值；
        # facade 会显式传入已 resolve 并校验的 project_root。
        root = Path(args.project_root)
    else:
        root = Path(".").resolve()

    # 加载 autonomous 配置（如果未传入）
    config_supplied = autonomous_config is not None
    auto_cfg = autonomous_config
    if auto_cfg is None:
        try:
            auto_cfg = load_config(root)
        except Exception:
            auto_cfg = AutonomousConfig()

    # 基础默认值
    cfg = LoopEngineeringConfig(project_root=root)

    # 安全默认：旧 AutonomousConfig/LoopEngineeringConfig 的 auto_commit=True
    # 不能被当作显式授权。只有调用方显式传入配置对象，或 YAML 明确写了
    # auto_commit: true，才从配置开启；CLI --auto-commit 为正向开关，
    # --auto-no-commit 始终优先。
    cfg.auto_commit = False
    if config_supplied:
        cfg.auto_commit = bool(getattr(auto_cfg, "auto_commit", False))
    elif _yaml_explicit_auto_commit(root):
        cfg.auto_commit = True
    if args is not None and getattr(args, "auto_commit", False):
        cfg.auto_commit = True
    if args is not None and getattr(args, "auto_no_commit", False):
        cfg.auto_commit = False
    cfg.extra["commit_status"] = "requested" if cfg.auto_commit else "not_requested"
    # 旧默认命令显式传 -p test_*.py，而授权器将 pytest 的 -p 视为插件
    # 风险参数。unittest discover 的 -p 在这里只是文件名模式；仅对这个
    # 固定默认值做等价规范化，其他用户自定义 -p 仍需显式批准。
    if cfg.test_command == "python3 -m unittest discover -s tests -p 'test_*.py'":
        cfg.test_command = "python3 -m unittest discover -s tests"
    # Handoff 的测试/lint/安全扫描必须经过同一 fail-closed 授权器。允许
    # 调用方在 extra 中替换为带审批存储/审计包装的实例；默认使用标准策略。
    cfg.extra.setdefault("command_authorizer", SmartConfirmation())
    if args is not None:
        run_id = str(getattr(args, "run_id", "") or "")
        task_id = str(getattr(args, "task_id", "") or getattr(args, "task", "") or "")
        if run_id:
            cfg.extra.setdefault("run_id", run_id)
        if task_id:
            cfg.extra.setdefault("task_id", task_id)

    if getattr(auto_cfg, "stop_when", ""):
        cfg.stop_when = str(auto_cfg.stop_when)

    # 从 autonomous 配置覆盖（仅 loop_* 字段）
    if auto_cfg.loop_engineering_enabled:
        cfg.loop_type = _coerce_enum(auto_cfg.loop_type, LoopType, cfg.loop_type)
        cfg.discovery_mode = _coerce_enum(
            auto_cfg.loop_discovery_mode, DiscoveryMode, cfg.discovery_mode
        )
        cfg.evaluator_mode = _coerce_enum(
            auto_cfg.loop_evaluator_mode, EvaluatorMode, cfg.evaluator_mode
        )
        cfg.human_checkpoint_every = auto_cfg.loop_human_checkpoint_every
        cfg.max_iterations = auto_cfg.loop_max_iterations
        cfg.max_tokens = auto_cfg.loop_max_tokens
        cfg.sampling_read_ratio = auto_cfg.loop_sampling_read_ratio

    # 从 CLI args 覆盖（最高优先级）
    if args is not None:
        cfg.loop_type = _coerce_enum(
            getattr(args, "loop_type", None), LoopType, cfg.loop_type
        )
        cfg.discovery_mode = _coerce_enum(
            getattr(args, "loop_discovery", None), DiscoveryMode, cfg.discovery_mode
        )
        cfg.evaluator_mode = _coerce_enum(
            getattr(args, "loop_evaluator", None), EvaluatorMode, cfg.evaluator_mode
        )
        cfg.human_checkpoint_every = _coerce_int(
            getattr(args, "loop_human_checkpoint_every", None),
            cfg.human_checkpoint_every,
        )
        cfg.max_iterations = _coerce_int(
            getattr(args, "loop_max_iterations", None), cfg.max_iterations
        )
        cfg.max_tokens = _coerce_int(
            getattr(args, "loop_max_tokens", None), cfg.max_tokens
        )
        cfg.sampling_read_ratio = _coerce_float(
            getattr(args, "loop_sampling_read_ratio", None), cfg.sampling_read_ratio
        )
        # facade 显式传入的根优先；直接传 args 的旧调用保留原路径覆盖语义。
        cfg.project_root = root
        cli_stop_when = getattr(args, "loop_stop_when", None)
        if cli_stop_when is not None and str(cli_stop_when).strip():
            cfg.stop_when = str(cli_stop_when)
        elif not cfg.stop_when and getattr(args, "task", None):
            # 仅当 CLI/配置均未给停止条件时，保留旧的 task 回退行为。
            cfg.stop_when = str(args.task)

    return cfg


def _coerce_int(value: Any, default: int) -> int:
    """将值强制转换为 int，失败返回默认值。"""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any, default: float) -> float:
    """将值强制转换为 float，失败返回默认值。"""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def loop_config_to_dict(cfg: LoopEngineeringConfig) -> Dict[str, Any]:
    """将 LoopEngineeringConfig 序列化为 dict（便于日志和持久化）。"""
    return {
        "loop_type": cfg.loop_type.value,
        "discovery_mode": cfg.discovery_mode.value,
        "evaluator_mode": cfg.evaluator_mode.value,
        "max_iterations": cfg.max_iterations,
        "max_tokens": cfg.max_tokens,
        "human_checkpoint_every": cfg.human_checkpoint_every,
        "sampling_read_ratio": cfg.sampling_read_ratio,
        "stop_when": cfg.stop_when,
        "stage_order": list(cfg.stage_order),
        "project_root": str(cfg.project_root),
        "run_dir": cfg.run_dir,
        "notes_path": cfg.notes_path,
        "test_command": cfg.test_command,
        "test_timeout_sec": cfg.test_timeout_sec,
        "security_analyzer": cfg.security_analyzer,
        "auto_commit": cfg.auto_commit,
        # command_authorizer 是运行时策略对象，不是 JSON 配置。序列化时
        # 排除，避免持久化失败；恢复运行后由 build_loop_config 重新注入。
        "extra": {
            key: value for key, value in cfg.extra.items()
            if key != "command_authorizer"
        },
    }


__all__ = [
    "build_loop_config",
    "loop_config_to_dict",
]
