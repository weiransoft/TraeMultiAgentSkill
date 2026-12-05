#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TaskListManager - 任务清单管理器

基于 Anthropic 文章《Effective Harnesses for Long-Running Agents》的核心思想：
- 像人类工程师一样维护任务清单（TODO.md）
- 支持任务拆解和优先级排序
- 跟踪任务进度和状态

Engineering Fusion 合同说明：
- v1 JSON 可只读加载，并在首次成功写回时迁移到 v2；
- 未知字段保存在 extra/metadata 中，避免迁移时丢失扩展；
- 清单写操作使用同进程 RLock 与稳定 .lock 文件上的跨进程 flock，并通过
  临时文件 fsync + os.replace 原子替换，避免半份 JSON 和并发读改写丢失；
- update_task_status 仅为旧调用方保留直接设置语义，新 autonomous/lifecycle
  路径必须使用 transition_task、claim_next、complete_task 等严格 API。
"""

import copy
import hashlib
import hmac
import json
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

try:
    # Unix 本地文件锁由内核在进程退出/关闭 fd 时自动释放，不存在
    # “PID 已死但锁文件仍在”的危险接管窗口。
    import fcntl
except ImportError:  # pragma: no cover - 取决于实际运行平台
    fcntl = None


TASKLIST_SCHEMA_VERSION = 2
EVIDENCE_ID_RE = re.compile(r"^ev-\d{6,}$")
LOCK_POLL_INTERVAL_SECONDS = 0.05

EvidenceVerifier = Callable[
    ["TaskItem", Sequence[str], Optional[str], Optional[str]],
    None,
]


class TaskStatus(Enum):
    """任务状态。ready 不是持久化状态，而是 pending 的 frontier 派生结果。"""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    FAILED = "failed"
    NEEDS_INFO = "needs_info"
    WAITING_FOR_USER = "waiting_for_user"


class TaskPriority(Enum):
    """任务优先级，数值越小越优先。"""

    CRITICAL = 1
    HIGH = 2
    MEDIUM = 3
    LOW = 4


class TaskListSchemaError(ValueError):
    """JSON 版本、字段类型、状态或 ID 不满足清单合同。"""


class TaskListConflictError(RuntimeError):
    """revision CAS、锁等待或并发写冲突。"""

    def __init__(self, message: str, error_code: str = "conflict", **details: Any):
        super().__init__(message)
        self.error_code = error_code
        self.details = details


class TaskListDependencyError(ValueError):
    """重复 ID、缺失依赖、自依赖或依赖环。"""

    def __init__(
        self,
        message: str,
        path: Optional[List[str]] = None,
        missing_ids: Optional[List[str]] = None,
        duplicate_ids: Optional[List[str]] = None,
        requires_evidence: bool = False,
    ):
        super().__init__(message)
        self.path = list(path or [])
        self.missing_ids = list(missing_ids or [])
        self.duplicate_ids = list(duplicate_ids or [])
        self.requires_evidence = requires_evidence


class TaskLeaseError(RuntimeError):
    """租约状态或 lease 操作不合法。"""


class TaskLeaseLostError(TaskLeaseError):
    """旧 attempt/token 已失去所有权，或租约已经过期。"""


class TaskTransitionError(TaskListConflictError):
    """非法状态迁移或完成证据不满足要求。"""


class TaskNotFoundError(TaskListConflictError):
    """清单中不存在指定 task_id。"""


_STATUS_ALIASES = {
    "pending": TaskStatus.PENDING,
    "todo": TaskStatus.PENDING,
    "to_do": TaskStatus.PENDING,
    "in_progress": TaskStatus.IN_PROGRESS,
    "in-progress": TaskStatus.IN_PROGRESS,
    "in progress": TaskStatus.IN_PROGRESS,
    "doing": TaskStatus.IN_PROGRESS,
    "completed": TaskStatus.COMPLETED,
    "complete": TaskStatus.COMPLETED,
    "done": TaskStatus.COMPLETED,
    "blocked": TaskStatus.BLOCKED,
    "cancelled": TaskStatus.CANCELLED,
    "canceled": TaskStatus.CANCELLED,
    "failed": TaskStatus.FAILED,
    "needs_info": TaskStatus.NEEDS_INFO,
    "needs-info": TaskStatus.NEEDS_INFO,
    "needs info": TaskStatus.NEEDS_INFO,
    "waiting_for_user": TaskStatus.WAITING_FOR_USER,
    "waiting-for-user": TaskStatus.WAITING_FOR_USER,
    "waiting for user": TaskStatus.WAITING_FOR_USER,
}

_PRIORITY_ALIASES = {
    "critical": TaskPriority.CRITICAL,
    "p0": TaskPriority.CRITICAL,
    "highest": TaskPriority.CRITICAL,
    "high": TaskPriority.HIGH,
    "p1": TaskPriority.HIGH,
    "medium": TaskPriority.MEDIUM,
    "normal": TaskPriority.MEDIUM,
    "p2": TaskPriority.MEDIUM,
    "low": TaskPriority.LOW,
    "p3": TaskPriority.LOW,
}

_V2_ONLY_STATUSES = {
    TaskStatus.FAILED,
    TaskStatus.NEEDS_INFO,
    TaskStatus.WAITING_FOR_USER,
}

# 严格状态机。BLOCKED -> IN_PROGRESS 是测试计划 TC-FUSION-031 明确保留的
# “解除阻塞后重新执行”边；其余恢复路径通常应先显式回到 PENDING。
_ALLOWED_TRANSITIONS = {
    TaskStatus.PENDING: {
        TaskStatus.IN_PROGRESS,
        TaskStatus.BLOCKED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.IN_PROGRESS: {
        TaskStatus.COMPLETED,
        TaskStatus.PENDING,
        TaskStatus.FAILED,
        TaskStatus.BLOCKED,
        TaskStatus.NEEDS_INFO,
        TaskStatus.WAITING_FOR_USER,
        TaskStatus.CANCELLED,
    },
    TaskStatus.FAILED: {TaskStatus.PENDING},
    TaskStatus.NEEDS_INFO: {TaskStatus.PENDING, TaskStatus.CANCELLED},
    TaskStatus.WAITING_FOR_USER: {
        TaskStatus.PENDING,
        TaskStatus.IN_PROGRESS,
        TaskStatus.CANCELLED,
    },
    TaskStatus.BLOCKED: {
        TaskStatus.PENDING,
        TaskStatus.IN_PROGRESS,
        TaskStatus.CANCELLED,
    },
    # COMPLETED/CANCELLED 为终态；重复 COMPLETED 由专门的幂等分支处理。
    TaskStatus.COMPLETED: set(),
    TaskStatus.CANCELLED: set(),
}

_TASK_LIST_FIELDS = None  # 在 TaskList 定义后填充，供未知字段迁移使用。


def _utc_now() -> datetime:
    """返回带 UTC 时区的当前时间；测试可替换此函数以控制租约时钟。"""

    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _parse_datetime(value: str) -> datetime:
    """解析 ISO8601；历史 naive 时间按 UTC 解释，避免与新租约比较时报错。"""

    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError) as exc:
        raise TaskListSchemaError(f"非法 ISO8601 时间: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _schema_version(raw: Dict[str, Any], container: str) -> int:
    version = raw.get("schema_version", 1)
    if isinstance(version, bool) or not isinstance(version, int):
        raise TaskListSchemaError(f"{container}.schema_version 必须是整数，实际为 {version!r}")
    if version not in (1, 2):
        raise TaskListSchemaError(
            f"不支持的 {container}.schema_version={version}；当前仅支持 1、2，"
            "拒绝加载未知版本以免静默覆盖新格式"
        )
    return version


def _string_list(
    value: Any,
    field_name: str,
    task_id: str = "",
    allow_empty: bool = True,
) -> List[str]:
    """把旧数据中的 None 规范为 []，但拒绝字符串等会被逐字符展开的坏类型。"""

    if value is None:
        return []
    if isinstance(value, tuple):
        value = list(value)
    if not isinstance(value, list):
        raise TaskListSchemaError(
            f"任务 {task_id or '<unknown>'} 的 {field_name} 必须是列表，实际为 {type(value).__name__}"
        )
    result: List[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise TaskListSchemaError(
                f"任务 {task_id or '<unknown>'} 的 {field_name}[{index}] 必须是字符串"
            )
        if item == "" and not allow_empty:
            raise TaskListSchemaError(
                f"任务 {task_id or '<unknown>'} 的 {field_name}[{index}] 不能为空字符串"
            )
        result.append(item)
    return result


def _number(value: Any, field_name: str, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TaskListSchemaError(f"{field_name} 必须是数字，实际为 {value!r}")
    return float(value)


def _integer(
    value: Any,
    field_name: str,
    default: int = 0,
    minimum: Optional[int] = 0,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise TaskListSchemaError(f"{field_name} 必须是整数，实际为 {value!r}")
    if minimum is not None and value < minimum:
        raise TaskListSchemaError(f"{field_name} 不能小于 {minimum}，实际为 {value}")
    return value


def _string(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TaskListSchemaError(f"字符串字段收到非法类型 {type(value).__name__}")
    return value


def _mapping(value: Any, field_name: str) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TaskListSchemaError(f"{field_name} 必须是对象，实际为 {type(value).__name__}")
    return copy.deepcopy(value)


def _normalize_status(value: Any, task_id: str, allow_v2: bool) -> TaskStatus:
    if isinstance(value, TaskStatus):
        status = value
    elif isinstance(value, str):
        status = _STATUS_ALIASES.get(value.strip().lower())
        if status is None:
            raise TaskListSchemaError(f"任务 {task_id} 含未知 status={value!r}")
    else:
        raise TaskListSchemaError(f"任务 {task_id} 的 status 非法: {value!r}")
    if status in _V2_ONLY_STATUSES and not allow_v2:
        raise TaskListSchemaError(f"v1 任务 {task_id} 不能使用 v2 状态 {status.value}")
    return status


def _normalize_priority(value: Any, task_id: str) -> TaskPriority:
    if isinstance(value, TaskPriority):
        return value
    if isinstance(value, bool):
        raise TaskListSchemaError(f"任务 {task_id} 的 priority 非法: {value!r}")
    if isinstance(value, int):
        try:
            return TaskPriority(value)
        except ValueError as exc:
            raise TaskListSchemaError(f"任务 {task_id} 含未知 priority={value!r}") from exc
    if isinstance(value, str):
        text = value.strip().lower()
        if re.fullmatch(r"[1-4]", text):
            return TaskPriority(int(text))
        priority = _PRIORITY_ALIASES.get(text)
        if priority is not None:
            return priority
    raise TaskListSchemaError(f"任务 {task_id} 含未知 priority={value!r}")


def _normalize_needs_info(value: Any) -> List[Dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise TaskListSchemaError("needs_info 必须是问题对象列表")
    result: List[Dict[str, Any]] = []
    for item in value:
        if isinstance(item, str):
            if not item.strip():
                raise TaskListSchemaError("needs_info 中不能有空问题")
            result.append({"question": item, "blocking": True})
            continue
        if not isinstance(item, dict):
            raise TaskListSchemaError("needs_info 的每一项必须是对象或非空字符串")
        question = item.get("question") or item.get("text") or item.get("title")
        if not isinstance(question, str) or not question.strip():
            raise TaskListSchemaError("needs_info 问题对象必须包含非空 question")
        normalized = copy.deepcopy(item)
        normalized.setdefault("question", question)
        normalized.setdefault("blocking", True)
        result.append(normalized)
    return result


def _normalize_fix_attempts(value: Any) -> Dict[str, int]:
    raw = _mapping(value, "fix_attempts")
    result: Dict[str, int] = {}
    for key, count in raw.items():
        if not isinstance(key, str):
            raise TaskListSchemaError("fix_attempts 的键必须是字符串")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise TaskListSchemaError(f"fix_attempts[{key!r}] 必须是非负整数")
        safe_key = key
        if len(safe_key) > 120:
            # 长 failure fingerprint 不直接塞入 JSON；保留前缀与 SHA-256 摘要。
            digest = hashlib.sha256(safe_key.encode("utf-8")).hexdigest()
            safe_key = safe_key[:48] + ":" + digest
        result[safe_key] = count
    return result


def _ordered_union(first: Iterable[str], second: Iterable[str]) -> List[str]:
    """按首次出现顺序合并依赖并去重，避免静默丢弃 blocked_by 旧边。"""

    return list(dict.fromkeys(list(first) + list(second)))


def _dependency_ids(task: "TaskItem") -> List[str]:
    return _ordered_union(task.depends_on, task.blocked_by)


@dataclass
class TaskItem:
    """
    任务项数据模型。

    原有字段及其顺序保持兼容；Engineering Fusion 新字段全部有安全默认值。
    extra["unknown_fields"] 保存当前版本不认识的 JSON 字段，避免迁移丢数据。
    """

    task_id: str = ""
    title: str = ""
    description: str = ""

    # 状态和优先级
    status: TaskStatus = TaskStatus.PENDING
    priority: TaskPriority = TaskPriority.MEDIUM

    # 负责角色
    assigned_agent: str = ""
    created_by: str = ""

    # 依赖关系：depends_on 为规范 DAG 字段，blocked_by 为同步兼容镜像。
    depends_on: List[str] = field(default_factory=list)
    blocked_by: List[str] = field(default_factory=list)

    # 时间和工时
    estimated_hours: float = 0.0
    actual_hours: float = 0.0
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    due_date: Optional[str] = None

    # 标签和分类
    tags: List[str] = field(default_factory=list)
    category: str = ""

    # 输出和产物
    outputs: List[str] = field(default_factory=list)
    acceptance_criteria: List[str] = field(default_factory=list)

    # 备注
    notes: str = ""
    comments: List[str] = field(default_factory=list)

    # Engineering Fusion §3.1 新增合同字段。
    schema_version: int = TASKLIST_SCHEMA_VERSION
    run_id: str = ""
    goal_id: str = ""
    goal_iteration_no: Optional[int] = None
    requirement_ids: List[str] = field(default_factory=list)
    spec_refs: List[str] = field(default_factory=list)
    sequence: int = 0
    allowed_paths: List[str] = field(default_factory=list)
    changed_paths: List[str] = field(default_factory=list)
    base_sha: str = ""
    head_sha: str = ""
    revision: int = 0
    claim_owner: str = ""
    claim_token: str = ""
    leased_until: Optional[str] = None
    owner_agent: str = ""
    attempt_id: str = ""
    attempts: int = 0
    max_attempts: int = 3
    fix_attempts: Dict[str, int] = field(default_factory=dict)
    review_round: int = 0
    evidence_refs: List[str] = field(default_factory=list)
    requirement_evidence: Dict[str, List[str]] = field(default_factory=dict)
    last_failure_kind: str = ""
    last_error: str = ""
    needs_info: List[Dict[str, Any]] = field(default_factory=list)
    completion_reason: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)
    created_by_run_id: str = ""

    def __post_init__(self) -> None:
        # 直接构造的 TaskItem 也要保持依赖镜像一致；from_dict 会在随后按原始
        # 两字段是否不同补充迁移审计标记。
        self.depends_on = _string_list(self.depends_on, "depends_on", self.task_id)
        self.blocked_by = _string_list(self.blocked_by, "blocked_by", self.task_id)
        union = _ordered_union(self.depends_on, self.blocked_by)
        self.depends_on = list(union)
        self.blocked_by = list(union)
        self.status = _normalize_status(self.status, self.task_id, allow_v2=True)
        self.priority = _normalize_priority(self.priority, self.task_id)
        if not hasattr(self, "_sequence_explicit"):
            self._sequence_explicit = self.sequence != 0

    @property
    def lease_expires_at(self) -> Optional[str]:
        """§3.4 使用的内部名称；持久化仍使用 §3.1 的 leased_until。"""

        return self.leased_until

    @lease_expires_at.setter
    def lease_expires_at(self, value: Optional[str]) -> None:
        self.leased_until = value

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典，并把未知顶层字段按原名写回。"""

        result: Dict[str, Any] = {}
        for item_field in fields(self):
            name = item_field.name
            value = getattr(self, name)
            if isinstance(value, Enum):
                value = value.value
            result[name] = value

        unknown = self.extra.get("unknown_fields", {}) if isinstance(self.extra, dict) else {}
        if not isinstance(unknown, dict):
            raise TaskListSchemaError(f"任务 {self.task_id} 的 extra.unknown_fields 必须是对象")
        for key, value in unknown.items():
            if key in result:
                raise TaskListSchemaError(
                    f"任务 {self.task_id} 的未知字段 {key!r} 与受保护的已知字段冲突"
                )
            result[key] = value
        return result

    @classmethod
    def from_dict(
        cls,
        data: Dict[str, Any],
        list_schema_version: Optional[int] = None,
        index: Optional[int] = None,
    ) -> "TaskItem":
        """
        从旧/新字典迁移任务。

        list_schema_version 由 TaskList.from_dict 传入；item 显式版本必须与清单
        一致，item 缺省时继承清单版本。直接调用本方法时按独立 item 的版本处理。
        本函数不写盘，也不修改调用方传入的字典。
        """

        if not isinstance(data, dict):
            raise TaskListSchemaError("tasks 中的每一项必须是对象")
        raw = copy.deepcopy(data)
        raw_version = _schema_version(raw, "TaskItem")
        if list_schema_version is None:
            effective_version = raw_version
        elif "schema_version" in raw:
            if raw_version != list_schema_version:
                raise TaskListSchemaError(
                    f"TaskItem.schema_version={raw_version} 与清单版本 "
                    f"{list_schema_version} 不一致，拒绝混版迁移"
                )
            effective_version = raw_version
        else:
            effective_version = list_schema_version

        task_id = raw.get("task_id", "")
        if not isinstance(task_id, str) or not task_id.strip():
            raise TaskListSchemaError("每个任务必须有非空字符串 task_id")

        values: Dict[str, Any] = {}
        string_fields = {
            "title",
            "description",
            "assigned_agent",
            "created_by",
            "category",
            "notes",
            "run_id",
            "goal_id",
            "base_sha",
            "head_sha",
            "claim_owner",
            "claim_token",
            "owner_agent",
            "attempt_id",
            "last_failure_kind",
            "completion_reason",
            "created_by_run_id",
        }
        for name in string_fields:
            if name in raw:
                values[name] = _string(raw[name])

        list_fields = {
            "tags",
            "outputs",
            "acceptance_criteria",
            "comments",
            "requirement_ids",
            "spec_refs",
            "allowed_paths",
            "changed_paths",
            "evidence_refs",
        }
        for name in list_fields:
            if name in raw:
                values[name] = _string_list(raw[name], name, task_id)

        if "depends_on" in raw:
            values["depends_on"] = _string_list(raw["depends_on"], "depends_on", task_id)
        if "blocked_by" in raw:
            values["blocked_by"] = _string_list(raw["blocked_by"], "blocked_by", task_id)

        for name in ("estimated_hours", "actual_hours"):
            if name in raw:
                values[name] = _number(raw[name], name)

        integer_fields = {
            "revision": 0,
            "attempts": 0,
            "max_attempts": 3,
            "review_round": 0,
        }
        for name, default in integer_fields.items():
            if name in raw:
                values[name] = _integer(raw[name], name, default=default)
        if "sequence" in raw:
            values["sequence"] = _integer(raw["sequence"], "sequence", default=0)
        elif index is not None:
            values["sequence"] = index
        if "goal_iteration_no" in raw and raw["goal_iteration_no"] is not None:
            values["goal_iteration_no"] = _integer(
                raw["goal_iteration_no"], "goal_iteration_no", minimum=None
            )

        for name in ("created_at", "started_at", "completed_at", "due_date", "leased_until"):
            if name in raw:
                text = _string(raw[name])
                if name == "created_at" and not text:
                    text = datetime.now().isoformat()
                if name == "leased_until" and text:
                    _parse_datetime(text)
                values[name] = text or None if name != "created_at" else text

        values["status"] = _normalize_status(
            raw.get("status", TaskStatus.PENDING.value), task_id, effective_version >= 2
        )
        values["priority"] = _normalize_priority(
            raw.get("priority", TaskPriority.MEDIUM.value), task_id
        )
        if "last_error" in raw:
            # 错误文本可能包含大量输出；只保留前 1000 字，避免任务 JSON 膨胀。
            values["last_error"] = _string(raw["last_error"])[:1000]
        if "needs_info" in raw:
            values["needs_info"] = _normalize_needs_info(raw["needs_info"])
        if "fix_attempts" in raw:
            values["fix_attempts"] = _normalize_fix_attempts(raw["fix_attempts"])
        if "requirement_evidence" in raw:
            requirement_evidence = _mapping(raw["requirement_evidence"], "requirement_evidence")
            for requirement_id, refs in requirement_evidence.items():
                if not isinstance(requirement_id, str):
                    raise TaskListSchemaError("requirement_evidence 的需求键必须是字符串")
                requirement_evidence[requirement_id] = _string_list(
                    refs, f"requirement_evidence[{requirement_id}]", task_id
                )
            values["requirement_evidence"] = requirement_evidence
        if "extra" in raw:
            values["extra"] = _mapping(raw["extra"], "extra")

        unknown_fields = {
            key: copy.deepcopy(value)
            for key, value in raw.items()
            if key not in _TASK_FIELD_NAMES
        }
        extra = values.get("extra", {})
        existing_unknown = extra.get("unknown_fields", {})
        if existing_unknown is None:
            existing_unknown = {}
        if not isinstance(existing_unknown, dict):
            raise TaskListSchemaError(f"任务 {task_id} 的 extra.unknown_fields 必须是对象")
        merged_unknown = copy.deepcopy(existing_unknown)
        for key, value in unknown_fields.items():
            if key in merged_unknown and merged_unknown[key] != value:
                raise TaskListSchemaError(
                    f"任务 {task_id} 的未知字段 {key!r} 在 extra 与顶层存在冲突值"
                )
            merged_unknown[key] = value
        if merged_unknown:
            extra["unknown_fields"] = merged_unknown
        values["extra"] = extra

        values["task_id"] = task_id
        values["schema_version"] = TASKLIST_SCHEMA_VERSION
        dependency_fields_differ = list(values.get("depends_on", [])) != list(
            values.get("blocked_by", [])
        )
        task = cls(**values)

        if dependency_fields_differ:
            task._dependency_fields_normalized = True
        union = _ordered_union(task.depends_on, task.blocked_by)
        task.depends_on = list(union)
        task.blocked_by = list(union)
        task._source_schema_version = effective_version
        task._sequence_explicit = "sequence" in raw
        return task

    def is_ready(
        self,
        all_tasks: Dict[str, "TaskItem"],
        require_evidence: bool = False,
    ) -> bool:
        """
        旧接口默认只要求前置 completed，以兼容无证据的 v1 历史任务。

        require_evidence=True 是新领取路径的严格口径：completed 前置还必须有
        evidence_refs 或明确的用户批准 N/A。依赖取 depends_on ∪ blocked_by。
        """

        if self.status != TaskStatus.PENDING:
            return False
        if self.attempts >= self.max_attempts:
            return False
        if any(_question_unanswered(item) for item in self.needs_info):
            return False

        for dependency_id in _dependency_ids(self):
            dependency = all_tasks.get(dependency_id)
            if dependency is None or dependency.status != TaskStatus.COMPLETED:
                return False
            if require_evidence and not _completion_evidence_valid(dependency):
                return False
        return True


@dataclass
class TaskList:
    """完整任务清单及其 CAS revision、run/goal 基线和扩展元数据。"""

    tasklist_id: str = ""
    name: str = ""
    description: str = ""
    tasks: List[TaskItem] = field(default_factory=list)
    status: str = "active"
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())
    created_by: str = ""
    total_hours: float = 0.0
    completed_hours: float = 0.0

    schema_version: int = TASKLIST_SCHEMA_VERSION
    revision: int = 0
    goal_id: str = ""
    base_sha: str = ""
    run_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for item_field in fields(self):
            name = item_field.name
            value = getattr(self, name)
            if name == "tasks":
                value = [task.to_dict() for task in value]
            result[name] = value

        unknown = self.metadata.get("unknown_fields", {}) if isinstance(self.metadata, dict) else {}
        if not isinstance(unknown, dict):
            raise TaskListSchemaError("metadata.unknown_fields 必须是对象")
        for key, value in unknown.items():
            if key in result:
                raise TaskListSchemaError(f"清单未知字段 {key!r} 与受保护字段冲突")
            result[key] = value
        return result

    @classmethod
    def from_dict(cls, data: Any) -> "TaskList":
        """
        加载旧 tasklist dict、单 task dict 或顶层 task 数组。

        容器级缺省版本视为 1；item 缺省版本继承容器。重复 ID 直接报错，绝不通过
        去重或丢弃任务“修复”坏文件。
        """

        if isinstance(data, TaskList):
            return copy.deepcopy(data)
        if isinstance(data, TaskItem):
            data = data.to_dict()
        if isinstance(data, list):
            data = {"name": "导入任务清单", "tasks": copy.deepcopy(data)}
        elif isinstance(data, dict) and "tasks" not in data and "task_id" in data:
            # 兼容单个 TaskItem 作为顶层 JSON 的旧来源格式。
            item_data = copy.deepcopy(data)
            data = {
                "name": _string(item_data.get("title", "单个任务")),
                "tasks": [item_data],
            }
            if "schema_version" in item_data:
                data["schema_version"] = item_data["schema_version"]
        if not isinstance(data, dict):
            raise TaskListSchemaError("任务清单 JSON 必须是对象、任务对象或任务数组")

        raw = copy.deepcopy(data)
        list_version = _schema_version(raw, "TaskList")
        tasks_raw = raw.get("tasks", [])
        if not isinstance(tasks_raw, list):
            raise TaskListSchemaError("TaskList.tasks 必须是数组")

        values: Dict[str, Any] = {}
        for name in (
            "tasklist_id",
            "name",
            "description",
            "status",
            "created_at",
            "updated_at",
            "created_by",
            "goal_id",
            "base_sha",
            "run_id",
        ):
            if name in raw:
                values[name] = _string(raw[name])
        for name in ("total_hours", "completed_hours"):
            if name in raw:
                values[name] = _number(raw[name], name)
        if "revision" in raw:
            values["revision"] = _integer(raw["revision"], "TaskList.revision", default=0)
        if "metadata" in raw:
            values["metadata"] = _mapping(raw["metadata"], "TaskList.metadata")

        tasks = [
            TaskItem.from_dict(item, list_schema_version=list_version, index=index)
            for index, item in enumerate(tasks_raw)
        ]
        seen = set()
        duplicates = set()
        for task in tasks:
            if task.task_id in seen:
                duplicates.add(task.task_id)
            seen.add(task.task_id)
        if duplicates:
            raise TaskListDependencyError(
                "任务清单存在重复 task_id: " + ", ".join(sorted(duplicates)),
                duplicate_ids=sorted(duplicates),
            )
        values["tasks"] = tasks

        metadata = values.get("metadata", {})
        existing_unknown = metadata.get("unknown_fields", {})
        if existing_unknown is None:
            existing_unknown = {}
        if not isinstance(existing_unknown, dict):
            raise TaskListSchemaError("TaskList.metadata.unknown_fields 必须是对象")
        unknown_fields = {
            key: copy.deepcopy(value)
            for key, value in raw.items()
            if key not in _TASK_LIST_FIELDS
        }
        for key, value in unknown_fields.items():
            if key in existing_unknown and existing_unknown[key] != value:
                raise TaskListSchemaError(f"清单未知字段 {key!r} 在 metadata 与顶层冲突")
            existing_unknown[key] = value
        if existing_unknown:
            metadata["unknown_fields"] = existing_unknown
        if list_version == 1:
            # 只记录迁移来源，不补造 run、evidence、lease 或完成状态。
            metadata.setdefault("migrated_from_schema_version", 1)
        normalized_ids = [
            task.task_id
            for task in tasks
            if getattr(task, "_dependency_fields_normalized", False)
        ]
        if normalized_ids:
            metadata["dependency_fields_normalized"] = True
            metadata["dependency_normalized_task_ids"] = normalized_ids
        values["metadata"] = metadata
        values["schema_version"] = TASKLIST_SCHEMA_VERSION

        tasklist = cls(**values)
        tasklist._source_schema_version = list_version
        return tasklist

    def get_progress(self) -> float:
        """返回完成百分比 0~100；取消任务仍计入总任务数。"""

        if not self.tasks:
            return 0.0
        completed = sum(1 for task in self.tasks if task.status == TaskStatus.COMPLETED)
        return completed / len(self.tasks) * 100.0

    def get_ready_tasks(self, require_evidence: bool = False) -> List[TaskItem]:
        """返回稳定排序的 ready 派生集合；旧调用默认不强制前置证据。"""

        all_tasks = {task.task_id: task for task in self.tasks}
        ready = [
            task
            for task in self.tasks
            if task.is_ready(all_tasks, require_evidence=require_evidence)
        ]
        ready.sort(key=_task_sort_key)
        return ready

    def validate_dependencies(self) -> bool:
        _validate_dependency_tasks(self.tasks)
        return True


_TASK_LIST_FIELDS = {item_field.name for item_field in fields(TaskList)}
_TASK_FIELD_NAMES = {item_field.name for item_field in fields(TaskItem)}


class ClaimResult(NamedTuple):
    """同时支持四元组解包与具名访问的领取结果。"""

    task: TaskItem
    attempt_id: str
    lease_token: str
    revision: int

    @property
    def task_id(self) -> str:
        return self.task.task_id


class ImportResult(list):
    """导入任务列表，额外携带清单对象以便调用方立即读取 revision。"""

    def __init__(self, tasks: List[TaskItem], tasklist: TaskList):
        super().__init__(tasks)
        self.tasks = tasks
        self.tasklist = tasklist
        self.tasklist_id = tasklist.tasklist_id

    @property
    def revision(self) -> int:
        # ImportResult 在 mutator 内创建，随后 transact 才递增清单 revision；
        # 动态属性保证调用方读到的是已提交版本而不是事务前快照。
        return self.tasklist.revision

    @revision.setter
    def revision(self, value: int) -> None:
        self.tasklist.revision = value


class FrontierSnapshot(dict):
    """字典形式的 frontier 快照，同时允许 snapshot.ready 形式访问。"""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _task_sort_key(task: TaskItem) -> Tuple[int, int, str, str]:
    priority = task.priority
    priority_value = priority.value if isinstance(priority, TaskPriority) else 99
    return (
        priority_value,
        int(task.sequence or 0),
        task.created_at or "",
        task.task_id,
    )


def _question_unanswered(question: Dict[str, Any]) -> bool:
    if not isinstance(question, dict):
        return False
    if question.get("blocking") is False:
        return False
    answer = question.get("answer")
    return not isinstance(answer, str) or not answer.strip()


def _has_approved_na(reason: str) -> bool:
    """只接受同时包含用户批准语义与 N/A/不适用语义的完成原因。"""

    if not isinstance(reason, str):
        return False
    text = reason.strip().lower()
    if not text:
        return False

    # 先排除明确否定/未授权表述，避免“用户未批准 N/A”被正向正则误判。
    negative_patterns = (
        r"用户(?:尚未|仍未|未|没有|拒绝|不予|不同意|不批准|不确认)",
        r"(?:尚未|仍未|未|没有|拒绝|未经)(?:获得|得到)?用户"
        r"(?:的)?(?:明确)?(?:批准|同意|确认)",
        r"without\s+(?:explicit\s+)?user\s+(?:approval|confirmation)",
        r"not\s+(?:yet\s+)?approved\s+by\s+(?:the\s+)?user",
        r"user\s+(?:has\s+not|hasn't|did\s+not|didn't)\s+"
        r"(?:approved|confirmed)",
    )
    if any(re.search(pattern, text) for pattern in negative_patterns):
        return False

    has_na = (
        "n/a" in text
        or "not applicable" in text
        or "不适用" in text
        or "无需执行" in text
    )
    has_user_approval = bool(
        re.search(r"用户(?:已经|已)?(?:明确)?(?:批准|同意|确认)", reason)
        or re.search(r"已(?:经)?获得用户(?:的)?(?:明确)?批准", reason)
        or re.search(r"用户(?:明确)?(?:同意|确认)", reason)
        or re.search(r"user\s+(?:has\s+)?(?:approved|confirmed)", text)
        or re.search(r"approved\s+by\s+(?:the\s+)?user", text)
    )
    return has_na and has_user_approval


def _evidence_id_valid(ref: Any) -> bool:
    return isinstance(ref, str) and bool(EVIDENCE_ID_RE.fullmatch(ref.strip()))


def _record_field(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, dict):
        return record.get(name, default)
    return getattr(record, name, default)


def _record_to_dict(record: Any) -> Dict[str, Any]:
    if isinstance(record, dict):
        return copy.deepcopy(record)
    if hasattr(record, "to_dict"):
        return copy.deepcopy(record.to_dict())
    raise TaskTransitionError(
        f"evidence record 必须是 dict 或带 to_dict 的对象，实际为 {type(record).__name__}"
    )


def _evidence_record_map(registry: Any) -> Dict[str, Any]:
    """把 mapping/sequence/EvidenceStore/零参 loader 统一成 ID -> record。"""

    if registry is None:
        return {}
    if hasattr(registry, "list_records") and callable(registry.list_records):
        records = registry.list_records()
    elif callable(registry):
        records = registry()
    elif isinstance(registry, dict):
        # 既支持 {ev-1: record}，也支持单条 record 字典。
        if "evidence_id" in registry:
            records = [registry]
        else:
            records = list(registry.values())
    else:
        records = registry

    if isinstance(records, dict):
        if "evidence_id" in records:
            records = [records]
        else:
            records = list(records.values())
    result: Dict[str, Any] = {}
    for record in records or []:
        evidence_id = _record_field(record, "evidence_id", "")
        if not _evidence_id_valid(evidence_id):
            raise TaskTransitionError(f"registry 含非法 evidence_id: {evidence_id!r}")
        result[evidence_id] = record
    return result


def _validate_explicit_evidence_records(
    task: TaskItem,
    refs: Sequence[str],
    records: Any,
    attempt_id: Optional[str],
    run_id: str,
    lease_token: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    校验调用方显式提供的证据记录。

    这是 task manager 的结构/身份基线；EvidenceStore 注入的 verifier 还会
    从真实存储重读记录、检查输出和测试统计，避免调用方伪造记录对象。
    """

    for ref in refs:
        if not _evidence_id_valid(ref):
            raise TaskTransitionError(
                f"非法 evidence_ref={ref!r}；真实证据 ID 必须匹配 ev-\\d{{6,}}",
                error_code="invalid_evidence_id",
            )
    if records is None:
        raise TaskTransitionError(
            "严格完成必须显式提供 evidence_records 或 evidence_verifier，"
            "不能只传 evidence_refs 字符串",
            error_code="completion_evidence_required",
        )
    record_list = records if isinstance(records, (list, tuple)) else [records]
    if not record_list:
        raise TaskTransitionError("evidence_records 不能为空")
    normalized = [_record_to_dict(record) for record in record_list]
    by_id = {str(record.get("evidence_id", "")): record for record in normalized}
    expected_attempt = attempt_id or task.attempt_id
    expected_run = run_id or task.run_id
    selected: List[Dict[str, Any]] = []

    for ref in refs:
        record = by_id.get(ref)
        if record is None:
            raise TaskTransitionError(
                f"evidence_records 未覆盖 evidence_ref={ref}，拒绝凭字符串完成",
                error_code="evidence_record_missing",
            )
        if expected_run and record.get("run_id") != expected_run:
            raise TaskTransitionError(f"证据 {ref} run_id 与当前 run 不一致")
        if record.get("task_id") != task.task_id:
            raise TaskTransitionError(f"证据 {ref} 不属于任务 {task.task_id}")
        if expected_attempt and record.get("attempt_id") != expected_attempt:
            raise TaskTransitionError(
                f"证据 {ref} attempt_id 不属于当前 attempt {expected_attempt}"
            )
        if record.get("status") != "passed":
            raise TaskTransitionError(f"证据 {ref} 状态不是 passed")
        record_token = record.get("lease_token") or ""
        if lease_token and record_token and not hmac.compare_digest(record_token, lease_token):
            raise TaskLeaseLostError(f"证据 {ref} 的 lease_token 与当前持有者不一致")
        selected.append(record)

    test_records = [record for record in selected if record.get("kind") == "test"]
    valid_test = False
    for record in test_records:
        metadata = record.get("metadata") or {}
        if not isinstance(metadata, dict):
            continue
        returncode = record.get("returncode")
        total = metadata.get("total")
        passed = metadata.get("passed")
        failed = metadata.get("failed")
        if (
            returncode == 0
            and isinstance(total, int)
            and not isinstance(total, bool)
            and total > 0
            and isinstance(passed, int)
            and not isinstance(passed, bool)
            and passed > 0
            and failed == 0
        ):
            valid_test = True
            break

    approved_na = _has_approved_na(task.completion_reason)
    if not valid_test and not approved_na:
        raise TaskTransitionError(
            "完成证据必须至少包含一条本 attempt 的 test passed 记录："
            "returncode=0、failed=0、total>0、passed>0；"
            "无测试/无需代码变更时必须提供用户明确批准的 N/A 原因",
            error_code="test_evidence_required",
        )
    if not valid_test:
        approval_records = [
            record
            for record in selected
            if str(record.get("kind", "")).startswith("review")
            or record.get("kind") in ("approval", "user-approval")
        ]
        approval_confirmed = any(
            (record.get("metadata") or {}).get("user_approved") is True
            or bool((record.get("metadata") or {}).get("approval_ref"))
            for record in approval_records
        )
        if not approval_records or not approval_confirmed:
            raise TaskTransitionError(
                "N/A 完成还必须提供 review/approval 记录，且 metadata 含 "
                "user_approved=true 或 approval_ref",
                error_code="na_approval_evidence_required",
            )
    return selected


def _completion_evidence_valid(
    task: TaskItem,
    expected_run_id: str = "",
    records: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    严格依赖解锁检查：ev-ID、同 run，以及可选 registry 中的真实记录。

    没有 registry 时，只接受本任务严格完成时写入的 completion_evidence_run_id
    与当前 run 一致；旧 v1 的任意字符串/历史 completed 均不满足。
    """

    refs = task.evidence_refs or []
    # 普通通过与 N/A 都不能只凭自然语言或路径字符串解锁；至少必须是
    # 真实 EvidenceStore 生成的 ev-ID。
    if not refs or not all(_evidence_id_valid(ref) for ref in refs):
        return False

    if records is not None:
        for ref in refs:
            record = records.get(ref)
            if record is None:
                return False
            if _record_field(record, "run_id", "") != expected_run_id:
                return False
            if _record_field(record, "task_id", "") != task.task_id:
                return False
            if _record_field(record, "attempt_id", "") != task.attempt_id:
                return False
            if _record_field(record, "status", "") != "passed":
                return False
        return True

    evidence_run = str(task.extra.get("completion_evidence_run_id", ""))
    if expected_run_id:
        return evidence_run == expected_run_id
    # 仅查询场景没有当前 run 时，至少要求该绑定由严格完成写入。
    return bool(evidence_run)


def _validate_dependency_tasks(tasks: Iterable[TaskItem]) -> Dict[str, TaskItem]:
    """
    校验重复 ID、缺失依赖、自依赖和环。

    合法时返回 task_id -> TaskItem；非法时抛出带 missing_ids/path 的明确异常，
    环路径格式为 A -> B -> C -> A。
    """

    task_list = list(tasks)
    by_id: Dict[str, TaskItem] = {}
    duplicates = set()
    for task in task_list:
        if task.task_id in by_id:
            duplicates.add(task.task_id)
        by_id[task.task_id] = task
    if duplicates:
        raise TaskListDependencyError(
            "任务清单存在重复 task_id: " + ", ".join(sorted(duplicates)),
            duplicate_ids=sorted(duplicates),
        )

    missing: Dict[str, List[str]] = {}
    for task in task_list:
        for dependency_id in _dependency_ids(task):
            if not dependency_id:
                raise TaskListDependencyError(
                    f"任务 {task.task_id} 含空依赖 ID，不能忽略该无效边"
                )
            if dependency_id == task.task_id:
                raise TaskListDependencyError(
                    f"任务 {task.task_id} 存在自依赖: {task.task_id} -> {task.task_id}",
                    path=[task.task_id, task.task_id],
                )
            if dependency_id not in by_id:
                missing.setdefault(task.task_id, []).append(dependency_id)
    if missing:
        details = "; ".join(
            f"{task_id} -> {', '.join(dep_ids)}" for task_id, dep_ids in missing.items()
        )
        missing_ids = sorted({dep for deps in missing.values() for dep in deps})
        raise TaskListDependencyError(
            f"任务清单存在缺失依赖: {details}", missing_ids=missing_ids
        )

    # DFS 三色标记：0 未访问、1 在当前递归栈、2 已完成。
    colors = {task.task_id: 0 for task in task_list}
    stack: List[str] = []

    def visit(task_id: str) -> None:
        colors[task_id] = 1
        stack.append(task_id)
        for dependency_id in _dependency_ids(by_id[task_id]):
            color = colors[dependency_id]
            if color == 0:
                visit(dependency_id)
            elif color == 1:
                start = stack.index(dependency_id)
                cycle = stack[start:] + [dependency_id]
                raise TaskListDependencyError(
                    "依赖环: " + " -> ".join(cycle), path=cycle
                )
        stack.pop()
        colors[task_id] = 2

    for task in task_list:
        if colors[task.task_id] == 0:
            visit(task.task_id)
    return by_id


def validate_dependencies(tasks: Iterable[TaskItem]) -> bool:
    """模块级 DAG 校验便捷入口；非法时抛出带 ID/环路径的领域异常。"""

    _validate_dependency_tasks(tasks)
    return True


def safe_tasklist_id(tasklist_id: Any) -> str:
    """校验直接用于 JSON/lock 文件名的单个 tasklist 路径组件。"""

    if not isinstance(tasklist_id, str) or not tasklist_id.strip():
        raise TaskListSchemaError(f"非法 tasklist_id: {tasklist_id!r}")
    if (
        tasklist_id in (".", "..")
        or "/" in tasklist_id
        or "\\" in tasklist_id
        or "\x00" in tasklist_id
    ):
        raise TaskListSchemaError(
            f"非法 tasklist_id（禁止路径分隔符、.. 与 NUL）: {tasklist_id!r}"
        )
    return tasklist_id


class TaskListManager:
    """负责任务清单 CRUD、原子事务、严格状态机、DAG、frontier 与租约。"""

    # 不同 manager 实例共享同一把进程内锁；跨进程互斥由 flock 完成。
    _process_locks: Dict[str, threading.RLock] = {}
    _process_locks_guard = threading.Lock()

    def __init__(self, storage_path: str = "./tasklists"):
        self.storage_path = Path(storage_path)
        self.tasklists_dir = self.storage_path / "lists"
        self.last_load_error: Optional[Exception] = None
        self._held_lock_fds: Dict[str, Tuple[int, Path]] = {}
        self._ensure_directories()

    def _ensure_directories(self) -> None:
        self.tasklists_dir.mkdir(parents=True, exist_ok=True)

    def _path_inside_tasklists(self, filename: str) -> Path:
        base = self.tasklists_dir.resolve()
        candidate = (base / filename).resolve()
        try:
            candidate.relative_to(base)
        except ValueError as exc:
            raise TaskListSchemaError(f"任务清单路径逃逸存储目录: {filename!r}") from exc
        return candidate

    def _get_tasklist_path(self, tasklist_id: str) -> Path:
        safe_id = safe_tasklist_id(tasklist_id)
        return self._path_inside_tasklists(f"{safe_id}.json")

    def _get_lock_path(self, tasklist_id: str) -> Path:
        safe_id = safe_tasklist_id(tasklist_id)
        return self._path_inside_tasklists(f"{safe_id}.lock")

    def _process_lock(self, tasklist_id: str) -> threading.RLock:
        key = str(self._get_lock_path(tasklist_id).resolve())
        with self._process_locks_guard:
            lock = self._process_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._process_locks[key] = lock
            return lock

    # ------------------------------------------------------------------
    # JSON 加载、迁移与原子写入
    # ------------------------------------------------------------------

    def load_tasklist_checked(self, tasklist_id: str) -> TaskList:
        """严格加载入口：文件不存在抛 FileNotFoundError，坏 JSON/版本抛领域异常。"""

        path = self._get_tasklist_path(tasklist_id)
        if not path.exists():
            raise FileNotFoundError(f"任务清单不存在: {tasklist_id} ({path})")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except json.JSONDecodeError as exc:
            raise TaskListSchemaError(
                f"任务清单 {tasklist_id} JSON 损坏: {path}: {exc}"
            ) from exc

        tasklist = TaskList.from_dict(data)
        if not tasklist.tasklist_id:
            tasklist.tasklist_id = tasklist_id
        if tasklist.tasklist_id != tasklist_id:
            raise TaskListSchemaError(
                f"清单内部 tasklist_id={tasklist.tasklist_id!r} 与文件名 "
                f"{tasklist_id!r} 不一致，拒绝写到错误路径"
            )
        return tasklist

    def load_tasklist(self, tasklist_id: str) -> Optional[TaskList]:
        """旧接口：普通加载失败打印原因并返回 None；非法路径组件直接抛出。"""

        # 路径穿越属于调用方合同错误，不能被旧 None 语义隐藏。
        safe_tasklist_id(tasklist_id)
        try:
            path = self._get_tasklist_path(tasklist_id)
            if not path.exists():
                self.last_load_error = FileNotFoundError(f"任务清单不存在: {tasklist_id}")
                return None
            loaded = self.load_tasklist_checked(tasklist_id)
            self.last_load_error = None
            return loaded
        except Exception as exc:
            self.last_load_error = exc
            print(f"❌ 加载任务清单失败 [{tasklist_id}]: {type(exc).__name__}: {exc}")
            return None

    def _serialize(self, tasklist: TaskList) -> bytes:
        try:
            text = json.dumps(
                tasklist.to_dict(),
                ensure_ascii=False,
                indent=2,
                sort_keys=False,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise TaskListSchemaError(
                f"任务清单 {tasklist.tasklist_id} 含不可 JSON 序列化的值: {exc}"
            ) from exc
        return (text + "\n").encode("utf-8")

    def _atomic_write(self, tasklist: TaskList, path: Path) -> None:
        """
        同目录唯一临时文件写入后 fsync，再 os.replace 原子替换。

        写入前先完成 JSON 序列化，因此 extra 中不可序列化的值不会留下半截文件。
        """

        tasklist.schema_version = TASKLIST_SCHEMA_VERSION
        payload = self._serialize(tasklist)

        source_version = getattr(tasklist, "_source_schema_version", None)
        if source_version == 1 and path.exists():
            backup_path = path.with_name(path.name + ".v1.bak")
            if not backup_path.exists():
                try:
                    # 备份失败只警告，不阻塞主迁移；主文件尚未被替换。
                    shutil.copyfile(path, backup_path)
                except OSError as exc:
                    print(f"⚠️ 保留 v1 备份失败，继续原子写入: {backup_path}: {exc}")

        temp_path = path.with_name(
            f".{path.stem}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        fd: Optional[int] = None
        try:
            fd = os.open(str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = None
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(temp_path), str(path))

            # 目录 fsync 让 rename 元数据尽快落盘；部分平台不支持时仅警告。
            try:
                directory_fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError as exc:
                print(f"⚠️ 任务清单目录 fsync 不受支持或失败: {path.parent}: {exc}")

            tasklist._source_schema_version = None
        finally:
            if fd is not None:
                os.close(fd)
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except OSError:
                # 清理临时文件失败不应覆盖主写入结果；唯一文件名不会影响其他 worker。
                pass

    # ------------------------------------------------------------------
    # 跨进程锁与事务
    # ------------------------------------------------------------------

    def _read_lock_info(self, lock_path: Path) -> Optional[Dict[str, Any]]:
        """读取最近持有者诊断信息；损坏内容不影响 flock 的安全释放。"""

        try:
            with open(lock_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _platform_lock_supported() -> bool:
        if fcntl is None or not hasattr(fcntl, "flock"):
            raise TaskListConflictError(
                "当前平台没有 fcntl.flock；为避免不安全的锁回收，"
                "任务清单跨进程写操作已禁用（Windows 需另行实现 msvcrt）",
                error_code="lock_platform_unsupported",
            )
        return True

    def _write_lock_owner(self, fd: int, token: str, run_id: str) -> None:
        """在已持有的 flock 内写入 token/pid 审计信息。"""

        payload = {
            "token": token,
            "pid": os.getpid(),
            "created_at": _utc_now_iso(),
            "run_id": run_id,
            "lock_kind": "fcntl.flock",
        }
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        os.write(fd, data)
        os.fsync(fd)

    def _acquire_file_lock(
        self,
        tasklist_id: str,
        timeout_sec: float,
        run_id: str = "",
    ) -> str:
        """
        在稳定 <id>.lock 文件上获取排他 flock。

        锁文件创建后永不因正常释放或“陈旧 PID”而 unlink/rename。等待中的
        进程各自打开同一 inode；内核负责进程退出时释放，因此不存在删除
        他人新锁或 quarantine 竞态。token 仅用于审计和实例内释放核对。
        """

        self._platform_lock_supported()
        lock_path = self._get_lock_path(tasklist_id)
        try:
            timeout = float(timeout_sec)
        except (TypeError, ValueError) as exc:
            raise ValueError("timeout_sec 必须是数字") from exc
        if timeout < 0:
            raise ValueError("timeout_sec 不能为负数")
        deadline = time.monotonic() + timeout
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        token = str(uuid.uuid4())

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    os.close(fd)
                    raise TaskListConflictError(
                        f"等待任务清单 flock 超时: {tasklist_id} ({lock_path})",
                        error_code="lock_timeout",
                        lock_path=str(lock_path),
                    )
                time.sleep(min(LOCK_POLL_INTERVAL_SECONDS, remaining))
            except OSError as exc:
                os.close(fd)
                raise TaskListConflictError(
                    f"获取任务清单 flock 失败: {lock_path}: {exc}",
                    error_code="lock_error",
                    lock_path=str(lock_path),
                ) from exc

        try:
            self._write_lock_owner(fd, token, run_id)
        except Exception:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
            raise
        self._held_lock_fds[token] = (fd, lock_path)
        return token

    def _release_file_lock(self, tasklist_id: str, token: str) -> None:
        """只释放本 token 对应的已打开 fd，绝不删除或重命名锁文件。"""

        held = self._held_lock_fds.pop(token, None)
        if held is None:
            raise TaskListConflictError(
                f"没有可释放的本实例锁 token: {tasklist_id}",
                error_code="lock_token_mismatch",
            )
        fd, lock_path = held
        expected_path = self._get_lock_path(tasklist_id)
        if lock_path != expected_path:
            self._held_lock_fds[token] = held
            raise TaskListConflictError(
                f"锁 token 与 tasklist 不匹配: {tasklist_id}",
                error_code="lock_token_mismatch",
            )
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @contextmanager
    def _locked(self, tasklist_id: str, timeout_sec: float = 10.0, run_id: str = ""):
        process_lock = self._process_lock(tasklist_id)
        acquired = process_lock.acquire(timeout=timeout_sec)
        if not acquired:
            raise TaskListConflictError(
                f"等待进程内任务清单锁超时: {tasklist_id}",
                error_code="lock_timeout",
            )
        token = None
        try:
            token = self._acquire_file_lock(tasklist_id, timeout_sec, run_id=run_id)
            yield token
        finally:
            try:
                if token is not None:
                    self._release_file_lock(tasklist_id, token)
            finally:
                process_lock.release()

    @staticmethod
    def _task_content_signature(task: TaskItem) -> str:
        data = task.to_dict()
        data.pop("revision", None)
        return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)

    def _bump_changed_task_revisions(
        self,
        current: TaskList,
        before: Dict[str, str],
    ) -> None:
        for task in current.tasks:
            old_signature = before.get(task.task_id)
            if old_signature is None or old_signature != self._task_content_signature(task):
                task.revision = int(task.revision or 0) + 1

    def transact(
        self,
        tasklist_id: str,
        mutator,
        expected_revision: Optional[int] = None,
        timeout_sec: float = 10.0,
        run_id: str = "",
    ):
        """
        在文件锁内重新加载、比较 list revision、执行 mutator 并原子写回。

        mutator 直接修改传入的 TaskList；返回值原样返回。每次成功写回 list
        revision +1，内容发生变化的 task 其 item revision +1。预期版本不符时
        不执行 mutator、不写文件。
        """

        with self._locked(tasklist_id, timeout_sec=timeout_sec, run_id=run_id):
            current = self.load_tasklist_checked(tasklist_id)
            if expected_revision is not None and current.revision != expected_revision:
                raise TaskListConflictError(
                    f"任务清单 revision 冲突: expected={expected_revision}, "
                    f"actual={current.revision}, tasklist_id={tasklist_id}",
                    error_code="revision_conflict",
                    expected_revision=expected_revision,
                    actual_revision=current.revision,
                )

            before = {
                task.task_id: self._task_content_signature(task)
                for task in current.tasks
            }
            result = mutator(current)

            # 防止一次事务意外制造重复 ID；依赖环由 claim/import 等专门入口校验。
            ids = [task.task_id for task in current.tasks]
            if len(ids) != len(set(ids)):
                duplicates = sorted({task_id for task_id in ids if ids.count(task_id) > 1})
                raise TaskListDependencyError(
                    "事务产生重复 task_id: " + ", ".join(duplicates),
                    duplicate_ids=duplicates,
                )

            self._bump_changed_task_revisions(current, before)
            current.revision += 1
            current.updated_at = _utc_now_iso()
            self._atomic_write(current, self._get_tasklist_path(tasklist_id))
            return result

    def save_tasklist(self, tasklist: TaskList) -> bool:
        """
        旧保存 API 的兼容布尔返回形式。

        对已存在清单执行 revision CAS，避免旧调用方把其他进程的新更新整体覆盖；
        首次创建仍写 revision=0。失败原因会打印并返回 False。
        """

        path = self._get_tasklist_path(tasklist.tasklist_id)
        old_revision = tasklist.revision
        old_updated_at = tasklist.updated_at
        old_task_revisions = {task.task_id: task.revision for task in tasklist.tasks}
        try:
            with self._locked(tasklist.tasklist_id):
                if path.exists():
                    current = self.load_tasklist_checked(tasklist.tasklist_id)
                    if current.revision != tasklist.revision:
                        raise TaskListConflictError(
                            f"保存被拒绝：对象 revision={tasklist.revision}，"
                            f"磁盘 revision={current.revision}，请重新加载后修改",
                            error_code="revision_conflict",
                        )
                    before = {
                        task.task_id: self._task_content_signature(task)
                        for task in current.tasks
                    }
                    self._bump_changed_task_revisions(tasklist, before)
                    tasklist.revision = current.revision + 1
                else:
                    tasklist.revision = 0

                tasklist.updated_at = _utc_now_iso()
                self._atomic_write(tasklist, path)

            print(f"💾 任务清单已保存: {tasklist.name} ({len(tasklist.tasks)} 个任务)")
            return True
        except TaskListSchemaError:
            # 非法 tasklist_id/不可序列化数据等合同错误必须可被调用方发现，
            # 不能用旧 save 的 False 语义伪装成普通 IO 失败。
            tasklist.revision = old_revision
            tasklist.updated_at = old_updated_at
            for task in tasklist.tasks:
                if task.task_id in old_task_revisions:
                    task.revision = old_task_revisions[task.task_id]
            raise
        except Exception as exc:
            tasklist.revision = old_revision
            tasklist.updated_at = old_updated_at
            for task in tasklist.tasks:
                if task.task_id in old_task_revisions:
                    task.revision = old_task_revisions[task.task_id]
            print(f"❌ 保存任务清单失败: {type(exc).__name__}: {exc}")
            return False

    # ------------------------------------------------------------------
    # 创建、删除、添加与旧状态 API
    # ------------------------------------------------------------------

    def create_tasklist(
        self,
        name: str,
        description: str = "",
        created_by: str = "",
        goal_id: str = "",
        base_sha: str = "",
        run_id: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> TaskList:
        tasklist = TaskList(
            tasklist_id=f"tl_{uuid.uuid4().hex[:12]}",
            name=name,
            description=description,
            created_by=created_by,
            goal_id=goal_id,
            base_sha=base_sha,
            run_id=run_id,
            metadata=metadata or {},
        )
        self.save_tasklist(tasklist)
        return tasklist

    def delete_tasklist(self, tasklist_id: str) -> bool:
        # 路径安全异常不能被旧的“删除失败返回 False”吞掉。
        path = self._get_tasklist_path(tasklist_id)
        try:
            if path.exists():
                path.unlink()
                print(f"🗑️ 任务清单已删除: {tasklist_id}")
                return True
            return False
        except Exception as exc:
            print(f"❌ 删除任务清单失败: {exc}")
            return False

    def add_task(
        self,
        tasklist_id: str,
        title: str,
        description: str = "",
        priority: TaskPriority = TaskPriority.MEDIUM,
        assigned_agent: str = "",
        depends_on: List[str] = None,
        estimated_hours: float = 0.0,
        tags: List[str] = None,
        category: str = "",
        blocked_by: List[str] = None,
        sequence: Optional[int] = None,
        requirement_ids: List[str] = None,
        run_id: str = "",
        goal_id: str = "",
        allowed_paths: List[str] = None,
    ) -> Optional[TaskItem]:
        """原子追加任务；若依赖校验失败，整个添加事务不写盘。"""

        def mutate(current: TaskList) -> TaskItem:
            next_sequence = len(current.tasks) if sequence is None else sequence
            task = TaskItem(
                task_id=f"task_{uuid.uuid4().hex[:12]}",
                title=title,
                description=description,
                priority=priority,
                assigned_agent=assigned_agent,
                depends_on=list(depends_on or []),
                blocked_by=list(blocked_by or []),
                estimated_hours=estimated_hours,
                tags=list(tags or []),
                category=category,
                sequence=next_sequence,
                requirement_ids=list(requirement_ids or []),
                run_id=run_id or current.run_id,
                goal_id=goal_id or current.goal_id,
                allowed_paths=list(allowed_paths or []),
            )
            union = _ordered_union(task.depends_on, task.blocked_by)
            task.depends_on = union
            task.blocked_by = list(union)
            current.tasks.append(task)
            _validate_dependency_tasks(current.tasks)
            current.total_hours = float(current.total_hours or 0.0) + float(estimated_hours)
            return task

        try:
            return self.transact(tasklist_id, mutate)
        except FileNotFoundError:
            # 旧 add_task 对不存在清单返回 None；依赖错误等新合同异常不吞掉。
            return None

    @staticmethod
    def _find_task(current: TaskList, task_id: str) -> TaskItem:
        for task in current.tasks:
            if task.task_id == task_id:
                return task
        raise TaskNotFoundError(f"任务不存在: {task_id}")

    def update_task_status(
        self,
        tasklist_id: str,
        task_id: str,
        status: TaskStatus,
        expected_revision: Optional[int] = None,
        lease_token: Optional[str] = None,
    ) -> bool:
        """
        旧 API：直接设置状态，保留 pending -> completed 等历史调用行为。

        若调用方主动传入 lease_token，则仍执行 fencing 校验；新代码不应使用此
        入口绕过严格状态机或 completion evidence。
        """

        target_status = _normalize_status(status, task_id, allow_v2=True)

        def mutate(current: TaskList) -> bool:
            task = self._find_task(current, task_id)
            # 已有当前 lease 时，即使旧调用方传入 None 也不能绕过 fencing；
            # 从未签发 lease 的历史任务仍可沿用直接设置状态的兼容行为。
            if lease_token is not None or task.claim_token:
                self._validate_lease(task, lease_token, allow_completed=True)
            old_status = task.status
            now = _utc_now_iso()
            task.status = target_status
            if target_status == TaskStatus.IN_PROGRESS and not task.started_at:
                task.started_at = now
            if target_status == TaskStatus.COMPLETED:
                if not task.completed_at:
                    task.completed_at = now
                    # completed_at 已存在表示历史上累计过，重新打开后再完成不重复加。
                    if old_status != TaskStatus.COMPLETED:
                        current.completed_hours = float(current.completed_hours or 0.0) + float(
                            task.estimated_hours or 0.0
                        )
            print(f"📝 任务状态更新: {task.title} ({old_status.value} → {target_status.value})")
            return True

        try:
            return bool(
                self.transact(
                    tasklist_id,
                    mutate,
                    expected_revision=expected_revision,
                )
            )
        except (TaskNotFoundError, FileNotFoundError):
            return False

    # ------------------------------------------------------------------
    # 严格状态迁移、证据与等待信息
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_expected_task_revision(
        task: TaskItem,
        expected_task_revision: Optional[int],
    ) -> None:
        if expected_task_revision is not None and task.revision != expected_task_revision:
            raise TaskTransitionError(
                f"任务 revision 冲突: task_id={task.task_id}, "
                f"expected={expected_task_revision}, actual={task.revision}",
                error_code="task_revision_conflict",
            )

    @staticmethod
    def _validate_lease(
        task: TaskItem,
        lease_token: Optional[str],
        attempt_id: Optional[str] = None,
        allow_completed: bool = False,
    ) -> None:
        """校验 attempt/token/status/到期时间；过期或被抢占均视为 lease lost。"""

        current_token = task.claim_token or ""
        if attempt_id is not None and attempt_id != task.attempt_id:
            raise TaskLeaseLostError(
                f"attempt 不匹配: task={task.task_id}, expected={task.attempt_id}, "
                f"actual={attempt_id}"
            )

        if attempt_id is not None and not current_token:
            raise TaskLeaseLostError(
                f"任务 {task.task_id} 的 attempt {attempt_id} 已没有有效 lease"
            )
        if current_token:
            if not lease_token or not hmac.compare_digest(current_token, str(lease_token)):
                raise TaskLeaseLostError(
                    f"旧 lease token 被拒绝: task={task.task_id}, "
                    f"old={lease_token or '<empty>'}, current={current_token}"
                )
            if task.status != TaskStatus.IN_PROGRESS and not (
                allow_completed and task.status == TaskStatus.COMPLETED
            ):
                raise TaskLeaseLostError(
                    f"任务 {task.task_id} 当前状态 {task.status.value} 不允许该 lease 操作"
                )
            if task.leased_until and _parse_datetime(task.leased_until) <= _utc_now():
                raise TaskLeaseLostError(f"租约已过期: task={task.task_id}")
        elif lease_token:
            # 已释放/回收的任务不再有当前 token；旧 token 不能因清空而重新生效。
            raise TaskLeaseLostError(f"任务 {task.task_id} 没有有效 lease，拒绝旧 token")

    @staticmethod
    def _merge_string_list(existing: List[str], incoming: Any, field_name: str) -> List[str]:
        values = _string_list(incoming, field_name)
        return list(dict.fromkeys(list(existing or []) + values))

    def _apply_answers(self, task: TaskItem, answer: Any) -> None:
        if answer is None:
            return
        answered_texts: List[str] = []
        if isinstance(answer, str):
            for question in task.needs_info:
                question["answer"] = answer
                answered_texts.append(answer)
        elif isinstance(answer, dict):
            # 支持 {question_id: answer}；没有 question_id 时按 question 文本匹配。
            for question in task.needs_info:
                key = question.get("question_id") or question.get("question")
                if key in answer:
                    value = answer[key]
                    if not isinstance(value, str) or not value.strip():
                        raise TaskTransitionError("问题答复必须是非空字符串")
                    question["answer"] = value
                    answered_texts.append(value)
            if not answered_texts:
                raise TaskTransitionError("answer 字典没有匹配任何 needs_info 问题")
        elif isinstance(answer, list):
            if len(answer) != len(task.needs_info):
                raise TaskTransitionError("answers 列表数量必须与 needs_info 问题数量一致")
            for question, value in zip(task.needs_info, answer):
                if not isinstance(value, str) or not value.strip():
                    raise TaskTransitionError("问题答复必须是非空字符串")
                question["answer"] = value
                answered_texts.append(value)
        else:
            raise TaskTransitionError("answer/answers 必须是字符串、对象或字符串列表")

        if answered_texts:
            addition = "\n".join(f"用户答复: {text}" for text in answered_texts)
            task.notes = (task.notes + "\n" + addition).strip() if task.notes else addition

    def _apply_transition(
        self,
        current: TaskList,
        task_id: str,
        to_status: TaskStatus,
        expected_task_revision: Optional[int] = None,
        lease_token: Optional[str] = None,
        attempt_id: Optional[str] = None,
        updates: Optional[Dict[str, Any]] = None,
        evidence_verifier: Optional[EvidenceVerifier] = None,
        evidence_records: Any = None,
    ) -> TaskItem:
        task = self._find_task(current, task_id)
        updates = dict(updates or {})
        self._validate_expected_task_revision(task, expected_task_revision)

        from_status = task.status
        to_status = _normalize_status(to_status, task_id, allow_v2=True)

        # 只要请求携带 lease 凭据，或任务仍有当前 lease，就先做 fencing 校验。
        # 这样过期/被抢占 worker 的迟到请求会得到 lease_lost，而不是先撞上
        # 非法状态边；也不会借旧 token 把他人任务改成其他状态。
        if lease_token is not None or attempt_id is not None or task.claim_token:
            self._validate_lease(
                task, lease_token, attempt_id, allow_completed=True
            )

        # 重复完成在当前 evidence 有效、revision/token 有效时按幂等成功处理。
        idempotent_completion = (
            from_status == TaskStatus.COMPLETED and to_status == TaskStatus.COMPLETED
        )
        if idempotent_completion:
            self._validate_lease(task, lease_token, attempt_id, allow_completed=True)
            # 纯重复完成（没有新 refs/reason/路径等更新）直接返回已验证任务；
            # 一旦要追加证据或修改字段，仍必须重新提供 verifier，不能重放
            # 旧 completion 的信任。
            meaningful_updates = {
                key: value
                for key, value in updates.items()
                if not (key == "run_id" and value == task.run_id)
            }
            if (
                evidence_verifier is None
                and evidence_records is None
                and not meaningful_updates
                and task.extra.get("completion_evidence_run_id")
            ):
                return task
        elif to_status not in _ALLOWED_TRANSITIONS.get(from_status, set()):
            raise TaskTransitionError(
                f"非法状态迁移: task_id={task_id}, from={from_status.value}, "
                f"to={to_status.value}",
                error_code="invalid_transition",
                task_id=task_id,
                from_status=from_status.value,
                to_status=to_status.value,
            )

        answer = updates.pop("answer", None)
        if "answers" in updates:
            if answer is not None:
                raise TaskTransitionError("answer 与 answers 不能同时提供")
            answer = updates.pop("answers")
        question = updates.pop("question", None)
        waiting_reason = updates.pop("waiting_reason", None)
        approval_request = updates.pop("approval_request", None)
        approved = updates.pop("approved", None)
        approval_ref = updates.pop("approval_ref", None)
        updates.pop("expected_task_revision", None)

        if question is not None:
            new_questions = _normalize_needs_info([{"question": question, "blocking": True}])
            task.needs_info.extend(new_questions)
        for alias_value in (waiting_reason, approval_request):
            if alias_value is not None:
                task.needs_info.extend(
                    _normalize_needs_info([{"question": alias_value, "blocking": True}])
                )

        if from_status == TaskStatus.NEEDS_INFO and to_status == TaskStatus.PENDING:
            self._apply_answers(task, answer)
            unanswered = [
                item for item in task.needs_info if _question_unanswered(item)
            ]
            if unanswered:
                raise TaskTransitionError(
                    f"任务 {task_id} 仍有 {len(unanswered)} 个阻塞问题未回答，不能回到 pending"
                )
        elif answer is not None:
            self._apply_answers(task, answer)

        if (
            from_status == TaskStatus.WAITING_FOR_USER
            and to_status in (TaskStatus.PENDING, TaskStatus.IN_PROGRESS)
            and approved is not True
            and not approval_ref
        ):
            raise TaskTransitionError(
                f"任务 {task_id} 从 waiting_for_user 恢复必须提供 approved=True "
                "或可定位的 approval_ref；agent 不能自行宣称已获用户批准",
                error_code="user_approval_required",
            )
        if approved is False and to_status != TaskStatus.CANCELLED:
            raise TaskTransitionError("approved=False 时不能恢复等待中的任务")

        if approved is not None or approval_ref:
            approvals = task.extra.setdefault("user_approvals", [])
            if not isinstance(approvals, list):
                raise TaskListSchemaError("extra.user_approvals 必须是列表")
            approvals.append(
                {
                    "approved": bool(approved),
                    "approval_ref": approval_ref or "",
                    "at": _utc_now_iso(),
                    "from_status": from_status.value,
                    "to_status": to_status.value,
                }
            )

        # 这些字段由状态机/租约 API 管理，禁止通过 **updates_* 伪造所有权或次数。
        protected = {
            "task_id",
            "schema_version",
            "status",
            "revision",
            "claim_token",
            "claim_owner",
            "leased_until",
            "lease_expires_at",
            "attempt_id",
            "attempts",
            "started_at",
            "completed_at",
            "created_at",
        }
        unknown_updates = set(updates) - _TASK_FIELD_NAMES - protected
        if unknown_updates:
            raise TaskTransitionError(
                f"任务 {task_id} 不支持的更新字段: {', '.join(sorted(unknown_updates))}"
            )

        dependency_fields_changed = False
        for name, value in updates.items():
            if name in protected:
                raise TaskTransitionError(f"字段 {name} 只能由任务管理器内部更新")
            if name == "evidence_refs":
                task.evidence_refs = self._merge_string_list(
                    task.evidence_refs, value, "evidence_refs"
                )
                continue
            if name in ("changed_paths", "outputs", "requirement_ids", "spec_refs"):
                merged = self._merge_string_list(getattr(task, name), value, name)
                setattr(task, name, merged)
                continue
            if name == "requirement_evidence":
                incoming = _mapping(value, "requirement_evidence")
                for requirement_id, refs in incoming.items():
                    task.requirement_evidence[requirement_id] = _string_list(
                        refs, f"requirement_evidence[{requirement_id}]", task_id
                    )
                continue
            if name == "notes":
                note = _string(value)
                task.notes = (task.notes + "\n" + note).strip() if task.notes else note
                continue
            if name == "needs_info":
                task.needs_info = _normalize_needs_info(value)
                continue
            if name == "last_error":
                task.last_error = _string(value)[:1000]
                continue
            if name in ("depends_on", "blocked_by"):
                # 两个兼容字段最终始终写为同一并集，不能只更新其中一个造成分歧。
                if name == "depends_on":
                    task.depends_on = _string_list(value, name, task_id)
                else:
                    task.blocked_by = _string_list(value, name, task_id)
                dependency_fields_changed = True
                continue
            if name == "priority":
                task.priority = _normalize_priority(value, task_id)
                continue
            if name == "fix_attempts":
                task.fix_attempts = _normalize_fix_attempts(value)
                continue

            # 其余已知字段按现有类型合同校验后赋值。
            if name in {"estimated_hours", "actual_hours"}:
                value = _number(value, name)
            elif name in {"sequence", "review_round", "max_attempts", "goal_iteration_no"}:
                value = _integer(value, name, minimum=0 if name != "goal_iteration_no" else None)
            elif name in {
                "title",
                "description",
                "assigned_agent",
                "created_by",
                "category",
                "run_id",
                "goal_id",
                "base_sha",
                "head_sha",
                "owner_agent",
                "last_failure_kind",
                "completion_reason",
                "created_by_run_id",
                "due_date",
            }:
                value = _string(value)
            setattr(task, name, value)

        if dependency_fields_changed:
            union = _ordered_union(task.depends_on, task.blocked_by)
            task.depends_on = union
            task.blocked_by = list(union)
            _validate_dependency_tasks(current.tasks)

        if to_status == TaskStatus.BLOCKED:
            incoming_kind = _string(updates.get("last_failure_kind", "")).strip()
            incoming_error = _string(updates.get("last_error", "")).strip()
            if not incoming_kind or not incoming_error:
                raise TaskTransitionError(
                    f"任务 {task_id} 进入 blocked 必须在本次迁移同时提供非空 "
                    "last_failure_kind 和 last_error，不能复用旧失败原因"
                )

        if to_status in (TaskStatus.NEEDS_INFO, TaskStatus.WAITING_FOR_USER):
            provided_waiting_item = (
                question is not None
                or waiting_reason is not None
                or approval_request is not None
                or "needs_info" in updates
            )
            unanswered = [
                item for item in task.needs_info if _question_unanswered(item)
            ]
            if not provided_waiting_item or not unanswered:
                raise TaskTransitionError(
                    f"任务 {task_id} 进入 {to_status.value} 必须在本次迁移提供"
                    "尚未答复的具体问题/等待事项"
                )

        if to_status == TaskStatus.COMPLETED:
            refs = list(task.evidence_refs or [])
            run_id = _string(updates.get("run_id", "")) or task.run_id or current.run_id
            for ref in refs:
                if not _evidence_id_valid(ref):
                    raise TaskTransitionError(
                        f"非法 evidence_ref={ref!r}；真实证据 ID 必须匹配 ev-\\d{{6,}}",
                        error_code="invalid_evidence_id",
                    )
            if evidence_records is not None:
                # 显式记录通道：至少校验 ev-ID、run/task/attempt、passed 和
                # 真实测试统计。调用方若需要防伪造/从存储重读，应同时注入
                # EvidenceStore.verify_task_completion 等业务 verifier。
                _validate_explicit_evidence_records(
                    task,
                    refs,
                    evidence_records,
                    attempt_id=attempt_id,
                    run_id=run_id,
                    lease_token=lease_token,
                )
            if evidence_verifier is not None:
                if not callable(evidence_verifier):
                    raise TaskTransitionError("evidence_verifier 必须可调用")
                # 业务验证器在文件锁内执行；任何异常都会中止 mutator，
                # transact 不会写盘，也不会增加 revision。
                evidence_verifier(task, refs, attempt_id, lease_token)
            elif evidence_records is None:
                raise TaskTransitionError(
                    "严格完成必须显式提供 evidence_records 或 "
                    "evidence_verifier，不能只传 evidence_refs 字符串",
                    error_code="completion_evidence_required",
                )
            # 严格完成写入 run 绑定，供后续 claim_next 对同 run 下游做
            # 基本格式/来源检查；它不是测试通过结论的替代品。
            task.extra["completion_evidence_run_id"] = run_id
            task.extra["completion_evidence_verified_at"] = _utc_now_iso()
            if not task.completed_at:
                task.completed_at = _utc_now_iso()
                # 仅首次完成累计 estimated_hours；幂等重复完成不会重复加工时。
                current.completed_hours = float(current.completed_hours or 0.0) + float(
                    task.estimated_hours or 0.0
                )
        elif to_status == TaskStatus.IN_PROGRESS:
            if not task.started_at:
                task.started_at = _utc_now_iso()
            if from_status != TaskStatus.WAITING_FOR_USER:
                # 直接状态迁移不签发新 fencing token；只有 claim_next/claim_task 签发。
                task.claim_token = ""
                task.claim_owner = ""
                task.leased_until = None
        elif to_status != from_status and to_status not in (TaskStatus.COMPLETED,):
            # 离开执行态后保留 attempt_id/owner 供审计，但旧 token 立即失效。
            task.claim_token = ""
            task.leased_until = None

        task.status = to_status
        return task

    def transition_task(
        self,
        tasklist_id: str,
        task_id: str,
        to_status: TaskStatus,
        expected_revision: Optional[int] = None,
        lease_token: Optional[str] = None,
        timeout_sec: float = 10.0,
        **updates: Any,
    ) -> TaskItem:
        """严格状态机入口；expected_revision 是清单 revision 的 CAS 版本。"""

        attempt_id = updates.pop("attempt_id", None)
        expected_task_revision = updates.pop("expected_task_revision", None)
        evidence_verifier = updates.pop("evidence_verifier", None)
        evidence_validator = updates.pop("evidence_validator", None)
        if evidence_verifier is not None and evidence_validator is not None:
            raise TaskTransitionError("evidence_verifier 与 evidence_validator 只能传一个")
        if evidence_verifier is None:
            evidence_verifier = evidence_validator
        evidence_records = updates.pop("evidence_records", None)

        def mutate(current: TaskList) -> TaskItem:
            return self._apply_transition(
                current,
                task_id,
                to_status,
                expected_task_revision=expected_task_revision,
                lease_token=lease_token,
                attempt_id=attempt_id,
                updates=updates,
                evidence_verifier=evidence_verifier,
                evidence_records=evidence_records,
            )

        return self.transact(
            tasklist_id,
            mutate,
            expected_revision=expected_revision,
            timeout_sec=timeout_sec,
            run_id=str(updates.get("run_id", "") or ""),
        )

    def complete_task(
        self,
        tasklist_id: str,
        task_id: str,
        lease_token: Optional[str] = None,
        evidence_refs: Optional[List[str]] = None,
        completion_reason: str = "",
        expected_revision: Optional[int] = None,
        attempt_id: Optional[str] = None,
        timeout_sec: float = 10.0,
        evidence_verifier: Optional[EvidenceVerifier] = None,
        evidence_records: Any = None,
        evidence_validator: Optional[EvidenceVerifier] = None,
        **updates: Any,
    ) -> TaskItem:
        if evidence_verifier is not None and evidence_validator is not None:
            raise TaskTransitionError("evidence_verifier 与 evidence_validator 只能传一个")
        if evidence_verifier is None:
            evidence_verifier = evidence_validator
        if evidence_refs is not None:
            updates["evidence_refs"] = evidence_refs
        if completion_reason:
            updates["completion_reason"] = completion_reason
        if attempt_id is not None:
            updates["attempt_id"] = attempt_id
        return self.transition_task(
            tasklist_id,
            task_id,
            TaskStatus.COMPLETED,
            expected_revision=expected_revision,
            lease_token=lease_token,
            timeout_sec=timeout_sec,
            evidence_verifier=evidence_verifier,
            evidence_records=evidence_records,
            **updates,
        )

    def append_evidence_refs(
        self,
        tasklist_id: str,
        task_id: str,
        evidence_refs: Any,
        lease_token: Optional[str] = None,
        expected_revision: Optional[int] = None,
        run_id: str = "",
    ) -> TaskItem:
        """追加真实证据引用并去重；不创建、不推断证据内容。"""

        refs = evidence_refs if isinstance(evidence_refs, list) else [evidence_refs]
        invalid = [ref for ref in refs if not _evidence_id_valid(ref)]
        if invalid:
            raise TaskTransitionError(
                "只能追加真实 ev-XXXXXX 证据 ID，拒绝任意路径/说明字符串: "
                + ", ".join(repr(ref) for ref in invalid),
                error_code="invalid_evidence_id",
            )

        def mutate(current: TaskList) -> TaskItem:
            task = self._find_task(current, task_id)
            self._validate_lease(task, lease_token, allow_completed=True)
            if task.status not in (TaskStatus.IN_PROGRESS, TaskStatus.COMPLETED):
                raise TaskTransitionError("只有 in_progress/completed 任务可以追加证据")
            task.evidence_refs = self._merge_string_list(
                task.evidence_refs, refs, "evidence_refs"
            )
            if not any(ref.strip() for ref in task.evidence_refs):
                raise TaskTransitionError("至少提供一个非空 evidence_ref")
            if run_id:
                task.run_id = run_id
            return task

        return self.transact(tasklist_id, mutate, expected_revision=expected_revision)

    # ------------------------------------------------------------------
    # 依赖、ready 与 frontier
    # ------------------------------------------------------------------

    def validate_dependencies(self, tasklist: Any) -> bool:
        """
        接受 tasklist_id、TaskList 或任务数组；合法返回 None，非法抛出明确异常。
        """

        if isinstance(tasklist, str):
            current = self.load_tasklist_checked(tasklist)
            tasks = current.tasks
        elif isinstance(tasklist, TaskList):
            tasks = tasklist.tasks
        else:
            raw_tasks = list(tasklist)
            if raw_tasks and not all(isinstance(task, TaskItem) for task in raw_tasks):
                parsed = TaskList.from_dict({"tasks": raw_tasks})
                tasks = parsed.tasks
            else:
                tasks = raw_tasks
        _validate_dependency_tasks(tasks)

    def get_ready_tasks(self, tasklist_id: str, agent_id: str = None) -> List[TaskItem]:
        current = self.load_tasklist(tasklist_id)
        if current is None:
            return []
        ready = current.get_ready_tasks(require_evidence=False)
        if agent_id:
            matching = [task for task in ready if task.assigned_agent == agent_id]
            if matching:
                return matching
        return ready

    def get_next_task(self, tasklist_id: str, agent_id: str = None) -> Optional[TaskItem]:
        """旧查询：使用依赖并集和确定性排序，但不领取、不强制新证据。"""

        ready = self.get_ready_tasks(tasklist_id)
        if not ready:
            return None
        if agent_id:
            matching = [task for task in ready if task.assigned_agent == agent_id]
            if matching:
                return matching[0]
        return ready[0]

    def frontier_snapshot(self, tasklist: Any, require_evidence: bool = True) -> FrontierSnapshot:
        """
        生成生命周期所需的派生分类，不修改任务状态。

        ready：pending、依赖完成且证据满足、未超 attempts、无未答问题；
        blocked：持久 blocked，或 pending 但上游未完成/失败/取消、证据待追认、
                 attempts 耗尽等暂时不可领取任务（原因见 reasons）；
        waiting：needs_info + waiting_for_user；
        in_progress：包括租约仍有效和已过期但尚未 recover 的执行中任务。
        """

        if isinstance(tasklist, str):
            current = self.load_tasklist_checked(tasklist)
        elif isinstance(tasklist, TaskList):
            current = tasklist
        elif isinstance(tasklist, dict):
            if "tasks" in tasklist:
                current = TaskList.from_dict(tasklist)
            else:
                current = TaskList.from_dict({"tasks": [tasklist]})
        else:
            raw_tasks = list(tasklist)
            if raw_tasks and not all(isinstance(task, TaskItem) for task in raw_tasks):
                current = TaskList.from_dict({"tasks": raw_tasks})
            else:
                current = TaskList(tasklist_id="snapshot", tasks=raw_tasks)

        by_id = _validate_dependency_tasks(current.tasks)
        ready: List[TaskItem] = []
        blocked: List[TaskItem] = []
        waiting: List[TaskItem] = []
        in_progress: List[TaskItem] = []
        failed: List[TaskItem] = []
        completed: List[TaskItem] = []
        cancelled: List[TaskItem] = []
        pending: List[TaskItem] = []
        needs_info: List[TaskItem] = []
        waiting_for_user: List[TaskItem] = []
        expired_leases: List[TaskItem] = []
        evidence_unverified: List[TaskItem] = []
        reasons: Dict[str, List[str]] = {}

        for task in current.tasks:
            task_reasons: List[str] = []
            if task.status == TaskStatus.PENDING:
                pending.append(task)
                has_unverified_evidence_dependency = False
                for dependency_id in _dependency_ids(task):
                    dependency = by_id[dependency_id]
                    if dependency.status != TaskStatus.COMPLETED:
                        task_reasons.append(
                            f"dependency_{dependency.status.value}:{dependency_id}"
                        )
                    elif require_evidence and not _completion_evidence_valid(dependency):
                        task_reasons.append(f"dependency_evidence_unverified:{dependency_id}")
                        has_unverified_evidence_dependency = True
                if has_unverified_evidence_dependency:
                    evidence_unverified.append(task)
                if task.attempts >= task.max_attempts:
                    task_reasons.append("attempts_exhausted")
                unanswered = [item for item in task.needs_info if _question_unanswered(item)]
                if unanswered:
                    task_reasons.append("needs_info_unanswered")
                if task_reasons:
                    blocked.append(task)
                    reasons[task.task_id] = task_reasons
                else:
                    ready.append(task)
            elif task.status == TaskStatus.BLOCKED:
                blocked.append(task)
                reasons[task.task_id] = [
                    task.last_failure_kind or "blocked",
                    task.last_error or "blocked",
                ]
            elif task.status in (TaskStatus.NEEDS_INFO, TaskStatus.WAITING_FOR_USER):
                waiting.append(task)
                if task.status == TaskStatus.NEEDS_INFO:
                    needs_info.append(task)
                else:
                    waiting_for_user.append(task)
            elif task.status == TaskStatus.IN_PROGRESS:
                in_progress.append(task)
                if task.leased_until and _parse_datetime(task.leased_until) <= _utc_now():
                    expired_leases.append(task)
            elif task.status == TaskStatus.FAILED:
                failed.append(task)
            elif task.status == TaskStatus.COMPLETED:
                completed.append(task)
            elif task.status == TaskStatus.CANCELLED:
                cancelled.append(task)

        for group in (
            ready,
            blocked,
            waiting,
            in_progress,
            failed,
            completed,
            cancelled,
            pending,
            needs_info,
            waiting_for_user,
            expired_leases,
            evidence_unverified,
        ):
            group.sort(key=_task_sort_key)

        return FrontierSnapshot(
            ready=ready,
            blocked=blocked,
            waiting=waiting,
            in_progress=in_progress,
            failed=failed,
            completed=completed,
            cancelled=cancelled,
            pending=pending,
            needs_info=needs_info,
            waiting_for_user=waiting_for_user,
            expired_leases=expired_leases,
            evidence_unverified=evidence_unverified,
            reasons=reasons,
            counts={
                "ready": len(ready),
                "blocked": len(blocked),
                "waiting": len(waiting),
                "in_progress": len(in_progress),
                "failed": len(failed),
                "completed": len(completed),
                "cancelled": len(cancelled),
                "pending": len(pending),
            },
        )

    # ------------------------------------------------------------------
    # claim、租约、过期回收
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_lease_seconds(lease_seconds: Any) -> float:
        if isinstance(lease_seconds, bool):
            raise ValueError("lease_seconds 必须是正数")
        try:
            value = float(lease_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("lease_seconds 必须是正数") from exc
        if value <= 0:
            raise ValueError("lease_seconds 必须是正数")
        return value

    @staticmethod
    def _append_lease_event(task: TaskItem, event: str, **details: Any) -> None:
        history = task.extra.setdefault("lease_events", [])
        if not isinstance(history, list):
            raise TaskListSchemaError(f"任务 {task.task_id} 的 extra.lease_events 必须是列表")
        payload = {"event": event, "at": _utc_now_iso(), "task_id": task.task_id}
        payload.update(details)
        history.append(payload)

    def _recover_expired_in_list(self, current: TaskList) -> List[TaskItem]:
        recovered: List[TaskItem] = []
        now = _utc_now()
        for task in current.tasks:
            if task.status != TaskStatus.IN_PROGRESS or not task.leased_until:
                continue
            if _parse_datetime(task.leased_until) > now:
                continue
            old_attempt = task.attempt_id
            old_token = task.claim_token
            old_until = task.leased_until
            task.status = TaskStatus.PENDING
            task.claim_token = ""
            task.leased_until = None
            # attempt_id/claim_owner 保留到下一次 claim 前，供旧证据和审计定位。
            self._append_lease_event(
                task,
                "lease_expired",
                attempt_id=old_attempt,
                old_token=old_token,
                leased_until=old_until,
            )
            recovered.append(task)
        return recovered

    def recover_expired_leases(self, tasklist_id: str, expected_revision: Optional[int] = None):
        """把过期 IN_PROGRESS 明确改回 PENDING，并在任务 extra 中留下审计事件。"""

        def mutate(current: TaskList) -> List[TaskItem]:
            return self._recover_expired_in_list(current)

        return self.transact(
            tasklist_id,
            mutate,
            expected_revision=expected_revision,
        )

    def _claim_candidate(
        self,
        current: TaskList,
        run_id: str,
        agent_id: str,
        lease_seconds: float,
        max_attempts: int,
        task_id: Optional[str] = None,
        base_sha: str = "",
        evidence_registry: Any = None,
        dependency_evidence_verifier: Optional[EvidenceVerifier] = None,
    ) -> Tuple[Optional[TaskItem], Optional[str]]:
        by_id = _validate_dependency_tasks(current.tasks)
        if task_id is not None and task_id not in by_id:
            raise TaskNotFoundError(f"任务不存在: {task_id}")
        self._recover_expired_in_list(current)

        # 上游 failed/cancelled 是终态阻塞；常规“尚未完成”仍保持 pending。
        for task in current.tasks:
            if task.status != TaskStatus.PENDING:
                continue
            failed_deps = []
            cancelled_deps = []
            for dependency_id in _dependency_ids(task):
                dependency = by_id[dependency_id]
                if dependency.status == TaskStatus.FAILED:
                    failed_deps.append(dependency_id)
                elif dependency.status == TaskStatus.CANCELLED:
                    cancelled_deps.append(dependency_id)
            if failed_deps or cancelled_deps:
                kind = "dependency_failed" if failed_deps else "dependency_cancelled"
                ids = failed_deps or cancelled_deps
                task.status = TaskStatus.BLOCKED
                task.last_failure_kind = kind
                task.last_error = f"前置任务 {kind}: {', '.join(ids)}"[:1000]
                task.claim_token = ""
                task.leased_until = None

        records = _evidence_record_map(evidence_registry) if evidence_registry is not None else None
        candidates: List[TaskItem] = []
        evidence_required: List[str] = []
        requirement_blocked: List[str] = []
        for task in current.tasks:
            if task.status != TaskStatus.PENDING:
                continue
            if task_id is not None and task.task_id != task_id:
                continue

            if not task.requirement_ids or any(
                not isinstance(req, str) or not req.strip()
                for req in task.requirement_ids
            ):
                task.status = TaskStatus.BLOCKED
                task.last_failure_kind = "requirements_missing"
                task.last_error = (
                    "严格 claim 要求非空 requirement_ids；历史/无法映射需求的任务"
                    "必须先由上层补齐需求映射或显式批准 N/A，不能自动领取"
                )
                task.claim_token = ""
                task.leased_until = None
                requirement_blocked.append(task.task_id)
                continue
            unanswered_requirements = [
                item for item in task.needs_info if _question_unanswered(item)
            ]
            if unanswered_requirements:
                task.status = TaskStatus.NEEDS_INFO
                task.last_failure_kind = "requirements_unanswered"
                task.last_error = "存在未回答的需求/规格问题，不能领取"
                requirement_blocked.append(task.task_id)
                continue

            cap = min(int(max_attempts), int(task.max_attempts))
            if task.max_attempts > cap:
                # 本次 claim 显式收紧的运行上限持久化，保证错误原因和后续
                # frontier 使用同一个 max_attempts 真相。
                task.max_attempts = cap
            if task.attempts >= cap:
                task.status = TaskStatus.FAILED
                task.last_failure_kind = "attempts_exhausted"
                task.last_error = (
                    f"任务已达到最大领取次数: attempts={task.attempts}, max_attempts={cap}"
                )
                task.claim_token = ""
                task.leased_until = None
                continue

            missing_evidence = []
            for dependency_id in _dependency_ids(task):
                dependency = by_id[dependency_id]
                if dependency.status != TaskStatus.COMPLETED:
                    break
                current_run = run_id or current.run_id
                dependency_run = current_run or dependency.run_id
                if not _completion_evidence_valid(
                    dependency,
                    expected_run_id=dependency_run,
                    records=records,
                ):
                    missing_evidence.append(dependency_id)
                elif dependency_evidence_verifier is not None:
                    # 可选业务复核可访问真实 EvidenceStore；异常按“证据待
                    # 追认/不可验证”处理，不能静默解锁。
                    try:
                        dependency_evidence_verifier(
                            dependency,
                            list(dependency.evidence_refs),
                            dependency.attempt_id,
                            None,
                        )
                    except Exception:
                        missing_evidence.append(dependency_id)
            else:
                if missing_evidence:
                    evidence_required.append(task.task_id)
                    continue
                if any(_question_unanswered(item) for item in task.needs_info):
                    continue
                candidates.append(task)

        if not candidates:
            if evidence_required:
                raise TaskListDependencyError(
                    "以下任务的前置 completed 但缺少完成证据，需要显式补充证据或用户批准 N/A，"
                    "不得静默解锁: " + ", ".join(sorted(evidence_required)),
                    requires_evidence=True,
                )
            return None, None

        selected = sorted(candidates, key=_task_sort_key)[0]
        selected.max_attempts = min(int(max_attempts), int(selected.max_attempts))

        now = _utc_now()
        attempt_id = str(uuid.uuid4())
        lease_token = str(uuid.uuid4())
        selected.attempts += 1
        selected.attempt_id = attempt_id
        selected.claim_token = lease_token
        selected.claim_owner = f"{run_id}:{agent_id}"
        selected.owner_agent = agent_id
        selected.assigned_agent = agent_id or selected.assigned_agent
        selected.leased_until = (now + timedelta(seconds=lease_seconds)).isoformat()
        selected.status = TaskStatus.IN_PROGRESS
        selected.started_at = selected.started_at or now.isoformat()
        selected.run_id = run_id or selected.run_id or current.run_id
        selected.goal_id = selected.goal_id or current.goal_id
        selected.base_sha = base_sha or selected.base_sha or current.base_sha
        selected.last_failure_kind = ""
        selected.last_error = ""
        self._append_lease_event(
            selected,
            "lease_claimed",
            run_id=run_id,
            agent_id=agent_id,
            attempt_id=attempt_id,
            token=lease_token,
            leased_until=selected.leased_until,
            attempts=selected.attempts,
        )
        return selected, lease_token

    def claim_next(
        self,
        tasklist_id: str,
        run_id: str = "",
        agent_id: str = "",
        lease_seconds: float = 1800,
        max_attempts: int = 3,
        expected_revision: Optional[int] = None,
        base_sha: str = "",
        timeout_sec: float = 10.0,
        evidence_registry: Any = None,
        dependency_evidence_verifier: Optional[EvidenceVerifier] = None,
        **owner_aliases: Any,
    ) -> Optional[ClaimResult]:
        """
        原子选择并领取一个 ready 任务。

        成功返回 ClaimResult(task, attempt_id, lease_token, list_revision)；
        没有可领取任务返回 None。若唯一阻塞原因是 completed 前置无证据，则抛出
        TaskListDependencyError 要求追认，而不是把历史 completed 自动视为有效。
        """

        unknown_aliases = set(owner_aliases) - {"agent", "owner"}
        if unknown_aliases:
            raise TypeError(
                f"claim_next 收到不支持的关键字: {', '.join(sorted(unknown_aliases))}"
            )
        alias_agent = owner_aliases.get("agent", owner_aliases.get("owner"))
        if alias_agent is not None:
            if agent_id and str(alias_agent) != agent_id:
                raise TypeError("agent_id 与 agent/owner 别名不能提供不同值")
            agent_id = _string(alias_agent)

        lease_seconds = self._validate_lease_seconds(lease_seconds)
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 0:
            raise ValueError("max_attempts 必须是非负整数")

        evidence_error: Optional[TaskListDependencyError] = None
        if dependency_evidence_verifier is None and hasattr(
            evidence_registry, "verify_task_completion"
        ):
            dependency_evidence_verifier = evidence_registry.verify_task_completion

        def mutate(current: TaskList):
            nonlocal evidence_error
            try:
                task, token = self._claim_candidate(
                    current,
                    run_id=run_id,
                    agent_id=agent_id,
                    lease_seconds=lease_seconds,
                    max_attempts=max_attempts,
                    base_sha=base_sha,
                    evidence_registry=evidence_registry,
                    dependency_evidence_verifier=dependency_evidence_verifier,
                )
            except TaskListDependencyError as exc:
                if exc.requires_evidence:
                    # 先让 failed/cancelled 传播和过期回收随事务落盘，提交后再抛出。
                    evidence_error = exc
                    return None
                raise
            if task is None or token is None:
                return None
            return ClaimResult(task, task.attempt_id, token, current.revision + 1)

        result = self.transact(
            tasklist_id,
            mutate,
            expected_revision=expected_revision,
            timeout_sec=timeout_sec,
            run_id=run_id,
        )
        if evidence_error is not None and result is None:
            raise evidence_error
        return result

    def claim_task(
        self,
        tasklist_id: str,
        task_id: str,
        run_id: str = "",
        agent_id: str = "",
        lease_seconds: float = 1800,
        max_attempts: int = 3,
        expected_revision: Optional[int] = None,
        base_sha: str = "",
        timeout_sec: float = 10.0,
        evidence_registry: Any = None,
        dependency_evidence_verifier: Optional[EvidenceVerifier] = None,
    ) -> Optional[ClaimResult]:
        """领取指定任务的便捷 API；仍执行依赖、证据、状态和 attempts 校验。"""

        lease_seconds = self._validate_lease_seconds(lease_seconds)
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 0:
            raise ValueError("max_attempts 必须是非负整数")
        evidence_error: Optional[TaskListDependencyError] = None
        if dependency_evidence_verifier is None and hasattr(
            evidence_registry, "verify_task_completion"
        ):
            dependency_evidence_verifier = evidence_registry.verify_task_completion

        def mutate(current: TaskList):
            nonlocal evidence_error
            try:
                task, token = self._claim_candidate(
                    current,
                    run_id=run_id,
                    agent_id=agent_id,
                    lease_seconds=lease_seconds,
                    max_attempts=max_attempts,
                    task_id=task_id,
                    base_sha=base_sha,
                    evidence_registry=evidence_registry,
                    dependency_evidence_verifier=dependency_evidence_verifier,
                )
            except TaskListDependencyError as exc:
                if exc.requires_evidence:
                    evidence_error = exc
                    return None
                raise
            if task is None or token is None:
                return None
            return ClaimResult(task, task.attempt_id, token, current.revision + 1)

        result = self.transact(
            tasklist_id,
            mutate,
            expected_revision=expected_revision,
            timeout_sec=timeout_sec,
            run_id=run_id,
        )
        if evidence_error is not None and result is None:
            raise evidence_error
        return result

    def renew_lease(
        self,
        tasklist_id: str,
        task_id: str,
        lease_token: str,
        attempt_id: Optional[str] = None,
        lease_seconds: float = 1800,
        expected_revision: Optional[int] = None,
    ) -> TaskItem:
        """续租成功推进 leased_until；过期、旧 token、错误 attempt 均拒绝。"""

        # 兼容把 lease_seconds 作为第四位参数的调用形式；attempt_id 是 UUID
        # 字符串，因此数字位置参数不可能是合法 attempt_id。
        if isinstance(attempt_id, (int, float)) and not isinstance(attempt_id, bool):
            lease_seconds = attempt_id
            attempt_id = None
        lease_seconds = self._validate_lease_seconds(lease_seconds)

        def mutate(current: TaskList) -> TaskItem:
            task = self._find_task(current, task_id)
            self._validate_lease(task, lease_token, attempt_id=attempt_id)
            if task.status != TaskStatus.IN_PROGRESS:
                raise TaskLeaseError(f"只有 in_progress 任务可以续租: {task_id}")
            task.leased_until = (
                _utc_now() + timedelta(seconds=lease_seconds)
            ).isoformat()
            return task

        return self.transact(tasklist_id, mutate, expected_revision=expected_revision)

    def release_lease(
        self,
        tasklist_id: str,
        task_id: str,
        lease_token: str,
        reason: str = "",
        expected_revision: Optional[int] = None,
        attempt_id: Optional[str] = None,
    ) -> TaskItem:
        """主动重排队：IN_PROGRESS -> PENDING，并使旧 token 立即失效。"""

        def mutate(current: TaskList) -> TaskItem:
            task = self._apply_transition(
                current,
                task_id,
                TaskStatus.PENDING,
                lease_token=lease_token,
                attempt_id=attempt_id,
            )
            self._append_lease_event(
                task,
                "lease_released",
                token=lease_token,
                reason=reason[:1000],
            )
            return task

        return self.transact(tasklist_id, mutate, expected_revision=expected_revision)

    def requeue(
        self,
        tasklist_id: str,
        task_id: str,
        lease_token: str,
        reason: str = "",
        expected_revision: Optional[int] = None,
        attempt_id: Optional[str] = None,
    ) -> TaskItem:
        return self.release_lease(
            tasklist_id,
            task_id,
            lease_token,
            reason=reason,
            expected_revision=expected_revision,
            attempt_id=attempt_id,
        )

    # ------------------------------------------------------------------
    # source 清单导入
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_import_items(payload: Any) -> Tuple[List[Any], Dict[str, Any]]:
        source_meta: Dict[str, Any] = {}
        if isinstance(payload, TaskList):
            return [task.to_dict() for task in payload.tasks], payload.to_dict()
        if isinstance(payload, TaskItem):
            return [payload], source_meta
        if isinstance(payload, dict):
            if "tasks" in payload:
                tasks = payload.get("tasks")
                if not isinstance(tasks, list):
                    raise TaskListSchemaError("导入清单的 tasks 必须是数组")
                source_meta = copy.deepcopy(payload)
                return tasks, source_meta
            if "task_id" in payload:
                return [payload], source_meta
            raise TaskListSchemaError("导入 dict 必须是单个任务或含 tasks 的任务清单")
        if isinstance(payload, (list, tuple)):
            return list(payload), source_meta
        raise TaskListSchemaError("import_items 仅接受 dict、list、TaskItem 或 TaskList")

    def import_items(
        self,
        tasklist_id: Any,
        items: Any = None,
        source_tasklist_file: Optional[str] = None,
        expected_revision: Optional[int] = None,
        source_path: Optional[str] = None,
        timeout_sec: float = 10.0,
        source_file: Optional[str] = None,
    ) -> ImportResult:
        """
        将 dict/list/TaskItem 合并进指定清单并原子校验依赖。

        也支持 import_items(items) 自动创建新清单，或通过 source_tasklist_file
        读取来源 JSON。来源文件只以 rb 方式读取，绝不会被改写；来源路径与
        SHA-256 写入目标清单 metadata，便于追溯。
        """

        create_if_missing = False
        target_id = tasklist_id

        # 灵活支持“第一个参数就是待导入内容”的调用形式。
        if isinstance(tasklist_id, os.PathLike):
            tasklist_id = os.fspath(tasklist_id)
        if not isinstance(tasklist_id, str):
            if items is not None:
                raise TypeError("tasklist_id 必须是字符串；内容请放在 items 参数")
            items = tasklist_id
            target_id = f"tl_import_{uuid.uuid4().hex[:12]}"
            create_if_missing = True
        elif (
            items is None
            and source_tasklist_file is None
            and source_path is None
            and source_file is None
        ):
            # 当首参数是真实 .json 路径时，也允许 import_items(source.json)。
            candidate = Path(tasklist_id)
            if candidate.suffix.lower() == ".json" or candidate.exists():
                source_tasklist_file = tasklist_id
                target_id = f"tl_import_{uuid.uuid4().hex[:12]}"
                create_if_missing = True

        source_file = source_tasklist_file or source_path or source_file
        source_sha256 = ""
        source_payload = items
        if source_file:
            path = Path(source_file)
            raw_bytes = path.read_bytes()
            source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            try:
                source_payload = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise TaskListSchemaError(f"导入来源 JSON 无效: {path}: {exc}") from exc

        raw_items, source_meta = self._extract_import_items(source_payload)
        if not raw_items:
            raise TaskListSchemaError("导入内容没有任务")

        if isinstance(source_meta, dict) and "schema_version" in source_meta:
            source_list_version = _schema_version(source_meta, "source TaskList")
        elif source_file:
            # 从磁盘读取的旧来源清单缺省视为 v1，新状态必须显式声明 v2。
            source_list_version = 1
        else:
            # 调用方直接交给当前 v2 管理器的 dict/list 是新导入内容，缺少
            # schema_version 只表示省略版本，不应禁止 failed/needs_info 等状态。
            source_list_version = TASKLIST_SCHEMA_VERSION

        imported: List[TaskItem] = []
        for position, raw_item in enumerate(raw_items):
            explicit_sequence = True
            if isinstance(raw_item, TaskItem):
                explicit_sequence = bool(
                    getattr(raw_item, "_sequence_explicit", raw_item.sequence != 0)
                )
                task = TaskItem.from_dict(
                    copy.deepcopy(raw_item).to_dict(),
                    list_schema_version=TASKLIST_SCHEMA_VERSION,
                    index=position,
                )
                task._sequence_explicit = explicit_sequence
            elif isinstance(raw_item, dict):
                task = TaskItem.from_dict(
                    raw_item,
                    list_schema_version=source_list_version,
                    index=position,
                )
            else:
                raise TaskListSchemaError("导入数组中的每一项必须是 dict 或 TaskItem")
            imported.append(task)

        if create_if_missing and not self._get_tasklist_path(target_id).exists():
            initial = TaskList(
                tasklist_id=target_id,
                name=_string(source_meta.get("name", "导入任务清单"))
                if source_meta
                else "导入任务清单",
                description=_string(source_meta.get("description", "")) if source_meta else "",
                goal_id=_string(source_meta.get("goal_id", "")) if source_meta else "",
                base_sha=_string(source_meta.get("base_sha", "")) if source_meta else "",
                run_id=_string(source_meta.get("run_id", "")) if source_meta else "",
            )
            if source_meta:
                source_metadata = source_meta.get("metadata")
                if isinstance(source_metadata, dict):
                    initial.metadata = copy.deepcopy(source_metadata)
            self.save_tasklist(initial)

        def mutate(current: TaskList) -> ImportResult:
            existing_ids = {task.task_id for task in current.tasks}
            incoming_ids = [task.task_id for task in imported]
            duplicates = sorted(
                {task_id for task_id in incoming_ids if incoming_ids.count(task_id) > 1}
                | {task_id for task_id in incoming_ids if task_id in existing_ids}
            )
            if duplicates:
                raise TaskListDependencyError(
                    "导入任务 ID 重复（包括与现有清单冲突）: " + ", ".join(duplicates),
                    duplicate_ids=duplicates,
                )

            base_sequence = len(current.tasks)
            for offset, task in enumerate(imported):
                if not getattr(task, "_sequence_explicit", True):
                    task.sequence = base_sequence + offset
                current.tasks.append(task)
                current.total_hours = float(current.total_hours or 0.0) + float(
                    task.estimated_hours or 0.0
                )

            # 同批次可以前向引用；合并后统一检查缺失、自依赖、重复和环。
            _validate_dependency_tasks(current.tasks)

            if source_file:
                current.metadata["source_tasklist_file"] = str(source_file)
                current.metadata["source_sha256"] = source_sha256
            current.metadata["last_imported_at"] = _utc_now_iso()
            current.metadata["last_imported_count"] = len(imported)
            if source_meta:
                current.metadata["last_source_name"] = _string(source_meta.get("name", ""))
                current.metadata["last_source_schema_version"] = source_list_version
            return ImportResult(imported, current)

        return self.transact(
            target_id,
            mutate,
            expected_revision=expected_revision,
            timeout_sec=timeout_sec,
        )

    # ------------------------------------------------------------------
    # Markdown 导出与清单摘要（旧 API 保持）
    # ------------------------------------------------------------------

    def export_to_markdown(self, tasklist_id: str, output_path: str = None) -> str:
        tasklist = self.load_tasklist(tasklist_id)
        if not tasklist:
            return ""

        md = f"# {tasklist.name}\n\n"
        md += f"{tasklist.description}\n\n"

        progress = tasklist.get_progress()
        completed = sum(1 for task in tasklist.tasks if task.status == TaskStatus.COMPLETED)
        total = len(tasklist.tasks)

        md += f"**进度**: {completed}/{total} ({progress / 100.0:.1%})\n\n"
        md += f"- 创建时间: {tasklist.created_at}\n"
        md += f"- 更新时间: {tasklist.updated_at}\n\n"

        pending_tasks = [task for task in tasklist.tasks if task.status == TaskStatus.PENDING]
        in_progress_tasks = [
            task for task in tasklist.tasks if task.status == TaskStatus.IN_PROGRESS
        ]
        completed_tasks = [
            task for task in tasklist.tasks if task.status == TaskStatus.COMPLETED
        ]

        if in_progress_tasks:
            md += "## 🚧 进行中\n\n"
            for task in in_progress_tasks:
                md += self._task_to_markdown(task)
                md += "\n"

        if pending_tasks:
            md += "## 📋 待处理\n\n"
            for task in sorted(pending_tasks, key=_task_sort_key):
                md += self._task_to_markdown(task)
                md += "\n"

        if completed_tasks:
            md += "## ✅ 已完成\n\n"
            for task in completed_tasks:
                md += self._task_to_markdown(task)
                md += "\n"

        if output_path:
            with open(output_path, "w", encoding="utf-8") as handle:
                handle.write(md)
            print(f"📄 任务清单已导出: {output_path}")

        return md

    def _task_to_markdown(self, task: TaskItem) -> str:
        status_icons = {
            TaskStatus.PENDING: "⏳",
            TaskStatus.IN_PROGRESS: "🔄",
            TaskStatus.COMPLETED: "✅",
            TaskStatus.BLOCKED: "🚫",
            TaskStatus.CANCELLED: "❌",
            TaskStatus.FAILED: "💥",
            TaskStatus.NEEDS_INFO: "❓",
            TaskStatus.WAITING_FOR_USER: "⏸️",
        }
        priority_icons = {
            TaskPriority.CRITICAL: "🔴",
            TaskPriority.HIGH: "🟠",
            TaskPriority.MEDIUM: "🟡",
            TaskPriority.LOW: "🟢",
        }

        md = f"### {status_icons.get(task.status, '📌')} {task.title}\n\n"
        md += f"- **ID**: `{task.task_id}`\n"
        md += f"- **优先级**: {priority_icons.get(task.priority, '⚪')} "
        md += f"{task.priority.name if isinstance(task.priority, TaskPriority) else task.priority}\n"

        if task.assigned_agent:
            md += f"- **负责人**: {task.assigned_agent}\n"
        if task.estimated_hours > 0:
            md += f"- **预估工时**: {task.estimated_hours}h\n"
        if task.depends_on:
            md += f"- **依赖**: {', '.join([f'`{dependency}`' for dependency in task.depends_on])}\n"
        if task.tags:
            md += f"- **标签**: {' '.join([f'`{tag}`' for tag in task.tags])}\n"
        if task.category:
            md += f"- **分类**: {task.category}\n"
        if task.description:
            md += f"\n{task.description}\n"
        if task.acceptance_criteria:
            md += "\n**验收标准:**\n"
            for criteria in task.acceptance_criteria:
                md += f"- [ ] {criteria}\n"
        return md

    def list_tasklists(self) -> List[Dict[str, Any]]:
        try:
            tasklists = []
            for path in self.tasklists_dir.glob("*.json"):
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                summary = {
                    "tasklist_id": data.get("tasklist_id"),
                    "name": data.get("name"),
                    "description": data.get("description"),
                    "task_count": len(data.get("tasks", [])),
                    "progress": data.get("completed_hours", 0)
                    / data.get("total_hours", 1)
                    * 100
                    if data.get("total_hours", 0) > 0
                    else 0,
                    "updated_at": data.get("updated_at"),
                    "schema_version": data.get("schema_version", 1),
                    "revision": data.get("revision", 0),
                }
                tasklists.append(summary)
            tasklists.sort(key=lambda item: item["updated_at"] or "", reverse=True)
            return tasklists
        except Exception as exc:
            print(f"❌ 列出任务清单失败: {exc}")
            return []


if __name__ == "__main__":
    print("=" * 60)
    print("TaskListManager 演示")
    print("=" * 60)

    manager = TaskListManager("./test_tasklists")
    tasklist = manager.create_tasklist(
        name="电商系统开发",
        description="电商系统全生命周期开发任务清单",
        created_by="product-manager",
    )
    task1 = manager.add_task(
        tasklist_id=tasklist.tasklist_id,
        title="需求分析",
        description="完成电商系统的需求调研和分析",
        priority=TaskPriority.HIGH,
        assigned_agent="product-manager",
        estimated_hours=8.0,
        category="需求",
    )
    task2 = manager.add_task(
        tasklist_id=tasklist.tasklist_id,
        title="架构设计",
        description="设计电商系统的技术架构",
        priority=TaskPriority.HIGH,
        assigned_agent="architect",
        estimated_hours=16.0,
        depends_on=[task1.task_id] if task1 else [],
        category="设计",
    )
    manager.add_task(
        tasklist_id=tasklist.tasklist_id,
        title="用户模块开发",
        description="实现用户注册、登录、权限管理",
        priority=TaskPriority.MEDIUM,
        assigned_agent="solo-coder",
        estimated_hours=40.0,
        depends_on=[task2.task_id] if task2 else [],
        category="开发",
    )

    print("\n📄 生成 Markdown 任务清单:")
    print("-" * 60)
    print(manager.export_to_markdown(tasklist.tasklist_id))

    next_task = manager.get_next_task(tasklist.tasklist_id)
    if next_task:
        print(f"\n🎯 下一个任务: {next_task.title} (分配给: {next_task.assigned_agent})")

    shutil.rmtree("./test_tasklists", ignore_errors=True)
    print("\n✅ 演示完成")
