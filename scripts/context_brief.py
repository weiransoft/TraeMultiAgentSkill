#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""子代理任务简报与独立上下文（v2.15）。

核心职责：
1. 把父会话上下文压缩为有界「任务简报（TaskBrief）」：目标 / 范围 / 验收标准 /
   约束 / 当前任务工作集指针；
2. 每次子代理调用生成独立 `brief_id` 与独立目录，避免跨调用上下文污染；
3. 历史字段（messages/history/tool_results/...）与超长字段转存外部记忆，
   prompt 内只保留 `memory_id` 指针与字符数；
4. 子代理返回后把结果写入外部记忆（Brief In / Artifact Out），父上下文只保留指针。

设计文档：docs/dev/CONTEXT_ISOLATION_AND_EXTERNAL_MEMORY.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# 同目录模块：保证作为脚本或包被导入时都能找到 external_memory
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from external_memory import (  # noqa: E402
    ExternalMemoryError,
    ExternalMemoryStore,
    atomic_write_json,
    atomic_write_text,
    utc_now,
)


# 命中以下字段名（大小写不敏感）的历史字段永不内联进 prompt。
HISTORY_FIELDS = frozenset(
    {
        "messages",
        "history",
        "conversation",
        "chat_history",
        "transcript",
        "tool_results",
        "tool_calls",
        "events",
        "previous_outputs",
        "all_outputs",
        "full_output",
        "raw_context",
        "outputs",
        "prev_results",
        "notes_snapshot",
        "agent_output",
        "records",
        "logs",
    }
)

# 默认单字段内联上限（字符）：超过即转存外部记忆（或截断）。
DEFAULT_MAX_FIELD_CHARS = 2000
# 默认精简上下文 JSON 总预算（字符）。
DEFAULT_MAX_CONTEXT_CHARS = 6000
# 默认工作集条目数量上限。
DEFAULT_WORKING_SET_LIMIT = 12
# 默认简报中 objective 长度上限。
DEFAULT_OBJECTIVE_CHARS = 2000

# 仅内部使用、不应进入 prompt 的字段。
_ALREADY_SURFACED_FIELDS = frozenset(
    {
        "objective",
        "task_id",
        "ticket_id",
        "run_id",
        "stage",
        "iteration_index",
        "acceptance_criteria",
        "success_criteria",
        "allowed_paths",
        "protected_paths",
        "instructions",
        "no_commit",
        "no_push",
        "commit_policy",
        "constraints",
    }
)

# 需要显式传递到 host_llm_bridge 请求元数据的精简字段。
_BRIEF_CONTEXT_KEYS = (
    "task_id",
    "ticket_id",
    "run_id",
    "project_root",
    "stage",
    "stage_number",
    "iteration_index",
    "attempt_id",
    "lease_token",
    "allowed_paths",
    "protected_paths",
)


def _safe_component(value: Any) -> str:
    """把候选值转成可安全用作目录组件的字符串；非法则返回空串。

    允许 Unicode（如中文 run_id），但拒绝路径分隔符、控制字符与 ``.``/``..``。
    """
    text = str(value or "").strip()
    if not text or len(text) > 64:
        return ""
    if text in (".", ".."):
        return ""
    if "/" in text or "\\" in text or "\x00" in text:
        return ""
    if any(ord(char) < 32 for char in text):
        return ""
    if text.startswith("."):
        return ""
    return text


def _sanitize_text(value: Any) -> str:
    """复用证据层脱敏函数；不可用时直接转字符串。"""
    text = "" if value is None else str(value)
    try:
        from engineering.evidence import sanitize_text

        return sanitize_text(text)
    except Exception:
        return text


def _cap_text(value: Any, limit: int) -> str:
    """转字符串并按上限截断（带明确省略标记）。"""
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 30)] + "\n...[已截断，共 %d 字符]" % len(text)


def _serialize(value: Any) -> str:
    """稳定序列化，用于长度判断与内联 JSON。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(value)


def _shape_of(value: Any) -> str:
    """生成字段形状摘要（不含正文），让子代理知道转存字段是什么结构。"""
    if isinstance(value, dict):
        keys = [str(key) for key in list(value.keys())[:10]]
        more = "" if len(value) <= 10 else ",..."
        return "dict(keys=[%s%s])" % (", ".join(keys), more)
    if isinstance(value, (list, tuple)):
        sample = ""
        if value and isinstance(value[0], dict):
            sample = ", item_keys=[%s]" % ", ".join(
                str(key) for key in list(value[0].keys())[:8]
            )
        return "list(len=%d%s)" % (len(value), sample)
    if isinstance(value, str):
        return "str(len=%d)" % len(value)
    return type(value).__name__


def resolve_state_root(
    context: Optional[Dict[str, Any]],
    project_root: Optional[Path] = None,
) -> Tuple[Optional[Path], bool]:
    """确定共享状态目录。

    返回 (root, explicit)：
    - explicit=True 表示调用方显式指定（state_dir/memory_root/环境变量），
      即使目录尚不存在也应创建；
    - explicit=False 表示从已存在的 project_root 推导 `.gnhf/context/<run_id>`；
    - 返回 (None, False) 表示无法持久化（不伪造落盘）。

    Args:
        context: 子代理上下文
        project_root: 项目根目录候选

    Returns:
        (Path | None, bool)
    """
    data = context if isinstance(context, dict) else {}
    for key in ("state_dir", "memory_root", "context_state_dir"):
        value = data.get(key)
        if value:
            return Path(str(value)).expanduser().resolve(), True
    env_dir = os.environ.get("MAT_CONTEXT_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve(), True
    if project_root is None:
        raw_project = data.get("project_root") or data.get("project_root_path")
        if raw_project:
            project_root = Path(str(raw_project)).expanduser()
    if project_root is not None:
        root_path = Path(project_root).expanduser()
        if root_path.is_dir():
            run_component = _safe_component(
                data.get("run_id") or data.get("run") or ""
            )
            base = root_path.resolve() / ".gnhf" / "context"
            return (base / run_component if run_component else base), False
    return None, False


@dataclass
class TaskBrief:
    """窄上下文任务简报（一次子代理调用对应一个 brief_id）。"""

    brief_id: str
    agent_type: str
    task_id: str = ""
    run_id: str = ""
    stage: str = ""
    iteration: Any = ""
    objective: str = ""
    scope: Dict[str, Any] = field(default_factory=dict)
    success_criteria: List[Any] = field(default_factory=list)
    constraints: Dict[str, Any] = field(default_factory=dict)
    state_dir: str = ""
    memory_available: bool = False
    working_set_scope: str = ""
    working_set: List[Dict[str, Any]] = field(default_factory=list)
    scratchpad: List[Dict[str, Any]] = field(default_factory=list)
    context_fields: Dict[str, Any] = field(default_factory=dict)
    omitted_fields: List[Dict[str, Any]] = field(default_factory=list)
    references: List[Dict[str, Any]] = field(default_factory=list)
    brief_path: str = ""
    created_at: str = field(default_factory=utc_now)

    def to_dict(self) -> Dict[str, Any]:
        """完整字典表示（写入 agents/<brief_id>/brief.json）。"""
        return asdict(self)


@dataclass
class PreparedContext:
    """一次子代理调用的准备结果：prompt 上下文块 + 简报 + 存储句柄。"""

    brief: TaskBrief
    prompt_context: str
    store: Optional[ExternalMemoryStore] = None
    brief_path: str = ""
    agent_dir: str = ""

    @property
    def brief_id(self) -> str:
        return self.brief.brief_id

    @property
    def state_dir(self) -> str:
        return self.brief.state_dir

    def public_context(self) -> Dict[str, Any]:
        """返回可安全写入桥接请求/元数据的小上下文（不含历史与长正文）。"""
        brief = self.brief
        context: Dict[str, Any] = {
            "brief_id": brief.brief_id,
            "agent_type": brief.agent_type,
            "task_id": brief.task_id,
            "run_id": brief.run_id,
            "objective": brief.objective,
            "scope": brief.scope,
            "success_criteria": brief.success_criteria,
            "constraints": brief.constraints,
            "state_dir": brief.state_dir,
            "context_fields": brief.context_fields,
            "working_set": brief.working_set,
            "omitted_fields": brief.omitted_fields,
            "references": brief.references,
            "memory_available": brief.memory_available,
        }
        return context


def _new_brief_id() -> str:
    """生成调用级唯一 brief_id。"""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return "brief-%s-%s" % (timestamp, uuid.uuid4().hex[:8])


def _merge_working_set_pointers(working: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把工作集 entries 精简为 brief 中的指针列表（有界字段）。"""
    pointers: List[Dict[str, Any]] = []
    for item in working.get("entries") or []:
        if not isinstance(item, dict):
            continue
        pointers.append(
            {
                "memory_id": item.get("memory_id", ""),
                "kind": item.get("kind", ""),
                "task_id": item.get("task_id", ""),
                "title": _cap_text(item.get("title") or "", 120),
                "summary": _cap_text(item.get("preview") or item.get("summary") or "", 300),
                "created_at": item.get("created_at", ""),
            }
        )
    return pointers


def _render_prompt_context(brief: TaskBrief) -> str:
    """将 TaskBrief 渲染为有界 Markdown 上下文块（供放进 `## 上下文`）。"""
    lines: List[str] = []

    def add_list(label: str, items: Sequence[Any], limit: int = 12) -> None:
        """渲染有序/无序列表，超出条数时明确标注。"""
        values = [item for item in items if item not in (None, "", [], {})]
        if not values:
            return
        for item in values[:limit]:
            if isinstance(item, (dict, list)):
                rendered = _cap_text(_serialize(item), 300)
            else:
                rendered = _cap_text(item, 300)
            lines.append("- %s: %s" % (label, rendered))
        if len(values) > limit:
            lines.append("- %s: ...（其余 %d 项省略）" % (label, len(values) - limit))

    # 1. 任务简报
    lines.append("### 任务简报（Task Brief）")
    lines.append("- brief_id: %s" % brief.brief_id)
    lines.append("- agent_type: %s" % brief.agent_type)
    if brief.task_id:
        lines.append("- task_id: %s" % brief.task_id)
    if brief.run_id:
        lines.append("- run_id: %s" % brief.run_id)
    if brief.stage:
        lines.append("- stage: %s" % brief.stage)
    if brief.iteration not in (None, ""):
        lines.append("- iteration: %s" % brief.iteration)
    lines.append("- objective: %s" % _cap_text(brief.objective, DEFAULT_OBJECTIVE_CHARS))
    if brief.scope:
        lines.append("- scope: %s" % _cap_text(_serialize(brief.scope), 1200))
    if brief.success_criteria:
        lines.append(
            "- success_criteria: %s"
            % _cap_text(_serialize(brief.success_criteria), 1200)
        )
    if brief.constraints:
        lines.append("- constraints: %s" % _cap_text(_serialize(brief.constraints), 1200))

    # 2. 共享状态与外部记忆
    lines.append("")
    lines.append("### 共享状态与外部记忆")
    if brief.memory_available and brief.state_dir:
        lines.append("- state_dir: %s" % brief.state_dir)
        lines.append(
            "- 约定: 不要假设父会话历史可见；只使用本简报与工作集指针，"
            "需要细节时按需读取；完成事项/文件结论/验证结果写入共享状态并在最终输出给出 memory_id"
        )
        if brief.working_set:
            lines.append(
                "- 工作集（scope=%s）：" % (brief.working_set_scope or "task")
            )
            for item in brief.working_set:
                lines.append(
                    "  - [%s] kind=%s task=%s title=%s summary=%s"
                    % (
                        item.get("memory_id", ""),
                        item.get("kind", ""),
                        item.get("task_id") or "-",
                        item.get("title", ""),
                        item.get("summary", ""),
                    )
                )
        else:
            lines.append("- 工作集: （当前任务暂无外部记忆条目）")
        if brief.scratchpad:
            lines.append("- Scratchpad（最近事件）：")
            for event in brief.scratchpad:
                lines.append(
                    "  - #%s%s %s"
                    % (
                        event.get("seq", ""),
                        (" [%s]" % event.get("role")) if event.get("role") else "",
                        _cap_text(event.get("text", ""), 200),
                    )
                )
        if brief.omitted_fields:
            lines.append("- 已转存字段（不在 prompt 内联）：")
            for item in brief.omitted_fields:
                if item.get("memory_id"):
                    lines.append(
                        "  - %s -> %s（%s 字符，%s）"
                        % (
                            item.get("field"),
                            item.get("memory_id"),
                            item.get("chars"),
                            item.get("shape") or "",
                        )
                    )
                else:
                    lines.append(
                        "  - %s：已省略（%s 字符，%s；%s）"
                        % (
                            item.get("field"),
                            item.get("chars"),
                            item.get("shape") or "",
                            item.get("reason") or "未落盘",
                        )
                    )
        lines.append("- 按需读取（工具命令）：")
        lines.append(
            '  - python3 scripts/external_memory.py --root "%s" get <memory_id>'
            % brief.state_dir
        )
        lines.append(
            '  - python3 scripts/external_memory.py --root "%s" search "<关键词>" --limit 5'
            % brief.state_dir
        )
        lines.append(
            '  - python3 scripts/external_memory.py --root "%s" working-set --task-id %s'
            % (brief.state_dir, brief.task_id or "<task_id>")
        )
    else:
        lines.append(
            "- state_dir: （本次未启用外部记忆落盘；以下省略字段未持久化）"
        )
        if brief.working_set:
            lines.append("- 工作集: %s" % _cap_text(_serialize(brief.working_set), 2000))
        if brief.omitted_fields:
            lines.append("- 已省略字段：")
            for item in brief.omitted_fields:
                lines.append(
                    "  - %s（%s 字符，%s）"
                    % (item.get("field"), item.get("chars"), item.get("shape") or "")
                )

    # 3. 精简内联上下文
    lines.append("")
    lines.append("### 精简上下文")
    if brief.context_fields:
        lines.append(
            "```json\n%s\n```"
            % json.dumps(brief.context_fields, ensure_ascii=False, indent=2, default=str)
        )
    else:
        lines.append("（无额外内联字段）")

    return "\n".join(lines)


def _externalize_field(
    store: ExternalMemoryStore,
    field_name: str,
    value: Any,
    *,
    task_id: str,
    reason: str,
) -> Dict[str, Any]:
    """把单个上下文字段转存为外部记忆，返回 omitted_fields 描述项。"""
    serialized = _serialize(value)
    record = store.put(
        "context_blob",
        "上下文转存字段: %s" % field_name,
        value,
        task_id=task_id,
        summary="来自上下文字段 %s（%s）" % (field_name, reason),
        tags=["context", field_name],
        metadata={"field": field_name, "reason": reason},
    )
    return {
        "field": field_name,
        "chars": len(serialized),
        "shape": _shape_of(value),
        "memory_id": record.memory_id,
        "reason": reason,
    }


def prepare_agent_context(
    agent_type: str,
    task: str,
    context: Optional[Dict[str, Any]] = None,
    *,
    project_root: Optional[Path] = None,
    max_field_chars: int = DEFAULT_MAX_FIELD_CHARS,
    max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    working_set_limit: int = DEFAULT_WORKING_SET_LIMIT,
) -> PreparedContext:
    """为一次子代理调用构建独立简报与有界 prompt 上下文。

    本函数不修改调用方传入的 context；每次调用生成新的 brief_id 与独立目录。

    Args:
        agent_type: 子代理角色
        task: 任务描述
        context: 父上下文（可包含历史字段、超大字段）
        project_root: 项目根目录（可选；用于推导默认共享状态目录）
        max_field_chars: 单字段内联字符上限
        max_context_chars: 精简上下文 JSON 总字符预算
        working_set_limit: 工作集条目上限

    Returns:
        PreparedContext: prompt_context / brief / store / 独立目录路径
    """
    raw_context = dict(context) if isinstance(context, dict) else {}
    configured_field = raw_context.get("context_brief_max_field_chars")
    if isinstance(configured_field, int) and configured_field > 0:
        max_field_chars = configured_field
    configured_total = raw_context.get("context_brief_max_chars")
    if isinstance(configured_total, int) and configured_total > 0:
        max_context_chars = configured_total

    isolation_enabled = raw_context.get("context_isolation") is not False
    external_enabled = raw_context.get("external_memory") is not False
    state_root, explicit = resolve_state_root(raw_context, project_root)

    store: Optional[ExternalMemoryStore] = None
    if isolation_enabled and external_enabled and state_root is not None:
        try:
            store = ExternalMemoryStore(
                state_root,
                run_id=str(raw_context.get("run_id") or raw_context.get("run") or ""),
                project_root=project_root,
            )
        except (ExternalMemoryError, ValueError, OSError):
            # 外部记忆不可写时诚实降级：不伪造落盘，只做有界截断。
            store = None

    task_id = str(
        raw_context.get("task_id") or raw_context.get("ticket_id") or ""
    ).strip()
    run_id = str(
        raw_context.get("run_id")
        or (store.run_id if store is not None else "")
        or ""
    ).strip()
    brief_id = _new_brief_id()

    # ---- 提取简报字段 ----
    # 当前调用任务（task 参数）优先于 run 级 objective，避免把总目标误当子任务。
    objective_raw = task or raw_context.get("objective") or ""
    objective = _cap_text(_sanitize_text(str(objective_raw)), DEFAULT_OBJECTIVE_CHARS)
    run_objective = raw_context.get("objective") or ""
    stage = str(raw_context.get("stage") or "").strip()
    iteration = raw_context.get("iteration_index", raw_context.get("iteration", ""))
    scope: Dict[str, Any] = {}
    if raw_context.get("allowed_paths"):
        scope["allowed_paths"] = list(raw_context.get("allowed_paths") or [])
    if raw_context.get("protected_paths"):
        scope["protected_paths"] = list(raw_context.get("protected_paths") or [])
    documents = raw_context.get("documents")
    if isinstance(documents, dict) and documents:
        # 只保留文档路径/形状摘要，绝不把文档正文复制进 scope。
        paths: Dict[str, str] = {}
        for key, value in documents.items():
            if isinstance(value, dict):
                paths[str(key)] = str(value.get("path") or "<inline:%s>" % _shape_of(value))
            elif isinstance(value, str) and len(value) <= 300:
                paths[str(key)] = value
            else:
                paths[str(key)] = "<%s>" % _shape_of(value)
        scope["documents"] = paths
    for doc_key in (
        "document_paths",
        "prd_path",
        "architecture_path",
        "test_plan_path",
        "spec_path",
        "run_dir",
    ):
        value = raw_context.get(doc_key)
        if value:
            scope[doc_key] = value
    if raw_context.get("allowed_paths") and not scope.get("allowed_paths"):
        scope["allowed_paths"] = list(raw_context.get("allowed_paths") or [])

    success_criteria_raw = (
        raw_context.get("success_criteria")
        or raw_context.get("acceptance_criteria")
        or []
    )
    if isinstance(success_criteria_raw, (str, dict)):
        success_criteria = [success_criteria_raw]
    else:
        success_criteria = list(success_criteria_raw or [])

    constraints: Dict[str, Any] = {}
    for key in (
        "no_commit",
        "no_push",
        "commit_policy",
        "instructions",
        "output_protocol",
        "fix_attempt",
        "base_sha",
        "allowed_paths",
        "protected_paths",
    ):
        if key in raw_context and raw_context.get(key) not in (None, "", [], {}):
            constraints[key] = raw_context.get(key)
    if raw_context.get("constraints"):
        constraints["constraints"] = raw_context.get("constraints")
    if run_objective and str(run_objective) != str(objective):
        constraints["run_objective"] = _cap_text(str(run_objective), 600)

    # ---- 字段级外部化/截断 ----
    context_fields: Dict[str, Any] = {}
    omitted_fields: List[Dict[str, Any]] = []
    references: List[Dict[str, Any]] = []

    # 显式保留可定位字段（即使不在摘要中，也方便宿主/测试识别）
    for key in _BRIEF_CONTEXT_KEYS:
        if key in raw_context and raw_context.get(key) not in (None, "", [], {}):
            context_fields[key] = raw_context.get(key)

    # ponytail_decision_ladder 已由适配器单独注入，不重复序列化
    skip_keys = set(_ALREADY_SURFACED_FIELDS) | {
        "ponytail_decision_ladder",
        "context_brief_max_field_chars",
        "context_brief_max_chars",
        "context_isolation",
        "external_memory",
        "state_dir",
        "memory_root",
        "context_state_dir",
        "objective",
    }

    for raw_key, value in raw_context.items():
        key = str(raw_key)
        # 内部运行时句柄（如 _ponytail_engine）不进入 prompt
        if key.startswith("_") or key in skip_keys:
            continue
        lowered = key.lower()
        if lowered in HISTORY_FIELDS:
            if store is not None:
                omitted = _externalize_field(
                    store, key, value, task_id=task_id, reason="history_field"
                )
                omitted_fields.append(omitted)
                references.append(
                    {
                        "field": key,
                        "memory_id": omitted["memory_id"],
                        "kind": "context_blob",
                    }
                )
            else:
                omitted_fields.append(
                    {
                        "field": key,
                        "chars": len(_serialize(value)),
                        "shape": _shape_of(value),
                        "memory_id": "",
                        "reason": "history_field_not_persisted",
                    }
                )
            continue
        serialized = _serialize(value)
        if len(serialized) > max_field_chars:
            if store is not None:
                omitted = _externalize_field(
                    store, key, value, task_id=task_id, reason="oversized_field"
                )
                omitted_fields.append(omitted)
                references.append(
                    {
                        "field": key,
                        "memory_id": omitted["memory_id"],
                        "kind": "context_blob",
                    }
                )
            else:
                context_fields[key] = _cap_text(serialized, max_field_chars)
                omitted_fields.append(
                    {
                        "field": key,
                        "chars": len(serialized),
                        "shape": _shape_of(value),
                        "memory_id": "",
                        "reason": "truncated_not_persisted",
                    }
                )
            continue
        context_fields[key] = value

    # 总预算控制：超预算时优先把最长的可序列化字段转存/截断，保证 prompt 有界。
    budget = max(512, int(max_context_chars))
    while len(_serialize(context_fields)) > budget and context_fields:
        # 选最长字段（按序列化长度）
        largest_key = max(
            context_fields.keys(),
            key=lambda name: len(_serialize(context_fields.get(name))),
        )
        value = context_fields.pop(largest_key)
        serialized_len = len(_serialize(value))
        if store is not None:
            omitted = _externalize_field(
                store, largest_key, value, task_id=task_id, reason="context_budget"
            )
            omitted_fields.append(omitted)
            references.append(
                {
                    "field": largest_key,
                    "memory_id": omitted["memory_id"],
                    "kind": "context_blob",
                }
            )
        else:
            omitted_fields.append(
                {
                    "field": largest_key,
                    "chars": serialized_len,
                    "shape": _shape_of(value),
                    "memory_id": "",
                    "reason": "context_budget_not_persisted",
                }
            )

    # ---- 工作集 ----
    working_pointers: List[Dict[str, Any]] = []
    scratchpad_events: List[Dict[str, Any]] = []
    working_scope = ""
    if store is not None:
        try:
            working = store.working_set(
                task_id,
                limit=max(1, int(working_set_limit)),
                scratchpad_limit=5,
            )
            working_scope = str(working.get("scope") or "")
            working_pointers = _merge_working_set_pointers(working)
            scratchpad_events = [
                {
                    "seq": event.get("seq"),
                    "role": event.get("role"),
                    "text": _cap_text(event.get("text") or "", 200),
                }
                for event in (working.get("scratchpad") or [])
            ]
        except (ExternalMemoryError, OSError, ValueError):
            working_pointers = []
            scratchpad_events = []
    elif raw_context.get("working_set") is not None:
        raw_working = raw_context.get("working_set")
        if isinstance(raw_working, dict):
            working_scope = str(raw_working.get("scope") or "provided")
            working_pointers = _merge_working_set_pointers(raw_working)
        elif isinstance(raw_working, list):
            working_scope = "provided"
            working_pointers = [
                item if isinstance(item, dict) else {"summary": str(item)}
                for item in raw_working[: max(1, int(working_set_limit))]
            ]

    brief = TaskBrief(
        brief_id=brief_id,
        agent_type=str(agent_type or ""),
        task_id=task_id,
        run_id=run_id,
        stage=stage,
        iteration=iteration,
        objective=objective,
        scope=scope,
        success_criteria=success_criteria,
        constraints=constraints,
        state_dir=str(store.root) if store is not None else "",
        memory_available=store is not None,
        working_set_scope=working_scope,
        working_set=working_pointers,
        scratchpad=scratchpad_events,
        context_fields=context_fields,
        omitted_fields=omitted_fields,
        references=references,
    )

    # ---- 独立调用目录持久化（每调用一份，互不污染） ----
    brief_path = ""
    agent_dir = ""
    if store is not None:
        agent_dir_path = store.root / "agents" / brief_id
        try:
            agent_dir_path.mkdir(parents=True, exist_ok=True)
            brief.brief_path = str(agent_dir_path / "brief.json")
            prompt_markdown = "## 上下文\n\n" + _render_prompt_context(brief) + "\n"
            atomic_write_json(agent_dir_path / "brief.json", brief.to_dict())
            atomic_write_text(agent_dir_path / "brief.md", prompt_markdown)
            brief_path = brief.brief_path
            agent_dir = str(agent_dir_path)
        except OSError:
            # 目录/文件写入失败时保持内存简报可用，但明确不声称已落盘。
            brief.brief_path = ""
            brief_path = ""
            agent_dir = ""

    prompt_context = _render_prompt_context(brief)
    return PreparedContext(
        brief=brief,
        prompt_context=prompt_context,
        store=store,
        brief_path=brief_path,
        agent_dir=agent_dir,
    )


def ingest_agent_result(
    prepared: PreparedContext,
    result: Dict[str, Any],
    *,
    agent_type: str = "",
    task: str = "",
) -> Optional[Dict[str, Any]]:
    """把子代理结果写入外部记忆并更新共享状态。

    Brief In / Artifact Out：完整输出写入 artifact，父上下文只需保留返回的
    memory_id 指针；同时写入 agents/<brief_id>/result.json 便于调用审计。

    Returns:
        结果指针字典 {"memory_id":..., "brief_id":..., "path":...}；无存储返回 None。
    """
    store = prepared.store
    if store is None:
        return None
    brief = prepared.brief
    output = str(result.get("output") or "")
    error = str(result.get("error") or "")
    success = bool(result.get("success"))
    role = str(agent_type or brief.agent_type or "")
    summary_source = output or error or ("success" if success else "failed")
    payload = {
        "brief_id": brief.brief_id,
        "agent_type": role,
        "task_id": brief.task_id,
        "success": success,
        "output": output,
        "error": error,
        "request_id": str(result.get("request_id") or ""),
        "platform": str(result.get("platform") or ""),
        "timed_out": bool(result.get("timed_out")),
        "duration_sec": result.get("duration_sec", 0.0),
        "task": _cap_text(task or brief.objective, 1000),
    }
    try:
        record = store.put(
            "agent_result",
            "%s 结果: %s" % (role or "agent", _cap_text(task or brief.objective, 80)),
            payload,
            task_id=brief.task_id,
            summary=summary_source[:300],
            tags=[role, "success" if success else "failure"],
            refs=[brief.brief_id]
            + (
                [str(result.get("request_id"))]
                if result.get("request_id")
                else []
            ),
            metadata={
                "brief_id": brief.brief_id,
                "request_id": str(result.get("request_id") or ""),
                "platform": str(result.get("platform") or ""),
            },
        )
        try:
            store.append_scratchpad(
                "%s %s：%s"
                % (role or "agent", "完成" if success else "失败", summary_source[:200]),
                task_id=brief.task_id,
                role=role,
                refs=[record.memory_id],
            )
        except (ExternalMemoryError, OSError, ValueError):
            pass
        try:
            store.update_state(
                last_agent={
                    "agent_type": role,
                    "success": success,
                    "memory_id": record.memory_id,
                    "brief_id": brief.brief_id,
                    "task_id": brief.task_id,
                },
                last_memory_id=record.memory_id,
                current_agent=role,
            )
        except (ExternalMemoryError, OSError, ValueError):
            pass
        pointer = {
            "memory_id": record.memory_id,
            "brief_id": brief.brief_id,
            "path": str(record_path(store, record.memory_id)),
            "success": success,
        }
        if prepared.agent_dir:
            try:
                atomic_write_json(
                    Path(prepared.agent_dir) / "result.json",
                    {
                        "schema_version": 1,
                        "brief_id": brief.brief_id,
                        "memory_id": record.memory_id,
                        "success": success,
                        "error": error[:1000],
                        "request_id": str(result.get("request_id") or ""),
                        "output_preview": output[:500],
                        "created_at": utc_now(),
                    },
                )
            except OSError:
                pass
        return pointer
    except (ExternalMemoryError, OSError, ValueError):
        return None


def record_path(store: ExternalMemoryStore, memory_id: str) -> Path:
    """返回指定记忆的 artifact 路径（调用方已保证 memory_id 来自 store）。"""
    return store.artifacts_dir / ("%s.json" % memory_id)


# ====================================================================== #
# CLI：独立生成简报（宿主 LLM 手动派发子代理时使用）                      #
# ====================================================================== #


def _build_parser() -> argparse.ArgumentParser:
    """构造 context_brief CLI 解析器。"""
    parser = argparse.ArgumentParser(
        description="生成子代理任务简报（Task Brief）与有界上下文"
    )
    parser.add_argument("--agent", required=True, help="子代理角色")
    parser.add_argument("--task", required=True, help="任务描述")
    parser.add_argument("--root", default="", help="共享状态目录（覆盖默认）")
    parser.add_argument("--project-root", default="", help="项目根目录（默认读取上下文或当前目录）")
    parser.add_argument("--run-id", default="", help="运行时 ID")
    parser.add_argument("--context-file", default="", help="上下文 JSON 文件路径")
    parser.add_argument("--context-json", default="", help="上下文 JSON 字符串")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI 入口：成功返回 0，参数/读取错误返回 2。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    try:
        raw: Dict[str, Any] = {}
        if args.context_file:
            raw = json.loads(Path(args.context_file).read_text(encoding="utf-8"))
        elif args.context_json:
            raw = json.loads(args.context_json)
        if not isinstance(raw, dict):
            raise ValueError("上下文必须是 JSON 对象")
        raw = dict(raw)
        if args.root:
            raw["state_dir"] = args.root
        if args.run_id:
            raw["run_id"] = args.run_id
        # 项目根优先级：CLI 显式参数 > 上下文中的 project_root > 当前目录
        raw_project = raw.get("project_root") or raw.get("project_root_path") or ""
        effective_project = (
            args.project_root or str(raw_project) or os.getcwd()
        )
        raw.setdefault("project_root", effective_project)
        prepared = prepare_agent_context(
            args.agent,
            args.task,
            raw,
            project_root=Path(effective_project),
        )
    except (OSError, ValueError, ExternalMemoryError) as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2
    if args.as_json:
        print(
            json.dumps(
                {
                    "brief": prepared.brief.to_dict(),
                    "prompt_context": prepared.prompt_context,
                    "brief_path": prepared.brief_path,
                    "agent_dir": prepared.agent_dir,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print("## 上下文\n")
        print(prepared.prompt_context)
    return 0


if __name__ == "__main__":
    sys.exit(main())
