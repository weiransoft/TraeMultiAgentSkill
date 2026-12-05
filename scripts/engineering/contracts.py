#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""融合工程的轻量数据契约。

本模块只依赖 Python 标准库，不导入 autonomous、workflow、dispatcher 或任何
插件，避免 evidence/review 与现有控制器之间形成循环依赖。Python 3.8 可直接
使用；所有时间均保存为带时区的 ISO-8601 字符串，路径在边界处转换为 Path。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence


SCHEMA_VERSION = 1
MAX_OUTPUT_BYTES = 2 * 1024 * 1024

# 与 ENGINEERING_FUSION_ARCHITECTURE.md §5.2 的冻结码表一致。
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_STOP_WHEN = 3
EXIT_WAITING = 4
EXIT_CANCELLED = 130

# 语义化别名，供不同调用方按既有命名习惯引用同一冻结码表。
EXIT_SUCCESS = EXIT_OK
EXIT_FAILURE = EXIT_FAILED
EXIT_USAGE_ERROR = EXIT_USAGE
EXIT_NEEDS_INFO = EXIT_WAITING
EXIT_WAITING_FOR_USER = EXIT_WAITING
EXIT_USER_CANCELLED = EXIT_CANCELLED

# 证据状态采用封闭集合。needs_info 是等待信息，不是测试通过。
EVIDENCE_STATUSES = frozenset(
    {"passed", "failed", "skipped", "error", "needs_info"}
)
REVIEW_SEVERITIES = frozenset({"P0", "P1", "P2", "P3"})
REVIEW_CONFIDENCES = frozenset({"high", "medium", "low"})
REVIEW_TYPES = frozenset({"spec", "standards"})
AXIS_STATUSES = frozenset(
    {"passed", "failed", "unverifiable", "na_pending", "not_applicable"}
)
VERDICT_STATUSES = frozenset(
    {
        "passed",
        "passed_with_approved_na",
        "waiting_for_user",
        "failed",
        "unverifiable",
    }
)
DIMENSION_STATUSES = frozenset({"pass", "fail", "unverifiable"})

_COMPONENT_FORBIDDEN = frozenset({".", "..", ""})
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


def utc_now() -> str:
    """返回秒级精度的 UTC ISO 时间，供证据和 verdict 统一使用。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_component(value: str, name: str = "path component") -> str:
    """校验 will 直接拼入证据目录的单个路径组件。

    除架构明确禁止的 ``/``、``..`` 和 NUL 外，也拒绝反斜杠与空字符串。
    反斜杠在 POSIX 上不是分隔符，但为了让同一份证据在 Windows 上不产生
    歧义，这里统一按路径分隔符处理。
    """
    if value is None:
        raise ValueError("%s 不能为空" % name)
    text = str(value)
    if (
        text in _COMPONENT_FORBIDDEN
        or "/" in text
        or "\\" in text
        or "\x00" in text
    ):
        raise ValueError("非法 %s：%r" % (name, text))
    return text


def normalize_repository_path(path: str, *, allow_empty: bool = False) -> str:
    """规范化仓库相对路径并拒绝绝对路径、 traversal 与 .git。

    该函数只做词法规范化，不访问文件系统。符号链接逃逸由 review/evidence
    在真正读取或复制文件时通过 realpath 再检查。返回值统一使用 ``/``。
    """
    if path is None:
        if allow_empty:
            return ""
        raise ValueError("仓库路径不能为空")
    text = str(path).strip().replace("\\", "/")
    if not text:
        if allow_empty:
            return ""
        raise ValueError("仓库路径不能为空")
    if "\x00" in text:
        raise ValueError("仓库路径包含 NUL：%r" % path)
    if text.startswith("/") or re.match(r"^[A-Za-z]:/", text):
        raise ValueError("仓库路径必须是相对路径：%r" % path)

    parts: List[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError("仓库路径禁止包含 ..：%r" % path)
        if part == ".git" or part.startswith(".git/"):
            raise ValueError("禁止访问 .git 内部路径：%r" % path)
        parts.append(part)
    normalized = "/".join(parts)
    if not normalized and not allow_empty:
        raise ValueError("仓库路径规范化后为空：%r" % path)
    return normalized


def normalize_sha(value: Optional[str]) -> str:
    """校验非空 SHA-1/SHA-256；空值在非 Git 模式中由调用方显式转为 None。"""
    text = (value or "").strip()
    if text and not _SHA_RE.match(text):
        raise ValueError("非法 Git commit SHA：%r" % value)
    return text.lower()


def _string_list(value: Any) -> List[str]:
    """把适配器中的 questions 等宽松输入转换为字符串列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, Iterable):
        return [str(item) for item in value if str(item).strip()]
    return [str(value)]


@dataclass
class RunContext:
    """一次运行的统一上下文，整个生命周期只使用一个 run_id。"""

    run_id: str
    run_dir: Path
    project_root: Path
    tasklist_id: str = ""
    base_sha: str = ""
    mode: str = "autonomous"
    evidence_dir: Optional[Path] = None
    objective: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.run_id = safe_component(self.run_id, "run_id")
        self.run_dir = Path(self.run_dir).expanduser().resolve()
        self.project_root = Path(self.project_root).expanduser().resolve()
        if not self.project_root.is_dir():
            raise ValueError("project_root 不是目录：%s" % self.project_root)
        self.base_sha = normalize_sha(self.base_sha)
        if self.evidence_dir is None:
            self.evidence_dir = self.run_dir / "evidence"
        else:
            self.evidence_dir = Path(self.evidence_dir).expanduser().resolve()

    def for_attempt(
        self,
        task_id: str,
        attempt_id: str,
        lease_token: str = "",
        iter_index: int = 0,
    ) -> "AttemptContext":
        """派生任务尝试上下文；不会重新生成 run_id。"""
        return AttemptContext(
            run_id=self.run_id,
            run_dir=self.run_dir,
            project_root=self.project_root,
            tasklist_id=self.tasklist_id,
            base_sha=self.base_sha,
            objective=self.objective,
            task_id=task_id,
            attempt_id=attempt_id,
            lease_token=lease_token,
            iter_index=iter_index,
        )


@dataclass
class AttemptContext:
    """单个任务的一次执行尝试，关联 lease 与迭代轮次。"""

    run_id: str
    run_dir: Path
    project_root: Path
    task_id: str
    attempt_id: str
    tasklist_id: str = ""
    base_sha: str = ""
    lease_token: str = ""
    iter_index: int = 0
    objective: str = ""
    evidence_dir: Optional[Path] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.run_id = safe_component(self.run_id, "run_id")
        self.task_id = safe_component(self.task_id, "task_id")
        self.attempt_id = safe_component(self.attempt_id, "attempt_id")
        self.run_dir = Path(self.run_dir).expanduser().resolve()
        self.project_root = Path(self.project_root).expanduser().resolve()
        self.base_sha = normalize_sha(self.base_sha)
        if self.evidence_dir is None:
            self.evidence_dir = self.run_dir / "evidence"
        else:
            self.evidence_dir = Path(self.evidence_dir).resolve()


@dataclass
class AgentCallResult:
    """Gateway 调用的统一结果。

    ``success`` 只表示调用链路是否成功，绝不表示代码、测试或评审通过。
    ``metadata`` 保留 platform 等适配字段，便于审计而不丢失旧适配器信息。
    """

    success: bool = False
    output: str = ""
    error: str = ""
    request_id: str = ""
    timed_out: bool = False
    status: str = ""
    questions: List[str] = field(default_factory=list)
    started_at: str = ""
    ended_at: str = ""
    duration_sec: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.success = bool(self.success)
        if self.output is None:
            self.output = ""
        elif isinstance(self.output, (Mapping, list, tuple)):
            # 等价 gateway 可直接返回已解析 JSON 对象；统一序列化后再
            # 交给严格解析器，避免 str(dict) 的单引号表示无法解析。
            self.output = json.dumps(
                self.output, ensure_ascii=False, sort_keys=True, default=str
            )
        else:
            self.output = str(self.output)
        self.error = "" if self.error is None else str(self.error)
        self.request_id = "" if self.request_id is None else str(self.request_id)
        self.timed_out = bool(self.timed_out)
        self.questions = _string_list(self.questions)
        if not self.status:
            if self.timed_out:
                self.status = "timeout"
            elif self.questions:
                self.status = "needs_info"
            elif self.success:
                self.status = "completed"
            else:
                self.status = "error"

    @classmethod
    def from_adapter(cls, result: Any) -> "AgentCallResult":
        """从字典、现有适配器对象或 AgentCallResult 构造统一结果。

        旧 HostLLMBridge 使用 ``timeout`` 表示超时，这里同时接受
        ``timed_out`` 与 ``timeout``。未知字段全部进入 metadata，避免丢失
        reviewer、平台或执行标识。
        """
        if isinstance(result, cls):
            return result
        if result is None:
            return cls(success=False, error="gateway 返回空结果")

        known = {
            "success",
            "output",
            "error",
            "request_id",
            "timed_out",
            "timeout",
            "status",
            "questions",
            "started_at",
            "ended_at",
            "duration_sec",
        }
        if isinstance(result, Mapping):
            data = dict(result)
            getter = data.get
        else:
            data = {}
            for item in dir(result):
                if item.startswith("_"):
                    continue
                try:
                    value = getattr(result, item)
                except Exception:
                    continue
                if not callable(value):
                    data[item] = value

            def getter(name: str, default: Any = None) -> Any:
                return data.get(name, default)

        timed_out = bool(getter("timed_out", False) or getter("timeout", False))
        questions = getter("questions", None)
        if questions is None:
            questions = getter("needs_info", None)
        success = bool(getter("success", False))
        error_value = getter("error", "")
        if error_value is not None and not isinstance(error_value, str):
            error_value = str(error_value)
        metadata = {key: value for key, value in data.items() if key not in known}
        return cls(
            success=success,
            output=getter("output", "") or "",
            error=error_value or "",
            request_id=str(getter("request_id", "") or ""),
            timed_out=timed_out,
            status=str(getter("status", "") or ""),
            questions=questions or [],
            started_at=str(getter("started_at", "") or ""),
            ended_at=str(getter("ended_at", "") or ""),
            duration_sec=float(getter("duration_sec", 0.0) or 0.0),
            metadata=metadata,
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class EvidenceRecord:
    """单条证据的索引元数据，输出正文保存在独立文件中。"""

    run_id: str
    status: str
    evidence_id: str = ""
    sequence: int = 0
    schema_version: int = SCHEMA_VERSION
    tasklist_id: str = ""
    task_id: str = ""
    attempt_id: str = ""
    lease_token: str = ""
    iter_index: int = 0
    stage: str = ""
    kind: str = ""
    summary: str = ""
    command: str = ""
    returncode: Optional[int] = None
    started_at: str = ""
    ended_at: str = ""
    duration_sec: float = 0.0
    created_at: str = field(default_factory=utc_now)
    output_path: str = ""
    output_sha256: str = ""
    output_size_bytes: int = 0
    original_output_bytes: int = 0
    truncated: bool = False
    skip_reason: str = ""
    error_type: str = ""
    findings: List[Dict[str, Any]] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    # 新记录由 EvidenceStore 使用每 run 随机密钥签名；空值仅用于旧数据兼容。
    integrity: str = ""

    def __post_init__(self) -> None:
        self.run_id = safe_component(self.run_id, "run_id")
        self.status = str(self.status or "").strip().lower()
        if self.status not in EVIDENCE_STATUSES:
            raise ValueError(
                "非法 evidence status=%r，允许：%s"
                % (self.status, sorted(EVIDENCE_STATUSES))
            )
        if self.status == "skipped" and not str(self.skip_reason).strip():
            raise ValueError("skipped 证据必须提供 skip_reason")
        if self.status == "error" and not str(self.error_type).strip():
            raise ValueError("error 证据必须提供 error_type")
        if self.sequence is not None and int(self.sequence) < 0:
            raise ValueError("evidence sequence 不能为负数")
        if self.returncode is not None:
            self.returncode = int(self.returncode)
        self.findings = list(self.findings or [])
        self.metadata = dict(self.metadata or {})

    @property
    def passed(self) -> bool:
        """只有显式 passed 才为 True；skipped/error/needs_info 均不放行。"""
        return self.status == "passed"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvidenceRecord":
        """从 JSON 字典恢复记录，并保留未知扩展字段。"""
        allowed = {item.name for item in fields(cls)}
        known = {key: value for key, value in data.items() if key in allowed}
        extras = {key: value for key, value in data.items() if key not in allowed}
        record = cls(**known)
        if extras:
            record.metadata.setdefault("extension_fields", {}).update(extras)
        return record


@dataclass
class ReviewFinding:
    """经 schema 校验的一条评审发现。"""

    review_type: str
    severity: str
    title: str = ""
    description: str = ""
    suggested_fix: str = ""
    category: str = ""
    finding_id: str = ""
    file: str = ""
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    evidence_refs: List[str] = field(default_factory=list)
    task_id: str = ""
    acceptance_criterion: str = ""
    confidence: str = "medium"
    rule_id: str = ""
    requirement_ids: List[str] = field(default_factory=list)
    dimension: str = ""
    gap_target: str = ""
    first_seen_round: int = 0
    status: str = "open"
    extra: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.review_type = str(self.review_type or "").strip().lower()
        if self.review_type not in REVIEW_TYPES:
            raise ValueError("review_type 只能是 spec/standards")
        self.severity = str(self.severity or "").strip().upper()
        if self.severity not in REVIEW_SEVERITIES:
            raise ValueError("severity 只能是 P0/P1/P2/P3")
        self.confidence = str(self.confidence or "").strip().lower()
        if self.confidence not in REVIEW_CONFIDENCES:
            raise ValueError("confidence 只能是 high/medium/low")
        self.evidence_refs = _string_list(self.evidence_refs)
        self.requirement_ids = _string_list(self.requirement_ids)
        if self.file:
            self.file = normalize_repository_path(self.file)
        for line_name in ("line_start", "line_end"):
            value = getattr(self, line_name)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise ValueError("%s 必须是正整数或 None" % line_name)
        if (
            self.line_start is not None
            and self.line_end is not None
            and self.line_end < self.line_start
        ):
            raise ValueError("line_end 不能小于 line_start")
        if self.severity in ("P0", "P1"):
            missing = []
            if not self.title.strip():
                missing.append("title")
            if not self.description.strip():
                missing.append("description")
            if not self.suggested_fix.strip():
                missing.append("suggested_fix")
            if not self.file and not self.evidence_refs:
                missing.append("file 或 evidence_refs")
            if missing:
                raise ValueError(
                    "%s 发现 %s 缺少：%s"
                    % (self.severity, self.finding_id or "<unknown>", "、".join(missing))
                )
        if self.status not in ("open", "fixed", "accepted"):
            raise ValueError("finding status 只能是 open/fixed/accepted")

    @property
    def blocking(self) -> bool:
        return self.severity in ("P0", "P1") and self.status == "open"

    def fingerprint(self) -> str:
        """生成跨轮稳定的 finding 指纹。

        文件路径去除 ``./`` 并统一分隔符；没有 file 时使用排序后的首个
        evidence_ref，确保“只能定位到证据”的 P0/P1 也能追踪。AC 非空时
        纳入摘要，避免不同验收项的同类问题被错误合并。
        """
        location = self.file
        if not location and self.evidence_refs:
            location = sorted(self.evidence_refs)[0]
        location = location.replace("\\", "/")
        while location.startswith("./"):
            location = location[2:]
        parts = [
            self.review_type,
            location,
            self.category.strip().lower(),
            re.sub(r"\s+", " ", self.title.strip()),
        ]
        if self.acceptance_criterion:
            parts.append(self.acceptance_criterion.strip())
        raw = "\x1f".join(parts)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["fingerprint"] = self.fingerprint()
        data["blocking"] = self.blocking
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReviewFinding":
        allowed = {item.name for item in fields(cls)}
        known = {key: value for key, value in data.items() if key in allowed}
        extras = {
            key: value
            for key, value in data.items()
            if key not in allowed and key not in ("fingerprint", "blocking")
        }
        # 未知字段（例如评审器自定义 rule_id）保存在 extra，既不因 schema
        # 演进丢失审计信息，也不把 fingerprint/blocking 等派生字段当作
        # 构造参数。调用方负责移除不可信的 status/first_seen_round。
        extra = dict(known.pop("extra", {}) or {})
        extra.update(extras)
        if extra:
            known["extra"] = extra
        return cls(**known)


@dataclass
class ReviewBundle:
    """一次评审使用的不可变 diff 清单及其定位信息。"""

    bundle_id: str
    run_id: str
    diff_hash: str
    base: Dict[str, Any] = field(default_factory=dict)
    head: Dict[str, Any] = field(default_factory=dict)
    merge_base: Optional[str] = None
    task_ids: List[str] = field(default_factory=list)
    attempt_id: str = ""
    round: int = 1
    tracked: Dict[str, Any] = field(default_factory=dict)
    untracked: List[Dict[str, Any]] = field(default_factory=list)
    excluded: List[Dict[str, Any]] = field(default_factory=list)
    changed_paths: List[str] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now)
    warnings: List[str] = field(default_factory=list)
    status: str = "completed"
    reason: str = ""
    mode: str = "git"
    bundle_dir: str = ""
    run_dir: str = ""
    project_root: str = ""
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        self.bundle_id = safe_component(self.bundle_id, "bundle_id")
        self.run_id = safe_component(self.run_id, "run_id")
        self.diff_hash = str(self.diff_hash or "")
        if self.diff_hash and not re.match(r"^[0-9a-f]{64}$", self.diff_hash):
            raise ValueError("diff_hash 必须是 sha256 十六进制字符串")
        if self.round < 1:
            raise ValueError("review round 从 1 开始")
        if self.status not in ("completed", "unverifiable"):
            raise ValueError("bundle status 只能是 completed/unverifiable")
        if self.mode not in ("git", "non_git"):
            raise ValueError("bundle mode 只能是 git/non_git")
        self.task_ids = [safe_component(item, "task_id") for item in self.task_ids]
        self.warnings = [str(item) for item in self.warnings]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReviewBundle":
        allowed = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in allowed})


@dataclass
class ReviewVerdict:
    """双轴、D1-D6 与测试证据的最终聚合结论。"""

    run_id: str
    bundle_id: str
    diff_hash: str
    status: str
    overall_passed: bool = False
    verdict_id: str = ""
    schema_version: int = SCHEMA_VERSION
    round: int = 1
    exit_code: int = EXIT_FAILED
    error_code: str = ""
    blocking_count: int = 0
    dimension_blocking_count: int = 0
    p0_count: int = 0
    p1_count: int = 0
    p2_count: int = 0
    p3_count: int = 0
    axes: Dict[str, Any] = field(default_factory=dict)
    dimensions: List[Dict[str, Any]] = field(default_factory=list)
    test: Dict[str, Any] = field(default_factory=dict)
    findings: List[Dict[str, Any]] = field(default_factory=list)
    gaps: List[Dict[str, Any]] = field(default_factory=list)
    na_approvals: Dict[str, Any] = field(default_factory=dict)
    evidence_ids: List[str] = field(default_factory=list)
    summary: str = ""
    created_at: str = field(default_factory=utc_now)
    spec_hash: str = ""
    standards_hash: str = ""
    objective_hash: str = ""
    reused: bool = False
    reused_from: str = ""
    warning_count: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.run_id = safe_component(self.run_id, "run_id")
        if self.status not in VERDICT_STATUSES:
            raise ValueError("非法 review verdict status=%r" % self.status)
        self.exit_code = int(self.exit_code)
        self.overall_passed = bool(self.overall_passed)
        if self.overall_passed and self.status not in (
            "passed",
            "passed_with_approved_na",
        ):
            raise ValueError("只有 passed/passed_with_approved_na 可以 overall_passed")
        self.evidence_ids = _string_list(self.evidence_ids)

    @property
    def review_status(self) -> str:
        """兼容主控制器对 review_status 字段的读取命名。"""
        return self.status

    @property
    def gap_list(self) -> List[Dict[str, Any]]:
        """返回阻断/待处理缺口；非阻断 P2/P3 仍只出现在 findings。"""
        return self.gaps

    @property
    def axis_results(self) -> Dict[str, Any]:
        return self.axes

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["review_status"] = self.review_status
        data["gap_list"] = self.gap_list
        data["axis_results"] = self.axis_results
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReviewVerdict":
        allowed = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in allowed})


def exit_code_for_verdict(status: str) -> int:
    """把聚合状态映射为架构冻结的进程退出码。"""
    if status in ("passed", "passed_with_approved_na"):
        return EXIT_OK
    if status == "waiting_for_user":
        return EXIT_WAITING
    if status in ("failed", "unverifiable"):
        return EXIT_FAILED
    return EXIT_FAILED


def hash_text(text: str) -> str:
    """计算规范化文本的 sha256，供 spec/standards 版本比较。"""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def hash_json(value: Any) -> str:
    """以稳定、紧凑的 JSON 形式计算结构化输入哈希。"""
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


__all__ = [
    "SCHEMA_VERSION",
    "MAX_OUTPUT_BYTES",
    "EXIT_OK",
    "EXIT_FAILED",
    "EXIT_USAGE",
    "EXIT_STOP_WHEN",
    "EXIT_WAITING",
    "EXIT_CANCELLED",
    "EVIDENCE_STATUSES",
    "REVIEW_SEVERITIES",
    "REVIEW_CONFIDENCES",
    "REVIEW_TYPES",
    "AXIS_STATUSES",
    "VERDICT_STATUSES",
    "DIMENSION_STATUSES",
    "RunContext",
    "AttemptContext",
    "AgentCallResult",
    "EvidenceRecord",
    "ReviewFinding",
    "ReviewBundle",
    "ReviewVerdict",
    "utc_now",
    "safe_component",
    "normalize_repository_path",
    "normalize_sha",
    "exit_code_for_verdict",
    "hash_text",
    "hash_json",
]
