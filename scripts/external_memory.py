#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部记忆存储（v2.15）：scratchpad + artifacts + 共享状态 + 按需检索。

设计目标：
1. 替代"把全部历史/旧 tool_result 塞进 messages 再让 proxy 截断"的做法；
2. 已完成事项、文件结论、验证结果结构化落盘，上下文只保留轻量指针；
3. 每个子代理只读取当前任务的工作集（working set），需要细节时按需读取；
4. 并发安全：文件锁保护短事务，临时文件 + fsync + os.replace 原子写入。

存储布局::

    <root>/
    ├── .lock                  # O_CREAT|O_EXCL 短事务锁
    ├── state.json             # 共享运行态（revision 单调递增）
    ├── index.json             # 记忆索引（轻量指针，不含正文）
    ├── scratchpad.jsonl       # 追加式事件/笔记日志
    ├── artifacts/
    │   └── mem-<ts>-<uuid>.json
    └── agents/                # 由 context_brief 写入独立简报目录

依赖：仅 Python 标准库；可选复用 engineering.evidence.sanitize_text 做脱敏。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union


SCHEMA_VERSION = 1

# 允许的记忆类型；未知类型直接拒绝，避免索引里出现无法解释的数据。
MEMORY_KINDS = frozenset(
    {
        "note",
        "completion",
        "file_conclusion",
        "verification",
        "agent_result",
        "decision",
        "fact",
        "context_blob",
        "handoff",
    }
)

# memory_id 直接作为文件名组件，必须严格限制字符集以防路径穿越。
_MEMORY_ID_RE = re.compile(r"^mem-[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

# 单条记忆默认读取上限（字符）：避免按需读取时一次拉回超大输出。
DEFAULT_MAX_ITEM_CHARS = 2000

# 单条记忆落盘上限（字符）：超出时截断并显式标记，不伪装完整。
DEFAULT_MAX_STORE_CHARS = 200_000

# 摘要/标题长度上限，保证工作集与索引可控。
MAX_TITLE_CHARS = 300
MAX_SUMMARY_CHARS = 400

# 默认工作集条目数与 scratchpad 条数。
DEFAULT_WORKING_SET_LIMIT = 20
DEFAULT_SCRATCHPAD_LIMIT = 5

# 渲染工作集的字符上限，避免简报重新膨胀。
DEFAULT_WORKING_SET_RENDER_CHARS = 6000

LOCK_POLL_SECONDS = 0.02
LOCK_MAX_POLL_SECONDS = 0.25


class ExternalMemoryError(RuntimeError):
    """外部记忆操作失败的基础异常。"""


class MemoryPathError(ExternalMemoryError, ValueError):
    """memory_id / run_id / 路径非法（路径穿越或越界）。"""


class MemoryLockError(ExternalMemoryError):
    """在限定时间内未取得共享状态锁。"""


class MemoryCorruptionError(ExternalMemoryError):
    """索引、状态或记忆文件损坏；调用方必须显式处理，不能静默当空。"""


def utc_now() -> str:
    """返回秒级 UTC ISO 时间，与工程证据时间格式保持一致。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sanitize_text(text: Any) -> str:
    """写入共享状态前脱敏凭据。

    优先复用 engineering.evidence.sanitize_text；当脚本以独立模块被导入、
    尚未把 scripts 目录加入 sys.path 时退化为原文本，不影响记忆功能本身。
    """
    if text is None:
        return ""
    value = str(text)
    try:
        from engineering.evidence import sanitize_text  # 延迟导入避免循环依赖

        return sanitize_text(value)
    except Exception:
        return value


def _json_default(value: Any) -> Any:
    """JSON 序列化兜底：Path / set / bytes 转成可审计字符串。"""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return repr(value)


def _json_dumps(data: Any, *, compact: bool = False) -> str:
    """统一 JSON 序列化，禁止静默丢弃不可序列化对象。"""
    if compact:
        return json.dumps(
            data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=_json_default,
        )
    return json.dumps(
        data,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        default=_json_default,
    )


def _fsync_directory(path: Path) -> None:
    """尽力 fsync 目录，使 rename 目录项落盘；不支持的平台忽略。"""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_text(path: Union[str, Path], text: str) -> Path:
    """原子写文本：唯一临时文件 + flush + fsync + os.replace。

    Args:
        path: 目标文件路径（父目录不存在时自动创建）
        text: 待写入的完整文本内容

    Returns:
        Path: 目标路径
    """
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = -1
    temp_name = ""
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=".%s.tmp.%d." % (target.name, os.getpid()),
            suffix=".tmp",
            dir=str(target.parent),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
        temp_name = ""
        _fsync_directory(target.parent)
        return target
    except Exception:
        if fd >= 0:
            os.close(fd)
        if temp_name:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
        raise


def atomic_write_json(path: Union[str, Path], data: Any) -> Path:
    """原子写 JSON（带换行）。"""
    return atomic_write_text(path, _json_dumps(data) + "\n")


def read_json(path: Union[str, Path]) -> Any:
    """读取 UTF-8 JSON；文件损坏时直接抛出异常，不返回假数据。"""
    with Path(path).expanduser().open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _normalize_run_id(run_id: str) -> str:
    """校验 run_id 作为目录组件的安全性（禁止路径分隔符与穿越）。"""
    text = str(run_id or "").strip()
    if not text:
        return ""
    if (
        text in (".", "..")
        or "/" in text
        or "\\" in text
        or "\x00" in text
        or len(text) > 128
    ):
        raise MemoryPathError("非法 run_id：%r" % (run_id,))
    return text


def _normalize_task_id(task_id: Any) -> str:
    """任务 ID 仅作为 JSON 字段，不拼接路径；仅做长度与空白规范化。"""
    return str(task_id or "").strip()[:200]


def _normalize_tags(tags: Optional[Iterable[Any]]) -> List[str]:
    """去重并规范化标签列表。"""
    result: List[str] = []
    for item in tags or []:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _normalize_refs(refs: Optional[Iterable[Any]]) -> List[str]:
    """去重并规范化引用列表（evidence_id / 文件路径等）。"""
    result: List[str] = []
    for item in refs or []:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _collapse_text(text: Any, limit: int) -> str:
    """压缩空白并截断，用于 title/summary 等短字段。"""
    value = " ".join(str(text or "").split()).strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def _tokenize(text: str) -> set:
    """确定性分词：英文/数字按词，中文按单字 + 双字组合。

    不依赖第三方分词库，保证离线可复现；用于检索排序的基础特征。
    """
    lower = str(text or "").lower()
    tokens = set(re.findall(r"[a-z0-9_./:-]+", lower))
    for run in re.findall(r"[\u4e00-\u9fff]+", lower):
        tokens.update(run)
        for index in range(len(run) - 1):
            tokens.add(run[index : index + 2])
    return tokens


@dataclass
class MemoryRecord:
    """单条外部记忆的完整结构（对应 artifacts/<memory_id>.json）。"""

    schema_version: int = SCHEMA_VERSION
    memory_id: str = ""
    kind: str = "note"
    run_id: str = ""
    task_id: str = ""
    title: str = ""
    summary: str = ""
    content: str = ""
    content_format: str = "text"
    tags: List[str] = field(default_factory=list)
    refs: List[str] = field(default_factory=list)
    chars: int = 0
    original_chars: int = 0
    truncated: bool = False
    sha256: str = ""
    created_at: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """返回可 JSON 序列化的完整字典。"""
        return asdict(self)

    def to_pointer(self) -> Dict[str, Any]:
        """返回轻量指针（不含正文），用于索引、工作集与检索结果。"""
        return {
            "memory_id": self.memory_id,
            "kind": self.kind,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "title": self.title,
            "summary": self.summary,
            "tags": list(self.tags),
            "refs": list(self.refs),
            "chars": self.chars,
            "original_chars": self.original_chars,
            "truncated": self.truncated,
            "sha256": self.sha256,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MemoryRecord":
        """从 JSON 字典恢复记录；忽略未知字段避免前向兼容崩溃。"""
        allowed = set(cls.__dataclass_fields__.keys())
        payload = {key: value for key, value in dict(data or {}).items() if key in allowed}
        return cls(**payload)


class ExternalMemoryStore:
    """绑定单个共享状态目录的外部记忆存储器。

    线程/进程安全边界：同一 root 下的所有写入通过 `.lock` 短事务串行化；
    artifact 文件使用唯一 ID，不需要锁即可安全写入。
    """

    def __init__(
        self,
        root: Union[str, Path],
        *,
        run_id: str = "",
        project_root: Optional[Union[str, Path]] = None,
        max_item_chars: int = DEFAULT_MAX_ITEM_CHARS,
        max_store_chars: int = DEFAULT_MAX_STORE_CHARS,
        lock_timeout_sec: float = 10.0,
    ) -> None:
        """初始化外部记忆目录。

        Args:
            root: 共享状态目录；相对路径在提供 project_root 时相对其解析
            run_id: 运行时 ID（可空；非空时校验安全作为子目录名）
            project_root: 项目根目录（仅用于解析相对 root）
            max_item_chars: get() 默认读取上限（字符）
            max_store_chars: 单条 artifact 落盘上限（字符）
            lock_timeout_sec: 获取文件锁的超时时间（秒）
        """
        root_value = Path(str(root)).expanduser()
        if not root_value.is_absolute() and project_root is not None:
            root_value = Path(str(project_root)).expanduser() / root_value
        self.root = root_value.resolve()
        self.run_id = _normalize_run_id(run_id)
        if max_item_chars < 0:
            raise ValueError("max_item_chars 不能为负数")
        if max_store_chars < 1024:
            raise ValueError("max_store_chars 至少为 1024，避免截断标记无法保存")
        self.max_item_chars = int(max_item_chars)
        self.max_store_chars = int(max_store_chars)
        self.lock_timeout_sec = float(lock_timeout_sec)

        self.artifacts_dir = self.root / "artifacts"
        self.index_path = self.root / "index.json"
        self.state_path = self.root / "state.json"
        self.scratchpad_path = self.root / "scratchpad.jsonl"
        self.lock_path = self.root / ".lock"
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ #
    # 锁与底层读写                                                        #
    # ------------------------------------------------------------------ #

    @contextmanager
    def _lock(self) -> Iterator[None]:
        """短事务文件锁：O_CREAT|O_EXCL 创建，带超时退避，退出时释放。

        不自动删除"看起来陈旧"的锁文件：无法确认持有者是否存活时删除锁
        会破坏互斥保证，超时必须显式失败并报告锁路径。
        """
        self.root.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(0.05, self.lock_timeout_sec)
        wait = LOCK_POLL_SECONDS
        while True:
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise MemoryLockError(
                        "无法在 %.1fs 内取得外部记忆锁：%s；若确认无并发进程可人工清理"
                        % (self.lock_timeout_sec, self.lock_path)
                    )
                time.sleep(wait)
                wait = min(LOCK_MAX_POLL_SECONDS, wait * 1.5)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("%d\n%s\n" % (os.getpid(), utc_now()))
            yield
        finally:
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass

    def _artifact_path(self, memory_id: str) -> Path:
        """校验 memory_id 并返回 artifact 绝对路径。"""
        if not isinstance(memory_id, str) or not _MEMORY_ID_RE.match(memory_id):
            raise MemoryPathError("非法 memory_id：%r" % (memory_id,))
        path = (self.artifacts_dir / ("%s.json" % memory_id)).resolve()
        if path.parent != self.artifacts_dir.resolve():
            raise MemoryPathError("memory_id 越出 artifacts 目录：%r" % (memory_id,))
        return path

    def _new_memory_id(self) -> str:
        """生成安全且唯一的 memory_id（时间戳 + 短 UUID）。"""
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        return "mem-%s-%s" % (timestamp, uuid.uuid4().hex[:10])

    def _load_index(self) -> List[Dict[str, Any]]:
        """读取索引；文件不存在返回空列表，损坏则显式抛错。"""
        if not self.index_path.exists():
            return []
        try:
            data = read_json(self.index_path)
        except (OSError, ValueError) as exc:
            raise MemoryCorruptionError("index.json 无法解析：%s" % exc) from exc
        if not isinstance(data, dict) or not isinstance(data.get("records"), list):
            raise MemoryCorruptionError("index.json 结构非法：缺少 records 列表")
        return [item for item in data["records"] if isinstance(item, dict)]

    def _save_index(self, records: List[Dict[str, Any]]) -> None:
        """原子写索引（调用方必须在锁内）。"""
        atomic_write_json(
            self.index_path,
            {
                "schema_version": SCHEMA_VERSION,
                "run_id": self.run_id,
                "updated_at": utc_now(),
                "records": records,
            },
        )

    # ------------------------------------------------------------------ #
    # 写入公共 API                                                        #
    # ------------------------------------------------------------------ #

    def put(
        self,
        kind: str,
        title: str,
        content: Any,
        *,
        task_id: str = "",
        summary: str = "",
        tags: Optional[Iterable[Any]] = None,
        refs: Optional[Iterable[Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        memory_id: Optional[str] = None,
    ) -> MemoryRecord:
        """写入一条结构化记忆并登记索引。

        Args:
            kind: 记忆类型，必须属于 MEMORY_KINDS
            title: 标题（有界）
            content: 正文；字符串直接保存，其他对象序列化为 JSON 文本
            task_id: 归属任务（工作集按此过滤）
            summary: 摘要；为空时取正文前 400 字符
            tags: 标签列表
            refs: 引用的 evidence_id / 文件路径等
            metadata: 附加元数据
            memory_id: 指定 ID（仅测试/迁移使用；默认自动生成）

        Returns:
            MemoryRecord: 已写入的完整记录
        """
        kind_text = str(kind or "").strip().lower()
        if kind_text not in MEMORY_KINDS:
            raise ValueError(
                "未知记忆类型 %r，允许：%s" % (kind, sorted(MEMORY_KINDS))
            )
        if isinstance(content, (dict, list, tuple)):
            serialized = _json_dumps(content)
            content_format = "json"
        elif isinstance(content, bytes):
            serialized = content.decode("utf-8", errors="replace")
            content_format = "text"
        else:
            serialized = "" if content is None else str(content)
            content_format = "text"
        # 写入前脱敏，避免凭据进入共享状态文件。
        serialized = _sanitize_text(serialized)
        original_chars = len(serialized)
        truncated = False
        if original_chars > self.max_store_chars:
            marker = "\n[已截断：原文 %d 字符，落盘上限 %d 字符]" % (
                original_chars,
                self.max_store_chars,
            )
            serialized = serialized[: max(0, self.max_store_chars - len(marker))] + marker
            truncated = True

        normalized_task = _normalize_task_id(task_id)
        summary_source = summary or serialized
        record = MemoryRecord(
            schema_version=SCHEMA_VERSION,
            memory_id=memory_id or self._new_memory_id(),
            kind=kind_text,
            run_id=self.run_id,
            task_id=normalized_task,
            title=_sanitize_text(_collapse_text(title or kind_text, MAX_TITLE_CHARS)),
            summary=_sanitize_text(_collapse_text(summary_source, MAX_SUMMARY_CHARS)),
            content=serialized,
            content_format=content_format,
            tags=_normalize_tags(tags),
            refs=_normalize_refs(refs),
            chars=len(serialized),
            original_chars=original_chars,
            truncated=truncated,
            sha256=hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
            created_at=utc_now(),
            metadata=dict(metadata or {}),
        )
        # 1. 先写唯一 artifact 文件（无需锁；失败时索引不会引用半截记录）
        path = self._artifact_path(record.memory_id)
        atomic_write_json(path, record.to_dict())
        # 2. 再在锁内更新索引
        with self._lock():
            records = self._load_index()
            records.append(record.to_pointer())
            self._save_index(records)
        return record

    def append_scratchpad(
        self,
        text: str,
        *,
        task_id: str = "",
        role: str = "",
        tags: Optional[Iterable[Any]] = None,
        refs: Optional[Iterable[Any]] = None,
    ) -> Dict[str, Any]:
        """向 scratchpad.jsonl 追加一条事件/笔记。

        锁内读取当前行数计算 seq，写入后 fsync，保证并发追加序号唯一。

        Returns:
            Dict: 写入的完整事件对象（含 seq）
        """
        content = _sanitize_text(text).strip()
        if not content:
            raise ValueError("scratchpad 内容不能为空")
        with self._lock():
            existing = 0
            if self.scratchpad_path.exists():
                try:
                    existing = sum(
                        1
                        for line in self.scratchpad_path.read_text(
                            encoding="utf-8"
                        ).splitlines()
                        if line.strip()
                    )
                except OSError as exc:
                    raise MemoryCorruptionError(
                        "scratchpad.jsonl 读取失败：%s" % exc
                    ) from exc
            event = {
                "schema_version": SCHEMA_VERSION,
                "seq": existing + 1,
                "ts": utc_now(),
                "run_id": self.run_id,
                "task_id": _normalize_task_id(task_id),
                "role": str(role or "").strip()[:80],
                "text": content[:4000],
                "tags": _normalize_tags(tags),
                "refs": _normalize_refs(refs),
            }
            line = _json_dumps(event, compact=True) + "\n"
            self.scratchpad_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.scratchpad_path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            _fsync_directory(self.scratchpad_path.parent)
        return event

    def record_completion(
        self,
        task_id: str,
        summary: str,
        *,
        artifacts: Optional[Sequence[Any]] = None,
        verification: Optional[Dict[str, Any]] = None,
        agent_type: str = "",
        tags: Optional[Iterable[Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> MemoryRecord:
        """记录任务完成事项，并更新共享状态中的已完成任务列表。"""
        normalized_task = _normalize_task_id(task_id)
        body = {
            "task_id": normalized_task,
            "summary": str(summary or "").strip(),
            "artifacts": [str(item) for item in (artifacts or [])],
            "verification": dict(verification or {}),
            "agent_type": str(agent_type or ""),
        }
        record = self.put(
            "completion",
            "完成 %s" % (normalized_task or "任务"),
            body,
            task_id=normalized_task,
            summary=summary,
            tags=["completion", agent_type, *(tags or [])],
            refs=body["artifacts"],
            metadata=metadata,
        )
        state = self.get_state()
        completed = list(state.get("completed_tasks") or [])
        if normalized_task and normalized_task not in completed:
            completed.append(normalized_task)
        self.update_state(
            completed_tasks=completed,
            last_memory_id=record.memory_id,
        )
        return record

    def record_file_conclusion(
        self,
        path: str,
        conclusion: str,
        *,
        task_id: str = "",
        line_refs: Optional[Sequence[Any]] = None,
        sha256: str = "",
        tags: Optional[Iterable[Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> MemoryRecord:
        """记录对某个文件的结论（位置证据 + 摘要 + 可选文件哈希）。"""
        normalized_path = str(path or "").strip()
        if not normalized_path:
            raise ValueError("文件路径不能为空")
        body = {
            "path": normalized_path,
            "conclusion": str(conclusion or "").strip(),
            "line_refs": [str(item) for item in (line_refs or [])],
            "sha256": str(sha256 or ""),
        }
        record = self.put(
            "file_conclusion",
            "文件结论 %s" % normalized_path,
            body,
            task_id=task_id,
            summary=conclusion,
            tags=["file_conclusion", *(tags or [])],
            refs=[normalized_path],
            metadata=metadata,
        )
        self.update_state(
            last_memory_id=record.memory_id,
            last_file_conclusion={
                "path": normalized_path,
                "task_id": _normalize_task_id(task_id),
                "memory_id": record.memory_id,
            },
        )
        return record

    def record_verification(
        self,
        task_id: str,
        command: str,
        status: str,
        *,
        summary: str = "",
        evidence_id: str = "",
        returncode: Optional[int] = None,
        tags: Optional[Iterable[Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> MemoryRecord:
        """记录一次验证结果（测试/Lint/门禁），并与 evidence_id 关联。"""
        status_text = str(status or "").strip().lower()
        if not status_text:
            raise ValueError("验证状态不能为空")
        body = {
            "task_id": _normalize_task_id(task_id),
            "command": str(command or "").strip(),
            "status": status_text,
            "returncode": returncode,
            "evidence_id": str(evidence_id or "").strip(),
            "summary": str(summary or "").strip(),
        }
        refs = [item for item in (evidence_id, command) if item]
        record = self.put(
            "verification",
            "验证 %s: %s" % (_normalize_task_id(task_id) or "run", status_text),
            body,
            task_id=task_id,
            summary=summary or ("%s -> %s" % (command, status_text)),
            tags=["verification", status_text, *(tags or [])],
            refs=refs,
            metadata=metadata,
        )
        self.update_state(
            last_verification={
                "task_id": _normalize_task_id(task_id),
                "status": status_text,
                "memory_id": record.memory_id,
                "evidence_id": str(evidence_id or ""),
            },
            last_memory_id=record.memory_id,
        )
        return record

    # ------------------------------------------------------------------ #
    # 读取/检索/工作集                                                    #
    # ------------------------------------------------------------------ #

    def get(self, memory_id: str, *, max_chars: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """按 ID 读取单条记忆。

        Args:
            memory_id: 目标记忆 ID
            max_chars: 返回正文最大字符数；None 使用默认上限，0 表示返回完整正文

        Returns:
            记忆字典；不存在返回 None。超出上限时正文截断并带 truncated_in_view /
            full_chars / full_path 字段，调用方可显式用 max_chars=0 读取完整内容。
        """
        path = self._artifact_path(memory_id)
        if not path.is_file():
            return None
        try:
            data = read_json(path)
        except (OSError, ValueError) as exc:
            raise MemoryCorruptionError("记忆文件损坏 %s: %s" % (path, exc)) from exc
        if not isinstance(data, dict):
            raise MemoryCorruptionError("记忆文件结构非法：%s" % path)
        record = MemoryRecord.from_dict(data)
        result = record.to_dict()
        result["path"] = str(path)
        limit = self.max_item_chars if max_chars is None else int(max_chars)
        content = str(result.get("content") or "")
        result["full_chars"] = len(content)
        if limit > 0 and len(content) > limit:
            result["content"] = content[:limit] + (
                "\n[读取已截断：共 %d 字符，当前上限 %d；如需完整内容请使用 --max-chars 0]"
                % (len(content), limit)
            )
            result["truncated_in_view"] = True
        else:
            result["truncated_in_view"] = False
        return result

    def list_records(
        self,
        *,
        task_id: Optional[str] = None,
        kinds: Optional[Iterable[str]] = None,
        tags: Optional[Iterable[str]] = None,
        limit: int = 0,
    ) -> List[Dict[str, Any]]:
        """按过滤条件列出记忆指针（按时间倒序，不含正文）。"""
        with self._lock():
            records = self._load_index()
        result = self._filter_pointers(
            records, task_id=task_id, kinds=kinds, tags=tags
        )
        result.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        if limit and limit > 0:
            result = result[:limit]
        return result

    def _filter_pointers(
        self,
        records: List[Dict[str, Any]],
        *,
        task_id: Optional[str] = None,
        kinds: Optional[Iterable[str]] = None,
        tags: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """对索引指针应用 task_id / kind / tag 过滤。"""
        kind_set = {str(item).strip().lower() for item in (kinds or []) if str(item).strip()}
        tag_set = {str(item).strip() for item in (tags or []) if str(item).strip()}
        task_filter = None if task_id is None else _normalize_task_id(task_id)
        result: List[Dict[str, Any]] = []
        for item in records:
            if task_filter:
                if str(item.get("task_id") or "") != task_filter:
                    continue
            if kind_set and str(item.get("kind") or "").lower() not in kind_set:
                continue
            if tag_set:
                item_tags = {str(tag) for tag in (item.get("tags") or [])}
                if not tag_set.issubset(item_tags):
                    continue
            result.append(dict(item))
        return result

    def search(
        self,
        query: str = "",
        *,
        kinds: Optional[Iterable[str]] = None,
        tags: Optional[Iterable[str]] = None,
        task_id: Optional[str] = None,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """确定性检索：基于标题/标签/摘要的词元重叠打分，轻量指针返回。

        Args:
            query: 查询文本（为空时返回最新记录）
            kinds: 限定记忆类型
            tags: 限定必须同时包含的标签
            task_id: 限定任务
            limit: 返回条数上限

        Returns:
            指针列表，每项附加 score 与 preview
        """
        records = self.list_records(task_id=task_id, kinds=kinds, tags=tags)
        query_tokens = _tokenize(query)
        scored: List[Tuple[int, Dict[str, Any]]] = []
        for item in records:
            if not query_tokens:
                score = 0
            else:
                title_tokens = _tokenize(str(item.get("title") or ""))
                tag_tokens = _tokenize(" ".join(str(tag) for tag in item.get("tags") or []))
                summary_tokens = _tokenize(str(item.get("summary") or ""))
                score = 0
                for token in query_tokens:
                    if token in title_tokens:
                        score += 4
                    if token in tag_tokens:
                        score += 3
                    if token in summary_tokens:
                        score += 2
                if not score:
                    # 精确子串命中（中文连续词）补充 2 分
                    lowered = " ".join(
                        str(item.get(key) or "") for key in ("title", "summary", "tags")
                    ).lower()
                    if str(query or "").strip().lower() in lowered:
                        score += 2
                if score <= 0:
                    continue
            pointer = dict(item)
            pointer["score"] = score
            pointer["preview"] = _collapse_text(item.get("summary") or "", 300)
            scored.append((score, pointer))
        # 分数降序；同分按 created_at 倒序（新记录优先）
        scored.sort(
            key=lambda pair: (pair[0], str(pair[1].get("created_at") or "")),
            reverse=True,
        )
        result = [pointer for _, pointer in scored]
        if limit and limit > 0:
            result = result[:limit]
        return result

    def working_set(
        self,
        task_id: str = "",
        *,
        limit: int = DEFAULT_WORKING_SET_LIMIT,
        include_scratchpad: bool = True,
        scratchpad_limit: int = DEFAULT_SCRATCHPAD_LIMIT,
    ) -> Dict[str, Any]:
        """返回当前任务的工作集（轻量指针 + 共享状态快照）。

        指定 task_id 时只包含该任务的记忆，避免跨任务污染；task_id 为空时
        返回最近记录（scope=recent），用于规划阶段等尚无具体任务的场景。
        """
        normalized_task = _normalize_task_id(task_id)
        state = self.get_state()
        max_entries = max(1, int(limit))
        all_pointers = self.list_records(limit=0)
        if normalized_task:
            entries = [
                item
                for item in all_pointers
                if str(item.get("task_id") or "") == normalized_task
            ][:max_entries]
        else:
            entries = all_pointers[:max_entries]
        compact_entries = []
        for item in entries:
            pointer = dict(item)
            pointer["preview"] = _collapse_text(item.get("summary") or "", 300)
            compact_entries.append(pointer)
        scratchpad: List[Dict[str, Any]] = []
        if include_scratchpad:
            try:
                all_events = self.list_scratchpad(
                    task_id=normalized_task or None,
                    limit=max(1, int(scratchpad_limit)),
                )
                scratchpad = [
                    {
                        "seq": event.get("seq"),
                        "ts": event.get("ts"),
                        "task_id": event.get("task_id", ""),
                        "role": event.get("role"),
                        "text": _collapse_text(event.get("text") or "", 300),
                    }
                    for event in all_events
                ]
            except MemoryCorruptionError:
                scratchpad = []
        state_view = {
            key: state.get(key)
            for key in (
                "phase",
                "current_task_id",
                "current_agent",
                "last_memory_id",
                "completed_tasks",
                "blocked",
                "decisions",
                "last_verification",
                "last_file_conclusion",
            )
            if key in state
        }
        # 严格任务隔离：其他任务的 last_* 指针不得出现在当前任务工作集里。
        if normalized_task:
            for key in ("last_verification", "last_file_conclusion", "last_agent"):
                value = state_view.get(key)
                if isinstance(value, dict):
                    owner = _normalize_task_id(value.get("task_id"))
                    if owner and owner != normalized_task:
                        state_view.pop(key, None)
            if state.get("last_memory_id"):
                owner = next(
                    (
                        item
                        for item in all_pointers
                        if item.get("memory_id") == state.get("last_memory_id")
                    ),
                    None,
                )
                if owner is not None and str(owner.get("task_id") or "") not in (
                    "",
                    normalized_task,
                ):
                    state_view.pop("last_memory_id", None)
        return {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.run_id,
            "task_id": normalized_task,
            "scope": "task" if normalized_task else "recent",
            "state": state_view,
            "entries": compact_entries,
            "scratchpad": scratchpad,
        }

    def render_working_set(
        self,
        working: Optional[Dict[str, Any]] = None,
        *,
        max_chars: int = DEFAULT_WORKING_SET_RENDER_CHARS,
    ) -> str:
        """把工作集渲染为紧凑 Markdown（有界），供子代理 prompt 直接使用。"""
        data = working if working is not None else self.working_set()
        lines: List[str] = []
        state = data.get("state") or {}
        if state:
            lines.append(
                "- 共享状态: "
                + ", ".join(
                    "%s=%s" % (key, _collapse_text(value, 120))
                    for key, value in state.items()
                    if value not in (None, "", [], {})
                )
            )
        entries = data.get("entries") or []
        if entries:
            lines.append(
                "- 工作集条目（scope=%s, task_id=%s, 共 %d 条）:"
                % (data.get("scope") or "", data.get("task_id") or "(全部)", len(entries))
            )
            for item in entries:
                lines.append(
                    "  - [%s] kind=%s task=%s title=%s summary=%s"
                    % (
                        item.get("memory_id") or "",
                        item.get("kind") or "",
                        item.get("task_id") or "-",
                        _collapse_text(item.get("title") or "", 120),
                        _collapse_text(item.get("summary") or "", 200),
                    )
                )
        else:
            lines.append("- 工作集: （暂无当前任务记录）")
        scratchpad = data.get("scratchpad") or []
        if scratchpad:
            lines.append("- Scratchpad（最近事件）:")
            for event in scratchpad:
                lines.append(
                    "  - #%s %s%s"
                    % (
                        event.get("seq"),
                        ("[%s] " % event.get("role")) if event.get("role") else "",
                        _collapse_text(event.get("text") or "", 200),
                    )
                )
        text = "\n".join(lines)
        if max_chars > 0 and len(text) > max_chars:
            text = (
                text[: max(0, max_chars - 40)].rstrip()
                + "\n...（工作集已截断，按需使用 search/working-set 检索）"
            )
        return text

    def list_scratchpad(
        self,
        *,
        task_id: Optional[str] = None,
        limit: int = DEFAULT_SCRATCHPAD_LIMIT,
    ) -> List[Dict[str, Any]]:
        """读取最近的 scratchpad 事件（按时间正序返回最近 N 条）。"""
        if not self.scratchpad_path.exists():
            return []
        try:
            raw_lines = self.scratchpad_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise MemoryCorruptionError("scratchpad.jsonl 读取失败：%s" % exc) from exc
        events: List[Dict[str, Any]] = []
        for line in raw_lines:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                # 单行损坏不应破坏其他事件；跳过损坏行保持可用性。
                continue
            if not isinstance(item, dict):
                continue
            if task_id is not None and _normalize_task_id(task_id):
                if str(item.get("task_id") or "") != _normalize_task_id(task_id):
                    continue
            events.append(item)
        if limit and limit > 0:
            events = events[-limit:]
        return events

    # ------------------------------------------------------------------ #
    # 共享状态                                                            #
    # ------------------------------------------------------------------ #

    def get_state(self) -> Dict[str, Any]:
        """读取共享运行态；文件不存在返回带默认字段的骨架。"""
        default = {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.run_id,
            "revision": 0,
            "created_at": "",
            "updated_at": "",
            "phase": "",
            "current_task_id": "",
            "current_agent": "",
            "last_memory_id": "",
            "completed_tasks": [],
            "blocked": [],
            "decisions": [],
            "last_agent": {},
            "last_verification": {},
            "last_file_conclusion": {},
        }
        if not self.state_path.exists():
            return default
        try:
            data = read_json(self.state_path)
        except (OSError, ValueError) as exc:
            raise MemoryCorruptionError("state.json 无法解析：%s" % exc) from exc
        if not isinstance(data, dict):
            raise MemoryCorruptionError("state.json 结构非法：不是对象")
        merged = dict(default)
        merged.update(data)
        return merged

    def update_state(self, **fields: Any) -> Dict[str, Any]:
        """原子更新共享状态，revision 单调递增。"""
        if not fields:
            return self.get_state()
        with self._lock():
            state = self.get_state()
            now = utc_now()
            if not state.get("created_at"):
                state["created_at"] = now
            state["updated_at"] = now
            state["revision"] = int(state.get("revision") or 0) + 1
            for key, value in fields.items():
                state[str(key)] = value
            atomic_write_json(self.state_path, state)
        return state

    def set_state(self, key: str, value: Any) -> Dict[str, Any]:
        """更新单个共享状态字段。"""
        return self.update_state(**{str(key): value})

    # ------------------------------------------------------------------ #
    # 统计                                                            #
    # ------------------------------------------------------------------ #

    def stats(self) -> Dict[str, Any]:
        """汇总记忆条数、类型分布与状态版本。"""
        with self._lock():
            records = self._load_index()
        by_kind: Dict[str, int] = {}
        total_chars = 0
        for item in records:
            kind = str(item.get("kind") or "unknown")
            by_kind[kind] = by_kind.get(kind, 0) + 1
            total_chars += int(item.get("chars") or 0)
        state = self.get_state()
        return {
            "root": str(self.root),
            "run_id": self.run_id,
            "count": len(records),
            "by_kind": by_kind,
            "total_chars": total_chars,
            "state_revision": int(state.get("revision") or 0),
            "scratchpad_exists": self.scratchpad_path.exists(),
        }


# ====================================================================== #
# CLI                                                                     #
# ====================================================================== #


def _split_csv(value: Optional[str]) -> List[str]:
    """把逗号分隔的 CLI 参数转为字符串列表。"""
    if not value:
        return []
    return [item.strip() for item in str(value).split(",") if item.strip()]


def _print_pointer_list(pointers: List[Dict[str, Any]], *, as_json: bool) -> None:
    """打印检索/列表结果（Markdown 或 JSON）。"""
    if as_json:
        print(json.dumps(pointers, ensure_ascii=False, indent=2))
        return
    if not pointers:
        print("（无匹配记录）")
        return
    for item in pointers:
        score = item.get("score")
        score_part = " score=%s" % score if score is not None else ""
        print(
            "- [%s] kind=%s task=%s%s\n  title: %s\n  summary: %s"
            % (
                item.get("memory_id"),
                item.get("kind"),
                item.get("task_id") or "-",
                score_part,
                item.get("title") or "",
                item.get("summary") or "",
            )
        )


def _build_parser() -> argparse.ArgumentParser:
    """构造 external_memory CLI 解析器。"""
    parser = argparse.ArgumentParser(
        description="外部记忆存储 CLI（scratchpad / artifacts / 共享状态 / 按需检索）"
    )
    parser.add_argument(
        "--root",
        default=".gnhf/context",
        help="共享状态根目录（默认 .gnhf/context）",
    )
    parser.add_argument("--project-root", default=".", help="项目根目录（解析相对 root）")
    parser.add_argument("--run-id", default="", help="运行时 ID")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    sub = parser.add_subparsers(dest="command")

    put_cmd = sub.add_parser("put", help="写入一条结构化记忆")
    put_cmd.add_argument("--kind", required=True, help="记忆类型：%s" % ",".join(sorted(MEMORY_KINDS)))
    put_cmd.add_argument("--title", required=True, help="标题")
    put_cmd.add_argument("--content", default="", help="正文文本")
    put_cmd.add_argument("--content-file", default="", help="从文件读取正文")
    put_cmd.add_argument("--task-id", default="", help="归属任务 ID")
    put_cmd.add_argument("--summary", default="", help="摘要")
    put_cmd.add_argument("--tags", default="", help="逗号分隔标签")
    put_cmd.add_argument("--refs", default="", help="逗号分隔引用")
    put_cmd.add_argument("--metadata", default="", help="JSON 对象元数据")

    get_cmd = sub.add_parser("get", help="按 ID 读取记忆（默认截断到 2000 字符）")
    get_cmd.add_argument("memory_id", help="记忆 ID")
    get_cmd.add_argument("--max-chars", type=int, default=None, help="读取上限；0=完整")

    search_cmd = sub.add_parser("search", help="检索记忆指针")
    search_cmd.add_argument("query", nargs="?", default="", help="查询文本")
    search_cmd.add_argument("--kinds", default="", help="逗号分隔类型过滤")
    search_cmd.add_argument("--tags", default="", help="逗号分隔标签过滤（AND）")
    search_cmd.add_argument("--task-id", default="", help="任务过滤")
    search_cmd.add_argument("--limit", type=int, default=5, help="返回条数")

    ws_cmd = sub.add_parser("working-set", help="获取当前任务工作集")
    ws_cmd.add_argument("--task-id", default="", help="任务 ID")
    ws_cmd.add_argument("--limit", type=int, default=DEFAULT_WORKING_SET_LIMIT)
    ws_cmd.add_argument("--no-scratchpad", action="store_true", help="不包含 scratchpad")

    pad_cmd = sub.add_parser("scratchpad", help="追加一条 scratchpad 事件")
    pad_cmd.add_argument("text", help="事件文本")
    pad_cmd.add_argument("--task-id", default="")
    pad_cmd.add_argument("--role", default="")

    state_cmd = sub.add_parser("state", help="读取或更新共享状态")
    state_cmd.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="设置字段，可重复；VALUE 尝试按 JSON 解析，否则按字符串",
    )

    sub.add_parser("stats", help="输出统计信息")
    return parser


def _parse_state_value(raw: str) -> Any:
    """解析 --set KEY=VALUE 的 VALUE：优先 JSON 字面量，失败按字符串。"""
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI 入口：返回进程退出码 0/1/2。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        # argparse 的 --help 为 0，参数错误为 2
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not args.command:
        parser.print_help()
        return 2

    try:
        store = ExternalMemoryStore(
            args.root,
            run_id=args.run_id,
            project_root=args.project_root,
        )
    except (ExternalMemoryError, ValueError, OSError) as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2

    try:
        if args.command == "put":
            content = args.content
            if args.content_file:
                content = Path(args.content_file).read_text(encoding="utf-8")
            metadata: Dict[str, Any] = {}
            if args.metadata:
                parsed = json.loads(args.metadata)
                if not isinstance(parsed, dict):
                    raise ValueError("--metadata 必须是 JSON 对象")
                metadata = parsed
            record = store.put(
                args.kind,
                args.title,
                content,
                task_id=args.task_id,
                summary=args.summary,
                tags=_split_csv(args.tags),
                refs=_split_csv(args.refs),
                metadata=metadata,
            )
            if args.as_json:
                print(json.dumps(record.to_pointer(), ensure_ascii=False, indent=2))
            else:
                print("已写入 %s（%s，%d 字符）" % (record.memory_id, record.kind, record.chars))
                if record.summary:
                    print("摘要：%s" % record.summary)
            return 0

        if args.command == "get":
            item = store.get(args.memory_id, max_chars=args.max_chars)
            if item is None:
                print("错误：记忆不存在：%s" % args.memory_id, file=sys.stderr)
                return 1
            if args.as_json:
                print(json.dumps(item, ensure_ascii=False, indent=2))
            else:
                print("# %s（%s）" % (item.get("title"), item.get("memory_id")))
                print("kind=%s task=%s chars=%s" % (
                    item.get("kind"), item.get("task_id") or "-", item.get("full_chars")
                ))
                print("")
                print(item.get("content") or "")
            return 0

        if args.command == "search":
            pointers = store.search(
                args.query,
                kinds=_split_csv(args.kinds),
                tags=_split_csv(args.tags),
                task_id=args.task_id or None,
                limit=args.limit,
            )
            _print_pointer_list(pointers, as_json=args.as_json)
            return 0

        if args.command == "working-set":
            working = store.working_set(
                args.task_id,
                limit=args.limit,
                include_scratchpad=not args.no_scratchpad,
            )
            if args.as_json:
                print(json.dumps(working, ensure_ascii=False, indent=2))
            else:
                print(store.render_working_set(working))
            return 0

        if args.command == "scratchpad":
            event = store.append_scratchpad(
                args.text, task_id=args.task_id, role=args.role
            )
            if args.as_json:
                print(json.dumps(event, ensure_ascii=False, indent=2))
            else:
                print("已追加 scratchpad #%s" % event["seq"])
            return 0

        if args.command == "state":
            if args.set:
                updates: Dict[str, Any] = {}
                for raw in args.set:
                    if "=" not in raw:
                        raise ValueError("--set 需要 KEY=VALUE 形式：%r" % raw)
                    key, value = raw.split("=", 1)
                    key = key.strip()
                    if not key:
                        raise ValueError("--set KEY 不能为空")
                    updates[key] = _parse_state_value(value)
                state = store.update_state(**updates)
            else:
                state = store.get_state()
            if args.as_json:
                print(json.dumps(state, ensure_ascii=False, indent=2))
            else:
                print(
                    "revision=%s updated_at=%s phase=%s current_task=%s"
                    % (
                        state.get("revision"),
                        state.get("updated_at"),
                        state.get("phase") or "-",
                        state.get("current_task_id") or "-",
                    )
                )
            return 0

        if args.command == "stats":
            data = store.stats()
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
    except (ExternalMemoryError, ValueError, OSError, json.JSONDecodeError) as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2 if isinstance(exc, (MemoryPathError, ValueError)) else 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
