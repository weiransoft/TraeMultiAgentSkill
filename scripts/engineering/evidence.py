#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一证据存储。

目录约定::

    <run_dir>/evidence/events.jsonl
    <run_dir>/evidence/<task_id>/<attempt_id>/000001-test.json
    <run_dir>/evidence/<task_id>/<attempt_id>/000001-test.output.txt

每条证据先写完整输出文件并 fsync/rename，再写证据 JSON，最后在 O_EXCL
锁内向 events.jsonl 追加完整索引。这样即使进程在中途退出，也不会出现
“事件已引用但输出只写了一半”的记录。序号由锁内扫描事件与既有 JSON
得到，不依赖进程内计数器，因此多个 stage/进程可共用一个 run_dir。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Union

from .contracts import (
    EVIDENCE_STATUSES,
    MAX_OUTPUT_BYTES,
    SCHEMA_VERSION,
    AgentCallResult,
    EvidenceRecord,
    normalize_repository_path,
    safe_component,
    utc_now,
)


class EvidenceError(RuntimeError):
    """证据写入或读取失败，调用方必须 fail closed。"""


class PathSecurityError(EvidenceError, ValueError):
    """路径绝对化、穿越、符号链接逃逸或访问 .git。"""


class EvidenceLockError(EvidenceError):
    """无法在限定时间内取得 evidence 追加锁。"""


class EvidenceCorruptionError(EvidenceError):
    """events.jsonl 中间记录损坏，不能安全重建时间线。"""


# 常见凭据赋值。值部分在空白、逗号、分号或引号处结束。
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?ix)"
    r"((?:[\"']?)(?:authorization|proxy-authorization|x-api-key|api[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|"
    r"token|secret|client[_-]?secret|password|passwd|pwd)"
    r"(?:[\"']?)\s*[:=]\s*)"
    r"[\"']?"
    r"(?:(bearer|basic)\s+)?"
    r"([^\s,;\"']+)"
)
_URL_CREDENTIAL_RE = re.compile(
    # userinfo 限制为 4096 字符：真实令牌远短于此，同时避免在超长无 @
    # 输出上进行无界贪婪回溯（正则拒绝服务）。
    r"(?i)([a-z][a-z0-9+.-]{0,31}://)([^\s/@]{1,4096})@([^\s/]{1,4096})"
)
_SENSITIVE_ENV_NAME_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api[_-]?key|auth|credential)"
)
_SEQUENCE_FILE_RE = re.compile(r"^(\d{6,})-[^/]+\.json$")
_REDACTED = "***REDACTED***"
_INTEGRITY_KEY_BYTES = 32


def _completion_reason_has_user_approved_na(reason: str) -> bool:
    """识别明确的用户批准 N/A，同时排除“未批准/未经批准”等否定表述。"""

    text = str(reason or "").strip().lower()
    if not text:
        return False
    negative = (
        r"用户(?:尚未|仍未|未|没有|拒绝|不予|不同意|不批准|不确认)",
        r"(?:尚未|仍未|未|没有|拒绝|未经)(?:获得|得到)?用户"
        r"(?:的)?(?:明确)?(?:批准|同意|确认)",
        r"without\s+(?:explicit\s+)?user\s+(?:approval|confirmation)",
        r"not\s+(?:yet\s+)?approved\s+by\s+(?:the\s+)?user",
    )
    if any(re.search(pattern, text) for pattern in negative):
        return False
    has_na = (
        "n/a" in text
        or "not applicable" in text
        or "不适用" in text
        or "无需执行" in text
        or "无需代码变更" in text
        or "无代码变更" in text
    )
    approved = bool(
        re.search(r"用户(?:已经|已)?(?:明确)?(?:批准|同意|确认)", reason)
        or re.search(r"approved\s+by\s+(?:the\s+)?user", text)
        or re.search(r"user\s+(?:has\s+)?(?:approved|confirmed)", text)
    )
    return has_na and approved


def _record_integrity_payload(data: Mapping[str, Any]) -> bytes:
    """除 integrity 外的完整记录，规范化后作为 HMAC 输入。"""

    unsigned = {key: value for key, value in data.items() if key != "integrity"}
    return _json_dumps(unsigned, compact=True).encode("utf-8")


def _parse_test_output(output: str) -> Optional[Dict[str, int]]:
    """
    从测试输出原文保守解析统计。

    支持 unittest 的 ``Ran N tests`` / ``OK (skipped=K)`` 与 pytest 的
    ``N passed`` / ``N failed`` / ``N skipped``。无法得到正测试总数或
    数字关系不一致时返回 None；调用方必须 fail closed。
    """

    if not isinstance(output, str) or not output.strip():
        return None
    passed = failed = skipped = 0

    ran_matches = re.findall(
        r"(?im)^\s*Ran\s+(\d+)\s+tests?\b", output
    )
    if ran_matches:
        total = int(ran_matches[-1])
        skip_match = re.search(
            r"(?i)\bOK\s*\([^)]*skipped\s*=\s*(\d+)", output
        )
        if skip_match:
            skipped = int(skip_match.group(1))
        failed_match = re.search(
            r"(?im)^\s*(?:FAILED\s*)?\(?failures?\s*=\s*(\d+)", output
        )
        error_match = re.search(r"(?im)^\s*(?:FAILED\s*)?errors?\s*=\s*(\d+)", output)
        if failed_match:
            failed += int(failed_match.group(1))
        if error_match:
            failed += int(error_match.group(1))
        if total <= 0 or failed + skipped > total:
            return None
        passed = total - failed - skipped
        return {
            "total": total,
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
        }

    # pytest 汇总行可能同时包含 passed/failed/skipped，例如
    # "2 failed, 3 passed, 1 skipped in 0.5s"。
    summary_lines = [
        line
        for line in output.splitlines()
        if re.search(
            r"\b\d+\s+(?:passed|failed|skipped|error|errors?)\b",
            line,
            re.IGNORECASE,
        )
    ]
    if not summary_lines:
        return None
    line = summary_lines[-1]
    counts: Dict[str, int] = {}
    for number, word in re.findall(
        r"(\d+)\s+(passed|failed|skipped|error|errors?)\b",
        line,
        re.IGNORECASE,
    ):
        normalized = word.lower()
        if normalized.startswith("error"):
            normalized = "failed"
        counts[normalized] = counts.get(normalized, 0) + int(number)
    if not counts:
        return None
    passed = counts.get("passed", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0)
    total = passed + failed + skipped
    if total <= 0:
        return None
    return {"total": total, "passed": passed, "failed": failed, "skipped": skipped}


def _json_default(value: Any) -> Any:
    """把 Path 等常见对象转为可审计字符串，其他对象明确转成 repr。"""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, tuple)):
        return list(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return repr(value)


def _json_dumps(data: Any, *, compact: bool = False) -> str:
    """统一 JSON 序列化；禁止把不可序列化对象静默丢弃。"""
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
    """尽力 fsync 目录，使 rename 的目录项也持久化；某些文件系统不支持。"""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        # 目录 fsync 在部分平台/文件系统上返回 EINVAL，不影响已完成的
        # 文件 fsync + os.replace；不能因此把已成功的证据误报为失败。
        pass
    finally:
        os.close(fd)


def write_json_atomic(path: Union[str, Path], data: Any) -> Path:
    """原子写 JSON：唯一临时文件、flush、fsync、os.replace。

    临时文件名包含进程 ID 与随机串，避免并发写同一目标时互相截断。
    rename 前失败会删除临时文件，已有目标保持完整；rename 成功后不再
    把临时文件当作正式证据。
    """
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = -1
    temp_name = ""
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=".%s.tmp.%d." % (target.name, os.getpid()),
            suffix=".json",
            dir=str(target.parent),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1  # fdopen 已接管描述符
            handle.write(_json_dumps(data))
            handle.write("\n")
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


def read_json(path: Union[str, Path]) -> Any:
    """读取 UTF-8 JSON；损坏文件抛出原始 JSONDecodeError，不返回假数据。"""
    with Path(path).expanduser().open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _sensitive_environment_values() -> List[str]:
    """收集敏感环境变量的非短值，用于替换脱离变量名出现的原值。"""
    values = set()
    for name, value in os.environ.items():
        if value and len(value) >= 6 and _SENSITIVE_ENV_NAME_RE.search(name):
            values.add(value)
    # 长值优先，避免一个较短值恰好是另一个凭据前缀时留下后半段。
    return sorted(values, key=len, reverse=True)


def sanitize_text(text: Any) -> str:
    """脱敏 token、密码、Authorization 与敏感环境变量值。

    先执行赋值模式，再替换 URL userinfo 和环境原值。替换是纯文本操作，
    不执行输出中的任何内容，也不把完整命令行传入 shell。
    """
    if text is None:
        return ""
    value = str(text)

    def replace_assignment(match: re.Match) -> str:
        prefix = match.group(1)
        scheme = match.group(2)
        if scheme:
            return prefix + scheme + " " + _REDACTED
        return prefix + _REDACTED

    value = _SECRET_ASSIGNMENT_RE.sub(replace_assignment, value)
    value = _URL_CREDENTIAL_RE.sub(
        lambda match: match.group(1) + _REDACTED + "@" + match.group(3),
        value,
    )
    for secret in _sensitive_environment_values():
        value = value.replace(secret, _REDACTED)
    return value


def sanitize_data(value: Any) -> Any:
    """递归脱敏证据 summary/metadata/findings 中的字符串。"""
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, Mapping):
        return {str(key): sanitize_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [sanitize_data(item) for item in value]
    if isinstance(value, Path):
        return sanitize_text(str(value))
    return value


def _command_text(command: Any) -> str:
    """把 argv 列表安全引用为可审计命令；字符串只脱敏，不执行。"""
    if command is None:
        return ""
    if isinstance(command, (list, tuple)):
        return sanitize_text(shlex.join([str(item) for item in command]))
    return sanitize_text(command)


class EvidenceStore:
    """绑定单个 run_dir/run_id 的证据存储器。"""

    def __init__(
        self,
        run_dir: Union[str, Path],
        run_id: str,
        *,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
        lock_timeout_sec: float = 30.0,
    ) -> None:
        self.run_id = safe_component(run_id, "run_id")
        self.run_dir = Path(run_dir).expanduser().resolve()
        self.evidence_dir = self.run_dir / "evidence"
        self.events_path = self.evidence_dir / "events.jsonl"
        self.lock_path = self.evidence_dir / ".lock"
        if max_output_bytes < 1024:
            raise ValueError("max_output_bytes 至少为 1024，避免截断标记无法保存")
        self.max_output_bytes = int(max_output_bytes)
        self.lock_timeout_sec = float(lock_timeout_sec)
        # 最近一次 list_records 发现的尾部损坏信息，供审计/调用方报告。
        self.last_corruption: List[Dict[str, Any]] = []
        self.key_path = self.run_dir / ".evidence-key"
        self._integrity_key: Optional[bytes] = None

    # ------------------------------------------------------------------ #
    # 每 run HMAC 完整性密钥
    # ------------------------------------------------------------------ #
    def _load_or_create_integrity_key(self) -> bytes:
        """
        读取或首次创建 32 字节随机密钥，权限 0600 且 O_EXCL。

        威胁边界：它可发现索引/输出的意外损坏或只改 evidence 文件的局部
        篡改，但密钥与证据位于同一 run_dir，不能抵御拥有同一用户权限、
        可同时读取密钥并重签的外部 agent。外部命令/Agent 仍必须沙箱隔离。
        """

        if self._integrity_key is not None:
            return self._integrity_key
        self.run_dir.mkdir(parents=True, exist_ok=True)
        try:
            with self.key_path.open("rb") as handle:
                key = handle.read()
            if len(key) != _INTEGRITY_KEY_BYTES:
                raise EvidenceCorruptionError(
                    "evidence integrity key 长度非法，拒绝自动重建: %s" % self.key_path
                )
            self._integrity_key = key
            return key
        except FileNotFoundError:
            pass

        key = secrets.token_bytes(_INTEGRITY_KEY_BYTES)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd: Optional[int] = None
        try:
            fd = os.open(str(self.key_path), flags, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = None
                handle.write(key)
                handle.flush()
                os.fsync(handle.fileno())
            self._integrity_key = key
            return key
        except FileExistsError:
            # 并发首次写入：另一方已创建，改为读取，绝不覆盖/重建。
            with self.key_path.open("rb") as handle:
                existing = handle.read()
            if len(existing) != _INTEGRITY_KEY_BYTES:
                raise EvidenceCorruptionError("并发创建后的 evidence key 非法")
            self._integrity_key = existing
            return existing
        finally:
            if fd is not None:
                os.close(fd)

    def _require_integrity_key(self) -> bytes:
        """严格验证只接受已有密钥；密钥缺失时禁止自动重建后接受旧证据。"""

        if self._integrity_key is not None:
            return self._integrity_key
        try:
            with self.key_path.open("rb") as handle:
                key = handle.read()
        except FileNotFoundError as exc:
            raise EvidenceCorruptionError(
                "evidence integrity key 缺失，严格证据不可验证: %s" % self.key_path
            ) from exc
        if len(key) != _INTEGRITY_KEY_BYTES:
            raise EvidenceCorruptionError("evidence integrity key 长度非法")
        self._integrity_key = key
        return key

    def _sign_record(self, data: Mapping[str, Any]) -> str:
        key = self._load_or_create_integrity_key()
        digest = hmac.new(key, _record_integrity_payload(data), hashlib.sha256).hexdigest()
        return "hmac-sha256:" + digest

    def _verify_raw_integrity(self, data: Mapping[str, Any], source: str) -> bool:
        """
        验证原始记录签名。

        返回 True 表示签名有效，False 表示旧无签名记录（legacy）；有
        integrity 但密钥缺失、格式错误或不匹配一律抛损坏异常。
        """

        integrity = data.get("integrity", "")
        if integrity == "":
            return False
        if not isinstance(integrity, str):
            raise EvidenceCorruptionError(
                "evidence integrity 字段必须是字符串: %r (%s)" % (integrity, source)
            )
        key = self._require_integrity_key()
        expected = hmac.new(
            key, _record_integrity_payload(data), hashlib.sha256
        ).hexdigest()
        expected_value = "hmac-sha256:" + expected
        if not isinstance(integrity, str) or not hmac.compare_digest(
            integrity, expected_value
        ):
            evidence_id = data.get("evidence_id", "<unknown>")
            raise EvidenceCorruptionError(
                "证据 HMAC 完整性校验失败，字段可能被篡改: %s (%s)"
                % (evidence_id, source)
            )
        return True

    # ------------------------------------------------------------------ #
    # 路径与 run_id 校验
    # ------------------------------------------------------------------ #
    def _resolve_inside(
        self,
        base: Path,
        candidate: Union[str, Path],
        *,
        reject_git: bool = False,
    ) -> Path:
        """解析目标并确保其真实位置仍位于 base 内。

        ``Path.resolve()`` 会展开已存在的符号链接；对尚不存在的目标，
        它也会解析已存在的父目录链接。因此不能仅用 ``startswith`` 判断。
        """
        base_resolved = base.resolve()
        raw = Path(candidate)
        if raw.is_absolute():
            target = raw.resolve()
        else:
            text = str(candidate)
            if "\x00" in text:
                raise PathSecurityError("证据路径包含 NUL：%r" % text)
            # 相对路径先走仓库规则，拒绝 ..、.git 和 Windows 分隔符歧义。
            try:
                normalized = normalize_repository_path(text, allow_empty=True)
            except ValueError as exc:
                raise PathSecurityError(str(exc)) from exc
            target = (base_resolved / normalized).resolve()
        try:
            target.relative_to(base_resolved)
        except ValueError:
            raise PathSecurityError(
                "路径逃逸证据根目录：candidate=%r base=%s target=%s"
                % (str(candidate), base_resolved, target)
            )
        if reject_git and ".git" in target.relative_to(base_resolved).parts:
            raise PathSecurityError("禁止将 .git 内部文件作为评审/证据输入")
        return target

    def _task_dir(self, task_id: str, attempt_id: str) -> Path:
        try:
            task = safe_component(task_id or "_run", "task_id")
            attempt = safe_component(attempt_id or "_attempt", "attempt_id")
        except ValueError as exc:
            raise PathSecurityError(str(exc)) from exc
        directory = self._resolve_inside(self.evidence_dir, Path(task) / attempt)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def write_json(self, relative_path: Union[str, Path], data: Any) -> Path:
        """在 run_dir 内原子写 JSON，并拒绝穿越/符号链接逃逸。"""
        target = self._resolve_inside(self.run_dir, relative_path)
        return write_json_atomic(target, sanitize_data(data))

    def resolve_record_output(self, record: EvidenceRecord) -> Path:
        """把记录中的 output_path 解析为 run_dir 内的真实文件。"""
        if not record.output_path:
            raise EvidenceError("证据 %s 没有 output_path" % record.evidence_id)
        target = self._resolve_inside(self.run_dir, record.output_path)
        if not target.is_file():
            raise EvidenceError("证据输出文件不存在：%s" % target)
        return target

    def verify_run_id(self, expected_run_id: str) -> bool:
        """核验存储绑定和全部可读事件的 run_id 是否一致。

        任何跨 run 记录、损坏的中间 JSON 或尾部不完整记录都返回 False；
        调用方应据此阻止 resume/完成，而不是换一个 run_id 继续覆盖。
        """
        try:
            expected = safe_component(expected_run_id, "run_id")
        except ValueError:
            return False
        if expected != self.run_id:
            return False
        try:
            records = self.list_records()
        except (EvidenceError, ValueError, TypeError, json.JSONDecodeError):
            return False
        # 最后一条不完整 JSON 可以被 list_records 隔离并报告，但不能让
        # 完整性核验返回 True；resume/关键审计必须因此 fail closed。
        if self.last_corruption:
            return False
        return all(record.run_id == expected for record in records)

    # ------------------------------------------------------------------ #
    # O_EXCL 锁与序号
    # ------------------------------------------------------------------ #
    @contextmanager
    def _event_lock(self) -> Iterator[None]:
        """使用 O_CREAT|O_EXCL 获取跨进程文件锁。

        锁文件包含持有者 PID 与创建时间，仅用于诊断。等待采用短轮询；
        超时后不会擅自删除锁，因为无法确认持有者是否仍在写入。
        """
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.lock_timeout_sec
        token = "%d-%d" % (os.getpid(), time.time_ns())
        fd = -1
        while True:
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise EvidenceLockError(
                        "等待 evidence 锁超时：%s" % self.lock_path
                    )
                time.sleep(0.05)
        try:
            os.write(
                fd,
                _json_dumps(
                    {"pid": os.getpid(), "token": token, "acquired_at": utc_now()},
                    compact=True,
                ).encode("utf-8"),
            )
            os.fsync(fd)
            os.close(fd)
            fd = -1
            yield
        finally:
            if fd >= 0:
                os.close(fd)
            try:
                # 只删除本次创建的锁。正常路径中 token 必然匹配；若文件被
                # 外部替换，拒绝误删其他进程的锁。
                if self.lock_path.is_file():
                    try:
                        current = read_json(self.lock_path)
                    except Exception:
                        current = {}
                    if current.get("token") == token:
                        self.lock_path.unlink()
            except FileNotFoundError:
                pass

    def _read_events_unlocked(self) -> List[Dict[str, Any]]:
        """读取完整事件行；最后一行不完整时记录 corruption 并忽略。"""
        if not self.events_path.is_file():
            return []
        raw = self.events_path.read_bytes()
        if not raw.strip():
            return []
        lines = raw.splitlines()
        records: List[Dict[str, Any]] = []
        corruption: List[Dict[str, Any]] = []
        for index, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line.decode("utf-8"))
                if not isinstance(item, Mapping):
                    raise ValueError("事件不是 JSON object")
                records.append(dict(item))
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
                # splitlines 后无法仅凭末尾换行判断“最后一条是否写了一半”；
                # 最后一个非空行允许不完整，其余行损坏必须显式失败。
                nonempty_indexes = [
                    pos for pos, value in enumerate(lines, start=1) if value.strip()
                ]
                if index == nonempty_indexes[-1]:
                    corruption.append(
                        {
                            "line": index,
                            "reason": "incomplete_final_json",
                            "detail": str(exc),
                        }
                    )
                    continue
                raise EvidenceCorruptionError(
                    "events.jsonl 第 %d 行损坏：%s" % (index, exc)
                )
        self.last_corruption = corruption
        return records

    def _next_sequence_unlocked(self, events: Sequence[Mapping[str, Any]]) -> int:
        """从事件和既有证据 JSON 计算下一个序号，防止尾部损坏后覆盖。"""
        maximum = 0
        for event in events:
            try:
                maximum = max(maximum, int(event.get("sequence", 0)))
            except (TypeError, ValueError):
                raise EvidenceCorruptionError("事件 sequence 非整数：%r" % event)
        if self.evidence_dir.is_dir():
            for path in self.evidence_dir.glob("*/*/*.json"):
                match = _SEQUENCE_FILE_RE.match(path.name)
                if match:
                    maximum = max(maximum, int(match.group(1)))
        return maximum + 1

    # ------------------------------------------------------------------ #
    # 输出与单条记录写入
    # ------------------------------------------------------------------ #
    def _prepare_output(
        self,
        stdout: Any = "",
        stderr: Any = "",
        *,
        error: Any = "",
    ) -> tuple:
        """合并、脱敏并按 UTF-8 字节上限截断输出。

        返回 ``(写入字节, sha256, 原始字节数, 是否截断)``。保留输出尾部，
        因为测试失败栈、schema 错误通常位于末尾。截断标记包含原始大小，
        调用方可明确区分完整证据与部分证据。
        """
        sections = []
        if stdout:
            sections.append(sanitize_text(stdout))
        if stderr:
            sections.append("[stderr]\n" + sanitize_text(stderr))
        if error:
            sections.append("[error]\n" + sanitize_text(error))
        text = "\n".join(sections)
        raw = text.encode("utf-8")
        original_size = len(raw)
        truncated = original_size > self.max_output_bytes
        if truncated:
            marker = (
                "[... output truncated: original=%d bytes; "
                "retained_tail=%d bytes ...]\n"
                % (original_size, self.max_output_bytes)
            ).encode("utf-8")
            tail_budget = max(0, self.max_output_bytes - len(marker))
            # 忽略被截断的半个 UTF-8 字符，随后重新编码不会扩大字节数。
            tail = raw[-tail_budget:].decode("utf-8", errors="ignore").encode("utf-8")
            raw = marker + tail

        return raw, hashlib.sha256(raw).hexdigest(), original_size, truncated

    def _write_output_atomic(self, path: Path, payload: bytes) -> int:
        """以唯一临时文件写二进制输出，fsync 后 rename。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = -1
        temp_name = ""
        try:
            fd, temp_name = tempfile.mkstemp(
                prefix=".%s.tmp.%d." % (path.name, os.getpid()),
                dir=str(path.parent),
            )
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
            temp_name = ""
            _fsync_directory(path.parent)
            return len(payload)
        finally:
            if fd >= 0:
                os.close(fd)
            if temp_name:
                try:
                    os.unlink(temp_name)
                except FileNotFoundError:
                    pass

    def _append_event_unlocked(self, record: EvidenceRecord) -> None:
        """在锁内追加一条完整紧凑 JSON，并 flush+fsync。"""
        line = _json_dumps(record.to_dict(), compact=True).encode("utf-8") + b"\n"
        with self.events_path.open("ab") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_directory(self.evidence_dir)

    def _write_record(
        self,
        *,
        status: str,
        kind: str,
        stage: str,
        task_id: str = "",
        attempt_id: str = "",
        iter_index: int = 0,
        tasklist_id: str = "",
        summary: str = "",
        command: Any = "",
        returncode: Optional[int] = None,
        stdout: Any = "",
        stderr: Any = "",
        error: Any = "",
        started_at: str = "",
        ended_at: str = "",
        duration_sec: float = 0.0,
        skip_reason: str = "",
        error_type: str = "",
        findings: Optional[Iterable[Any]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        lease_token: str = "",
    ) -> EvidenceRecord:
        """在序号锁内写输出、证据 JSON 和事件索引。"""
        normalized_status = str(status or "").strip().lower()
        if normalized_status not in EVIDENCE_STATUSES:
            raise ValueError("非法 evidence status=%r" % status)
        if normalized_status == "skipped" and not str(skip_reason or "").strip():
            raise ValueError("skipped 证据必须提供 skip_reason")
        if normalized_status == "error" and not str(error_type or "").strip():
            raise ValueError("error 证据必须提供 error_type")
        safe_kind = re.sub(r"[^a-z0-9_-]+", "-", str(kind or "evidence").lower()).strip("-")
        if not safe_kind:
            safe_kind = "evidence"
        with self._event_lock():
            events = self._read_events_unlocked()
            for existing_event in events:
                # 不在 HMAC 已不匹配的事件流后追加，避免把篡改暂时掩盖在
                # 新的正常签名记录之后。旧无签名事件仍允许追加。
                self._verify_raw_integrity(existing_event, "events.jsonl")
            if self.last_corruption:
                # 不在不完整尾行后直接追加，否则两行会粘连并使损坏从
                # “尾部可隔离”变成中间记录损坏。保留原文件，交由人工
                # 恢复；关键审计因此失败关闭。
                raise EvidenceCorruptionError(
                    "events.jsonl 存在不完整尾行，已停止追加新证据：%s"
                    % self.events_path
                )
            sequence = self._next_sequence_unlocked(events)
            directory = self._task_dir(task_id, attempt_id)
            stem = "%06d-%s" % (sequence, safe_kind)
            output_file = directory / (stem + ".output.txt")
            json_file = directory / (stem + ".json")

            output_bytes, digest, original_size, truncated = self._prepare_output(
                stdout, stderr, error=error
            )
            output_size = self._write_output_atomic(output_file, output_bytes)
            relative_output = output_file.relative_to(self.run_dir).as_posix()

            normalized_findings = []
            for finding in findings or []:
                if hasattr(finding, "to_dict"):
                    normalized_findings.append(finding.to_dict())
                else:
                    normalized_findings.append(sanitize_data(dict(finding)))

            record = EvidenceRecord(
                schema_version=SCHEMA_VERSION,
                evidence_id="ev-%06d" % sequence,
                sequence=sequence,
                run_id=self.run_id,
                tasklist_id=tasklist_id,
                task_id=task_id,
                attempt_id=attempt_id,
                lease_token=lease_token,
                iter_index=int(iter_index),
                stage=stage,
                kind=safe_kind,
                status=status,
                summary=sanitize_text(summary),
                command=_command_text(command),
                returncode=returncode,
                started_at=started_at,
                ended_at=ended_at or utc_now(),
                duration_sec=float(duration_sec or 0.0),
                output_path=relative_output,
                output_sha256=digest,
                output_size_bytes=output_size,
                original_output_bytes=original_size,
                truncated=truncated,
                skip_reason=sanitize_text(skip_reason),
                error_type=sanitize_text(error_type),
                findings=normalized_findings,
                metadata=sanitize_data(dict(metadata or {})),
            )
            # 对完整 record（含 output_sha256/metadata/run/attempt）签名，
            # 单条 JSON 与 events 保存同一份 integrity。
            record_data = record.to_dict()
            record.integrity = self._sign_record(record_data)
            record_data["integrity"] = record.integrity
            # 先写单条 JSON，再追加事件。若事件追加失败，JSON 仍可用于
            # 恢复；调用方会收到异常，不能把该阶段视为已有有效证据。
            write_json_atomic(json_file, record_data)
            self._append_event_unlocked(record)
            return record

    # ------------------------------------------------------------------ #
    # 公共记录 API
    # ------------------------------------------------------------------ #
    def append_agent_result(
        self,
        result: AgentCallResult,
        *,
        stage: str = "agent",
        kind: str = "agent",
        task_id: str = "",
        attempt_id: str = "",
        iter_index: int = 0,
        tasklist_id: str = "",
        summary: str = "",
        status: Optional[str] = None,
        error_type: str = "",
        metadata: Optional[Mapping[str, Any]] = None,
        lease_token: str = "",
        skip_reason: str = "",
    ) -> EvidenceRecord:
        """保存一次 gateway 调用的原始输出和执行元数据。

        未显式指定 status 时，只表示“调用是否成功”：success -> passed，
        有 questions -> needs_info，其余 -> error。调用成功不等于评审通过，
        评审结论必须由 ReviewService 根据 schema/findings 单独计算。
        """
        if not isinstance(result, AgentCallResult):
            result = AgentCallResult.from_adapter(result)
        final_status = status
        if final_status is None:
            gateway_status = str(result.status or "").strip().lower()
            if result.timed_out or gateway_status in ("timeout", "timed_out"):
                final_status = "error"
            elif result.questions or gateway_status in (
                "needs_info",
                "waiting_for_user",
                "ask",
            ):
                final_status = "needs_info"
            elif result.success and gateway_status not in ("error", "failed", "failure"):
                final_status = "passed"
            else:
                final_status = "error"
        final_error_type = error_type
        if final_status == "error" and not final_error_type:
            final_error_type = "agent_timeout" if result.timed_out else "agent_call_failed"
        combined_metadata = dict(result.metadata)
        combined_metadata.update(metadata or {})
        combined_metadata.update(
            {
                "request_id": result.request_id,
                "timed_out": result.timed_out,
                "gateway_status": result.status,
                "questions": result.questions,
                "call_success": result.success,
            }
        )
        if not summary:
            summary = "request_id=%s, status=%s" % (
                result.request_id or "<none>",
                result.status,
            )
        return self._write_record(
            status=final_status,
            kind=kind,
            stage=stage,
            task_id=task_id,
            attempt_id=attempt_id,
            iter_index=iter_index,
            tasklist_id=tasklist_id,
            summary=summary,
            stdout=result.output,
            error=result.error,
            started_at=result.started_at,
            ended_at=result.ended_at,
            duration_sec=result.duration_sec,
            error_type=final_error_type,
            metadata=combined_metadata,
            lease_token=lease_token,
            skip_reason=skip_reason,
        )

    def record_test(
        self,
        status: str,
        task_id: str = "",
        attempt_id: str = "",
        *,
        command: Any = "",
        returncode: Optional[int] = None,
        stdout: Any = "",
        stderr: Any = "",
        summary: str = "",
        iter_index: int = 0,
        tasklist_id: str = "",
        started_at: str = "",
        ended_at: str = "",
        duration_sec: float = 0.0,
        skip_reason: str = "",
        error_type: str = "",
        findings: Optional[Iterable[Any]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        lease_token: str = "",
    ) -> EvidenceRecord:
        """记录真实测试命令的退出码、输出和统计信息。

        调用方负责从真实输出解析 passed/failed/total；本方法不根据
        “0 failed”推断成功，也不把 skipped/error 转成 passed。
        """
        if not summary:
            summary = "returncode=%r, status=%s" % (returncode, status)
        return self._write_record(
            status=status,
            kind="test",
            stage="verify",
            task_id=task_id,
            attempt_id=attempt_id,
            iter_index=iter_index,
            tasklist_id=tasklist_id,
            summary=summary,
            command=command,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            started_at=started_at,
            ended_at=ended_at,
            duration_sec=duration_sec,
            skip_reason=skip_reason,
            error_type=error_type,
            findings=findings,
            metadata=metadata,
            lease_token=lease_token,
        )

    def record_git(
        self,
        operation: str = "status",
        status: str = "passed",
        task_id: str = "",
        attempt_id: str = "",
        *,
        command: Any = "",
        returncode: Optional[int] = None,
        stdout: Any = "",
        stderr: Any = "",
        summary: str = "",
        iter_index: int = 0,
        metadata: Optional[Mapping[str, Any]] = None,
        error_type: str = "",
        started_at: str = "",
        ended_at: str = "",
        duration_sec: float = 0.0,
        lease_token: str = "",
    ) -> EvidenceRecord:
        """记录 Git 只读检查、diff、快照或显式提交操作的客观结果。"""
        combined = dict(metadata or {})
        combined["git_operation"] = operation
        return self._write_record(
            status=status,
            kind="git",
            stage="git",
            task_id=task_id,
            attempt_id=attempt_id,
            iter_index=iter_index,
            summary=summary or ("git %s, returncode=%r" % (operation, returncode)),
            command=command,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            error_type=error_type,
            started_at=started_at,
            ended_at=ended_at,
            duration_sec=duration_sec,
            metadata=combined,
            lease_token=lease_token,
        )

    def record_review(
        self,
        review_type: str,
        result: Optional[AgentCallResult] = None,
        *,
        output: str = "",
        status: Optional[str] = None,
        task_id: str = "",
        attempt_id: str = "",
        bundle_id: str = "",
        iter_index: int = 0,
        summary: str = "",
        findings: Optional[Iterable[Any]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        error_type: str = "",
    ) -> EvidenceRecord:
        """保存 spec/standards 原始评审结果及解析状态。"""
        if review_type not in ("spec", "standards"):
            raise ValueError("review_type 只能是 spec/standards")
        agent_result = result or AgentCallResult(success=True, output=output)
        combined = dict(metadata or {})
        combined.update({"review_type": review_type, "bundle_id": bundle_id})
        return self.append_agent_result(
            agent_result,
            stage="review",
            kind="review-%s" % review_type,
            task_id=task_id,
            attempt_id=attempt_id,
            iter_index=iter_index,
            summary=summary,
            status=status,
            error_type=error_type,
            metadata=combined,
        )

    def verify_task_completion(
        self,
        task: Any,
        evidence_refs: Sequence[str],
        attempt_id: Optional[str] = None,
        lease_token: Optional[str] = None,
    ) -> None:
        """
        作为 TaskListManager.complete_task 的 evidence_verifier 注入。

        本方法从真实 EvidenceStore 重读记录并检查：
        - ev-ID、run_id/task_id/attempt_id 与当前领取一致；
        - status=passed，引用的输出文件存在；
        - 至少一条本 attempt 的 test 记录 rc=0、failed=0、total/passed>0；
        - N/A 只能由调用方的明确用户批准原因走例外，仍必须有真实记录。

        task manager 负责 lease/CAS；这里不把 Agent 自然语言成功声明当成
        测试通过，也不根据默认 0 failed 推断通过。
        """

        import re

        if not evidence_refs:
            raise EvidenceError("完成任务至少需要一个真实 evidence_ref")
        records = self.list_records()
        if self.last_corruption:
            raise EvidenceCorruptionError("证据索引存在损坏，拒绝完成任务")
        by_id = {record.evidence_id: record for record in records}
        expected_attempt = attempt_id or getattr(task, "attempt_id", "")
        task_id = getattr(task, "task_id", "")
        selected: List[EvidenceRecord] = []

        for evidence_id in evidence_refs:
            if not re.fullmatch(r"ev-\d{6,}", str(evidence_id or "")):
                raise EvidenceError("非法 evidence_id：%r" % (evidence_id,))
            record = by_id.get(evidence_id)
            if record is None:
                raise EvidenceError("证据不存在于当前 run：%s" % evidence_id)
            if record.run_id != self.run_id:
                raise EvidenceError("证据 %s run_id 不属于 %s" % (evidence_id, self.run_id))
            if record.task_id != task_id:
                raise EvidenceError("证据 %s 不属于任务 %s" % (evidence_id, task_id))
            if expected_attempt and record.attempt_id != expected_attempt:
                raise EvidenceError(
                    "证据 %s attempt=%s 不属于当前 attempt=%s"
                    % (evidence_id, record.attempt_id, expected_attempt)
                )
            if record.status != "passed":
                raise EvidenceError("证据 %s 不是 passed" % evidence_id)
            if not record.integrity:
                raise EvidenceCorruptionError(
                    "证据 %s 是旧无签名 legacy 记录，不能作为严格完成证据"
                    % evidence_id
                )
            if lease_token and record.lease_token and record.lease_token != lease_token:
                raise EvidenceError("证据 %s lease_token 与当前持有者不一致" % evidence_id)
            # 不仅信任 events 索引：重读输出原文，核对实际字节数和摘要。
            output_path = self.resolve_record_output(record)
            output_bytes = output_path.read_bytes()
            if len(output_bytes) != int(record.output_size_bytes or 0):
                raise EvidenceCorruptionError(
                    "证据 %s 输出大小与签名记录不一致: actual=%d expected=%d"
                    % (evidence_id, len(output_bytes), record.output_size_bytes)
                )
            actual_sha = hashlib.sha256(output_bytes).hexdigest()
            if not hmac.compare_digest(actual_sha, record.output_sha256 or ""):
                raise EvidenceCorruptionError(
                    "证据 %s 输出 SHA-256 与签名记录不一致，输出可能被篡改"
                    % evidence_id
                )
            selected.append(record)

        valid_test = False
        for record in selected:
            if record.kind != "test":
                continue
            metadata = record.metadata or {}
            expected_stats = {}
            for key in ("total", "passed", "failed", "skipped"):
                value = metadata.get(key)
                if isinstance(value, bool) or not isinstance(value, int):
                    raise EvidenceError(
                        "测试证据 %s 的 metadata.%s 必须是整数"
                        % (record.evidence_id, key)
                    )
                expected_stats[key] = value

            output_path = self.resolve_record_output(record)
            output_text = output_path.read_text(encoding="utf-8", errors="replace")
            parsed = _parse_test_output(output_text)
            if parsed is None:
                raise EvidenceError(
                    "测试证据 %s 输出为空、无法解析或统计不平，拒绝仅凭 "
                    "metadata/自然语言判定通过" % record.evidence_id
                )
            if parsed != expected_stats:
                raise EvidenceError(
                    "测试证据 %s 输出统计与 metadata 不一致: output=%s metadata=%s"
                    % (record.evidence_id, parsed, expected_stats)
                )
            if record.returncode != 0:
                raise EvidenceError(
                    "测试证据 %s returncode=%r，不是 0"
                    % (record.evidence_id, record.returncode)
                )
            if not (
                parsed["failed"] == 0
                and parsed["passed"] > 0
                and parsed["total"] > 0
                and parsed["total"]
                == parsed["passed"] + parsed["failed"] + parsed["skipped"]
            ):
                raise EvidenceError(
                    "测试证据 %s 未证明真实通过: %s"
                    % (record.evidence_id, parsed)
                )
            valid_test = True
            break

        reason = str(getattr(task, "completion_reason", "") or "")
        approved_na = _completion_reason_has_user_approved_na(reason)
        if not valid_test and not approved_na:
            raise EvidenceError(
                "缺少本 attempt 的真实测试通过证据：要求 rc=0、failed=0、"
                "total>0、passed>0；无测试或无需变更必须提供用户明确批准的 N/A"
            )
        if not valid_test:
            # N/A 不是一句自然语言声明：必须同时存在评审/批准证据，且该
            # 记录显式携带用户批准或批准文件引用。
            approval_records = [
                record
                for record in selected
                if record.kind.startswith("review")
                or record.kind in ("approval", "user-approval")
            ]
            approval_confirmed = any(
                (record.metadata or {}).get("user_approved") is True
                or bool((record.metadata or {}).get("approval_ref"))
                for record in approval_records
            )
            if not approval_records or not approval_confirmed:
                raise EvidenceError(
                    "N/A 完成还必须提供本 attempt 的 review/approval 证据，"
                    "并在 metadata 中设置 user_approved=true 或 approval_ref"
                )

    def list_records(self) -> List[EvidenceRecord]:
        """按 sequence 返回全部可解析证据，并核验 run_id。

        若无 events.jsonl（例如旧版本只写了单条 JSON），则扫描证据目录
        恢复索引；存在 events 时以事件为准，避免重复返回同一记录。
        """
        if self.events_path.is_file():
            events = self._read_events_unlocked()
            records = []
            for event in events:
                # 先对原始 dict 验签，防止 from_dict 的未知字段归一化掩盖
                # 对顶层字段或扩展字段的篡改。无签名旧事件允许只读迁移。
                self._verify_raw_integrity(event, "events.jsonl")
                records.append(EvidenceRecord.from_dict(event))
        else:
            records = []

        # 无论 events 是否存在，都扫描单条证据 JSON：记录文件先于事件
        # 写入，进程可能恰好在两步之间退出。合并缺失项可让调用方看到
        # 完整记录；已出现在事件中的 evidence_id 不重复添加。
        indexed_ids = {record.evidence_id for record in records}
        for path in sorted(self.evidence_dir.glob("*/*/*.json")):
            match = _SEQUENCE_FILE_RE.match(path.name)
            if not match:
                continue
            data = read_json(path)
            # 即使该 evidence_id 已出现在 events 中，也验证单条 JSON，
            # 避免备用记录被局部篡改后长期 undetected。
            self._verify_raw_integrity(data, str(path))
            record = EvidenceRecord.from_dict(data)
            if record.evidence_id not in indexed_ids:
                records.append(record)
                indexed_ids.add(record.evidence_id)

        seen_ids = set()
        for record in records:
            if record.evidence_id in seen_ids:
                raise EvidenceCorruptionError(
                    "重复 evidence_id：%s" % record.evidence_id
                )
            seen_ids.add(record.evidence_id)
        records.sort(key=lambda item: item.sequence)
        for record in records:
            if record.run_id != self.run_id:
                raise EvidenceCorruptionError(
                    "证据 run_id 混用：store=%s record=%s path=%s"
                    % (self.run_id, record.run_id, record.evidence_id)
                )
        return records


__all__ = [
    "EvidenceStore",
    "EvidenceError",
    "PathSecurityError",
    "EvidenceLockError",
    "EvidenceCorruptionError",
    "write_json_atomic",
    "read_json",
    "sanitize_text",
    "sanitize_data",
]
