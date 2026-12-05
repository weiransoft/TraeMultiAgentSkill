#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""评审 Bundle 构建与 Spec/Standards 双轴独立聚合。

安全边界：
- 所有 Git 调用均为参数数组并设置 ``shell=False``，base/pathspec 位于
  明确参数位置；不执行 commit/checkout/add/clean 等修改操作。
- 只复制明确的 untracked/非 Git 文件快照，拒绝绝对路径、``..``、``.git``
  和符号链接逃逸，并排除 run 证据目录。
- 两个评审轴使用各自全新的 context。Spec 的文档、结论和 findings 不会
  进入 Standards 调用，反之亦然；默认严格串行。

本模块不依赖 DocCodeConsistencyChecker 或任何现有 Handler。D1-D6 结果由
调用方作为结构化输入传入，本模块只负责保守聚合。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from .contracts import (
    DIMENSION_STATUSES,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_WAITING,
    SCHEMA_VERSION,
    AgentCallResult,
    ReviewBundle,
    ReviewFinding,
    ReviewVerdict,
    exit_code_for_verdict,
    hash_json,
    hash_text,
    normalize_repository_path,
    normalize_sha,
    utc_now,
)
from .evidence import (
    EvidenceStore,
    PathSecurityError,
    EvidenceError,
    _fsync_directory,
    read_json,
    sanitize_data,
    sanitize_text,
    write_json_atomic,
)


class ReviewError(RuntimeError):
    """评审输入、Git 或持久化失败。"""


class ReviewBuildError(ReviewError):
    """Bundle 无法安全构建。"""


class ReviewSchemaError(ReviewError):
    """Agent 输出不满足评审 JSON schema。"""


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_bytes_atomic(path: Path, payload: bytes) -> None:
    """原子写入 patch/快照，避免读者看到复制一半的文件。"""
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
    finally:
        if fd >= 0:
            os.close(fd)
        if temp_name:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def _write_text_atomic(path: Path, text: str) -> None:
    _write_bytes_atomic(path, text.encode("utf-8"))


def _decode_git_path(raw: bytes) -> str:
    """解码 Git 输出的路径；非法 UTF-8 用替换字符展示，不执行路径。"""
    return raw.decode("utf-8", errors="replace")


def _looks_binary(payload: bytes) -> bool:
    """按 Git 常用启发式检测 NUL，避免把二进制内容塞进评审提示词。"""
    return b"\x00" in payload[:8000]


def parse_review_output(output: Any, expected_type: str, bundle_id: str) -> Dict[str, Any]:
    """解析单个评审 JSON 对象。

    只接受直接 JSON 或整段恰好一个 ```json 代码围栏，不允许从混杂散文
    中猜测提取。schema_version 缺省按 1 处理；显式提供时必须为 1。
    """
    if output is None:
        raise ReviewSchemaError("评审输出为空")
    text = str(output).strip()
    if not text:
        raise ReviewSchemaError("评审输出为空字符串")

    candidates = [text]
    if text.startswith("```"):
        match = re.match(
            r"^```json\s*\n?(.*?)\n?```$",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not match:
            raise ReviewSchemaError("只允许单个完整的 ```json 代码围栏")
        candidates = [match.group(1).strip()]
    elif text.count("```"):
        raise ReviewSchemaError("JSON 前后不允许混入多个代码围栏或额外说明")

    data: Any = None
    last_error: Optional[Exception] = None
    for candidate in candidates:
        try:
            data = json.loads(candidate)
            break
        except json.JSONDecodeError as exc:
            last_error = exc
    if data is None:
        raise ReviewSchemaError("评审输出不是合法 JSON：%s" % last_error)
    if not isinstance(data, dict):
        raise ReviewSchemaError("评审 JSON 顶层必须是 object")

    version = data.get("schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise ReviewSchemaError(
            "不支持的 review schema_version=%r，期望 %d" % (version, SCHEMA_VERSION)
        )
    review_type = str(data.get("review_type", "")).strip().lower()
    if review_type != expected_type:
        raise ReviewSchemaError(
            "review_type=%r 与本次调用 %r 不一致" % (review_type, expected_type)
        )
    actual_bundle = str(data.get("bundle_id", "")).strip()
    if actual_bundle != bundle_id:
        raise ReviewSchemaError(
            "bundle_id=%r 与当前 bundle %r 不一致，禁止复用旧评审"
            % (actual_bundle, bundle_id)
        )
    findings = data.get("findings", [])
    if not isinstance(findings, list):
        raise ReviewSchemaError("findings 必须是数组")
    if "summary" in data and data["summary"] is None:
        data["summary"] = ""
    if not isinstance(data.get("summary", ""), str):
        raise ReviewSchemaError("summary 必须是字符串")
    return data


class ReviewBundleBuilder:
    """构建 base→当前工作树的只读评审 Bundle。"""

    def __init__(
        self,
        project_root: Union[str, Path],
        run_dir: Union[str, Path],
        base_sha: str = "",
        task_ids: Optional[Sequence[str]] = None,
        changed_paths: Optional[Sequence[str]] = None,
        round_no: int = 1,
        *,
        attempt_id: str = "",
        run_id: str = "",
        allow_non_git: bool = False,
        command_timeout_sec: float = 60.0,
        include_committed_paths: bool = True,
        include_dirty_paths: bool = False,
    ) -> None:
        self.project_root = Path(project_root).expanduser().resolve()
        if not self.project_root.is_dir():
            raise ReviewBuildError("project_root 不是目录：%s" % self.project_root)
        self.run_dir = Path(run_dir).expanduser().resolve()
        try:
            self.run_dir.relative_to(self.project_root)
        except ValueError:
            # run_dir 可以位于项目外（例如集中证据盘），此时它不可能进入
            # 项目 diff，无需计算排除前缀，但仍允许使用。
            self._run_relative = ""
        else:
            if self.run_dir == self.project_root:
                raise PathSecurityError("run_dir 不能等于 project_root，否则会排除整个仓库")
            self._run_relative = self.run_dir.relative_to(self.project_root).as_posix()
        self.base_sha = normalize_sha(base_sha)
        self.task_ids = [str(item) for item in (task_ids or [])]
        self.changed_paths = [str(item) for item in (changed_paths or [])]
        # 在执行任何 Git 命令前拒绝越界输入，且保留原始路径用于报错。
        for path in self.changed_paths:
            try:
                normalize_repository_path(path)
            except ValueError as exc:
                raise PathSecurityError(str(exc)) from exc
        if int(round_no) < 1:
            raise ReviewBuildError("round_no 从 1 开始")
        self.round_no = int(round_no)
        self.attempt_id = attempt_id
        self.run_id = run_id or self._infer_run_id()
        if not re.match(r"^[A-Za-z0-9_.-]+$", self.run_id):
            raise ReviewBuildError("run_id 含非法路径字符：%r" % self.run_id)
        self.allow_non_git = bool(allow_non_git)
        self.command_timeout_sec = float(command_timeout_sec)
        # 有效 base 下默认评审 base→HEAD 全部已提交文件与显式路径的并集，
        # 防止调用方只传部分 changed_paths 而漏审已提交变更。其他用户的
        # 未提交 dirty 文件默认仍排除；include_dirty_paths=True 才合并。
        self.include_committed_paths = bool(include_committed_paths)
        self.include_dirty_paths = bool(include_dirty_paths)
        self.warnings: List[str] = []
        self.excluded: List[Dict[str, str]] = []

    def _infer_run_id(self) -> str:
        """优先使用 run_dir 末级目录名；无法推断时使用明确的固定前缀。"""
        name = self.run_dir.name
        if re.match(r"^[A-Za-z0-9_.-]+$", name) and name not in ("evidence", "runs"):
            return name
        return "run-unknown"

    def _git(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        input_bytes: Optional[bytes] = None,
    ) -> subprocess.CompletedProcess:
        """执行只读 Git argv；任何参数都不经过 shell。"""
        command = [
            "git",
            "--no-pager",
            "-c",
            "core.quotepath=false",
        ] + [str(item) for item in args]
        try:
            result = subprocess.run(
                command,
                cwd=str(self.project_root),
                stdin=subprocess.PIPE if input_bytes is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.command_timeout_sec,
                shell=False,
                check=False,
                env=dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C"),
            )
        except FileNotFoundError as exc:
            raise ReviewBuildError("未找到 git 可执行文件") from exc
        except subprocess.TimeoutExpired as exc:
            raise ReviewBuildError("Git 命令超时：%s" % " ".join(command[:3])) from exc
        if check and result.returncode != 0:
            raise ReviewBuildError(
                "Git 命令失败 rc=%d args=%r stderr=%s"
                % (
                    result.returncode,
                    command[1:4],
                    result.stderr.decode("utf-8", errors="replace")[:2000],
                )
            )
        return result

    def _is_git_repo(self) -> bool:
        result = self._git(["rev-parse", "--is-inside-work-tree"], check=False)
        if result.returncode == 0 and result.stdout.strip() == b"true":
            return True
        return False

    def _resolve_project_file(self, relative: str) -> Path:
        """将仓库相对路径解析到项目内，并拒绝符号链接逃逸。"""
        try:
            normalized = normalize_repository_path(relative)
        except ValueError as exc:
            raise PathSecurityError(str(exc)) from exc
        candidate = self.project_root / normalized
        resolved = candidate.resolve()
        try:
            resolved.relative_to(self.project_root)
        except ValueError:
            raise PathSecurityError("路径通过符号链接或 .. 逃逸 project_root：%s" % relative)
        return resolved

    def _exclusion_reason(self, relative: str) -> str:
        normalized = normalize_repository_path(relative)
        if normalized == self._run_relative or normalized.startswith(
            self._run_relative + "/"
        ):
            return "run_evidence_directory"
        # .gnhf 是本技能默认运行产物根。即使调用方把 run_dir 配到别处，
        # 也不能把该目录中的 state/notes/证据误当成任务代码交给评审。
        if normalized == ".gnhf" or normalized.startswith(".gnhf/"):
            return "engineering_runtime_artifact"
        return ""

    def _record_excluded(self, relative: str, reason: str) -> None:
        item = {"path": normalize_repository_path(relative), "reason": reason}
        if item not in self.excluded:
            self.excluded.append(item)

    def _filter_paths(self, paths: Iterable[str]) -> List[str]:
        """去重、校验并过滤运行产物；越界路径直接报错而非静默忽略。"""
        result: List[str] = []
        seen = set()
        for raw in paths:
            try:
                normalized = normalize_repository_path(raw)
            except ValueError as exc:
                raise PathSecurityError(str(exc)) from exc
            reason = self._exclusion_reason(normalized)
            if reason:
                self._record_excluded(normalized, reason)
                continue
            if normalized not in seen:
                seen.add(normalized)
                result.append(normalized)
        return sorted(result)

    def _ignored_paths(self, paths: Sequence[str]) -> set:
        """批量查询被 .gitignore 忽略的路径；查询失败时保守地不排除。"""
        if not paths:
            return set()
        payload = b"\0".join(path.encode("utf-8") for path in paths) + b"\0"
        result = self._git(
            ["check-ignore", "-z", "--stdin"], check=False, input_bytes=payload
        )
        if result.returncode not in (0, 1):
            self.warnings.append("git check-ignore 无法完成，忽略状态未用于过滤")
            return set()
        ignored = set()
        for item in result.stdout.split(b"\0"):
            if item:
                ignored.add(_decode_git_path(item))
        return ignored

    def _all_git_paths(self) -> Tuple[List[str], List[str], bool]:
        """返回候选 tracked 路径、untracked 路径和工作区是否有状态。"""
        # base→HEAD 的已提交文件 + 工作树相对 base 的修改由后续 diff
        # 自动覆盖；name-only 用于确保“已改后又恢复”的文件不会混入。
        head_result = self._git(["rev-parse", "HEAD"], check=False)
        if head_result.returncode != 0:
            raise ReviewBuildError("仓库尚无 HEAD，无法计算 base diff")
        head_sha = head_result.stdout.decode("ascii").strip()

        status = self._git(
            ["status", "--porcelain=v1", "--untracked-files=all", "-z"]
        ).stdout
        dirty = bool(status)

        untracked_result = self._git(
            ["ls-files", "--others", "--exclude-standard", "-z"]
        )
        untracked = [
            _decode_git_path(item)
            for item in untracked_result.stdout.split(b"\0")
            if item
        ]

        # 明确 changed_paths 与当前 untracked 合并。tracked 集合还包含
        # base→HEAD 的提交差异和当前工作树差异，稍后由 git diff 过滤。
        committed = self._git(
            ["diff", "--name-only", "-z", self.merge_base, "HEAD"], check=False
        )
        if committed.returncode != 0:
            raise ReviewBuildError("无法读取 base→HEAD 文件清单")
        committed_paths = [
            _decode_git_path(item)
            for item in committed.stdout.split(b"\0")
            if item
        ]
        tracked_diff = self._git(
            ["diff", "--name-only", "-z", self.merge_base], check=False
        )
        if tracked_diff.returncode != 0:
            raise ReviewBuildError("无法读取工作树 diff 文件清单")
        tracked_paths = committed_paths + [
            _decode_git_path(item)
            for item in tracked_diff.stdout.split(b"\0")
            if item
        ]
        tracked_paths += self.changed_paths
        return tracked_paths, untracked, dirty

    def _committed_git_paths(self) -> List[str]:
        """读取 merge-base→HEAD 的已提交文件，含重命名 NUL 记录的新路径。"""
        committed = self._git(
            ["diff", "--name-only", "-z", "--find-renames", self.merge_base, "HEAD"],
            check=False,
        )
        if committed.returncode != 0:
            raise ReviewBuildError("无法读取 base→HEAD 已提交文件清单")
        return [
            _decode_git_path(item)
            for item in committed.stdout.split(b"\0")
            if item
        ]

    def _parse_numstat(self, payload: bytes) -> Dict[str, Dict[str, Any]]:
        """解析 ``numstat -z``，包括重命名的三段 NUL 记录。

        普通记录是单个 ``add\\tdel\\tpath`` 段；重命名记录依次为
        ``add\\tdel\\t``、旧路径、新路径。二进制统计为 ``-``，对应
        additions/deletions 设为 None，避免伪造行数。
        """
        stats: Dict[str, Dict[str, Any]] = {}
        parts = [
            _decode_git_path(item) for item in payload.split(b"\0") if item
        ]
        index = 0
        while index < len(parts):
            header = parts[index]
            fields = header.split("\t", 2)
            if len(fields) != 3:
                index += 1
                continue
            additions, deletions, path = fields
            index += 1
            old_path = ""
            if not path:
                if index + 1 >= len(parts):
                    break
                old_path = parts[index]
                path = parts[index + 1]
                index += 2
            binary = additions == "-" or deletions == "-"
            item = {
                "path": path,
                "status": "M",
                "additions": None if binary else int(additions or 0),
                "deletions": None if binary else int(deletions or 0),
                "binary": binary,
            }
            if old_path:
                item["old_path"] = old_path
            stats[path] = item
        return stats

    def _parse_name_status(
        self, payload: bytes
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        """解析 -z name-status，返回新路径状态及 new→old 映射。"""
        parts = [
            _decode_git_path(item) for item in payload.split(b"\0") if item
        ]
        statuses: Dict[str, str] = {}
        old_paths: Dict[str, str] = {}
        index = 0
        while index < len(parts):
            status = parts[index]
            if not status:
                index += 1
                continue
            code = status[0]
            index += 1
            if index >= len(parts):
                break
            if code in ("R", "C") and index + 1 < len(parts):
                # 实测 Git -z 顺序：状态、旧路径、新路径。
                old_path = parts[index]
                new_path = parts[index + 1]
                statuses[new_path] = code
                old_paths[new_path] = old_path
                index += 2
            else:
                statuses[parts[index]] = code
                index += 1
        return statuses, old_paths

    def _snapshot_untracked(
        self,
        paths: Sequence[str],
        bundle_dir: Path,
        ignored: set,
    ) -> List[Dict[str, Any]]:
        """逐个复制 untracked 文件并记录大小、sha256 与快照路径。"""
        entries: List[Dict[str, Any]] = []
        for raw in sorted(paths):
            relative = normalize_repository_path(raw)
            reason = self._exclusion_reason(relative)
            if reason:
                self._record_excluded(relative, reason)
                continue
            if relative in ignored:
                self._record_excluded(relative, "ignored")
                continue
            source = self._resolve_project_file(relative)
            if not source.exists():
                # ls-files 与复制之间文件可能被其他进程删除；明确警告，
                # 不能假装快照成功。
                self.warnings.append("untracked 文件在构建期间消失：%s" % relative)
                continue
            if source.is_dir():
                self.warnings.append("untracked 路径是目录，未作为文件快照：%s" % relative)
                continue
            payload = source.read_bytes()
            snapshot_relative = "untracked/" + relative
            destination = bundle_dir / snapshot_relative
            _write_bytes_atomic(destination, payload)
            binary = _looks_binary(payload)
            if binary:
                self.warnings.append(
                    "binary_not_text_reviewed: %s 仅提供元数据/快照，未声称完成文本审查"
                    % relative
                )
            entries.append(
                {
                    "path": relative,
                    "size": len(payload),
                    "sha256": _sha256_bytes(payload),
                    "snapshot_path": snapshot_relative,
                    "binary": binary,
                }
            )
        return entries

    def build(self) -> ReviewBundle:
        """构建并持久化 bundle，返回可序列化的 ReviewBundle。"""
        is_git = self._is_git_repo()
        if not is_git and not self.allow_non_git:
            raise ReviewBuildError(
                "当前目录不是 Git 仓库；只有显式 allow_non_git 才能使用文件快照：%s"
                % self.project_root
            )
        if is_git and not self.base_sha:
            raise ReviewBuildError("Git 评审必须提供 base_sha，不能伪造 base")

        if is_git:
            base = self._git(
                ["rev-parse", "--verify", "%s^{commit}" % self.base_sha]
            ).stdout.decode("ascii").strip()
            self.base_sha = base.lower()
            head_sha = self._git(["rev-parse", "HEAD"]).stdout.decode("ascii").strip()
            merge_base_result = self._git(
                ["merge-base", self.base_sha, head_sha], check=False
            )
            if merge_base_result.returncode != 0:
                raise ReviewBuildError("base 与 HEAD 没有共同祖先，无法安全生成 diff")
            self.merge_base = merge_base_result.stdout.decode("ascii").strip()
            raw_tracked, raw_untracked, dirty = self._all_git_paths()
            if self.changed_paths:
                # 显式 changed_paths 是工作区 dirty 变更的范围边界，不能
                # 因为执行了 git diff 就把其他用户未提交修改一并纳入。
                requested = list(self.changed_paths)
                if self.include_committed_paths:
                    requested.extend(self._committed_git_paths())
                if self.include_dirty_paths:
                    requested.extend(raw_tracked)
                tracked_paths = self._filter_paths(requested)
                untracked_set = set(raw_untracked)
                untracked_paths = [
                    path for path in tracked_paths if path in untracked_set
                ]
                self.warnings.append(
                    "path_scope: 显式 changed_paths 与 base→HEAD 已提交文件合并；"
                    "其他未提交工作区修改默认未纳入"
                )
            else:
                requested = list(raw_tracked)
                if not self.include_committed_paths:
                    # 关闭并集时仍保留显式/当前 dirty 自动发现语义；该
                    # 选项只影响“额外加入全部 committed paths”，不把
                    # 自动发现模式意外收窄。
                    requested = raw_tracked
                tracked_paths = self._filter_paths(requested)
                untracked_paths = self._filter_paths(raw_untracked)
            ignored = self._ignored_paths(untracked_paths)
            untracked_paths = [path for path in untracked_paths if path not in ignored]
            for path in ignored:
                self._record_excluded(path, "ignored")
        else:
            self.merge_base = None
            head_sha = None
            dirty = None
            tracked_paths = []
            untracked_paths = self._filter_paths(self.changed_paths)
            ignored = set()
            self.warnings.append(
                "non_git_mode: 无 Git 历史/merge-base，仅快照显式 changed_paths；"
                "不具备回滚能力，base/head 均为 null"
            )
            if not self.changed_paths:
                self.warnings.append("non_git_empty_paths: 未提供显式文件清单")

        # 先计算临时 diff hash，再生成含唯一 bundle_id 的目录。最终 hash
        # 只由 patch 与 untracked 内容决定，不受 bundle_id/round 影响。
        if is_git:
            if tracked_paths:
                # :(literal) 阻止路径中的 * ? [ ] 或冒号被 Git 解释为
                # pathspec pattern；所有用户输入仍位于 -- 之后。
                path_args = ["--"] + [":(literal)" + path for path in tracked_paths]
                patch_result = self._git(
                    ["diff", "--binary", "--find-renames", self.merge_base] + path_args
                )
                numstat_result = self._git(
                    ["diff", "--numstat", "-z", "--find-renames", self.merge_base]
                    + path_args
                )
                name_status_result = self._git(
                    ["diff", "--name-status", "-z", "--find-renames", self.merge_base]
                    + path_args
                )
            else:
                # 关键安全语义：空 pathspec 不能传给 git diff，否则它表示
                # 全仓。候选集为空时无需执行 diff，直接使用确定的空内容；
                # numstat/name-status 也保持 None，最终文件清单为空。
                patch_result = None
                numstat_result = None
                name_status_result = None
            patch_payload = patch_result.stdout if patch_result is not None else b""
            status_payload = self._git(
                ["status", "--porcelain=v1", "--untracked-files=all"]
            ).stdout
        else:
            patch_payload = b""
            numstat_result = None
            name_status_result = None
            status_payload = b""

        diff_digest = hashlib.sha256()
        diff_digest.update(patch_payload)
        # untracked 内容在下面复制时按路径排序后加入。
        preview_entries: List[Tuple[str, bytes]] = []
        for path in untracked_paths:
            source = self._resolve_project_file(path)
            if source.is_file():
                payload = source.read_bytes()
                preview_entries.append((path, payload))
        for path, payload in sorted(preview_entries):
            diff_digest.update(path.encode("utf-8"))
            diff_digest.update(b"\0")
            diff_digest.update(_sha256_bytes(payload).encode("ascii"))
            diff_digest.update(b"\0")
        diff_hash = diff_digest.hexdigest()

        bundle_id = "rb-r%d-%s-%s" % (
            self.round_no,
            diff_hash[:12],
            uuid.uuid4().hex[:8],
        )
        bundle_relative = Path("evidence") / "review" / bundle_id
        bundle_dir = self.run_dir / bundle_relative
        bundle_dir.mkdir(parents=True, exist_ok=False)
        _write_bytes_atomic(bundle_dir / "tracked.patch", patch_payload)
        if status_payload:
            _write_bytes_atomic(bundle_dir / "git-status.txt", status_payload)

        untracked_entries = self._snapshot_untracked(
            untracked_paths, bundle_dir, ignored
        )

        tracked_files: List[Dict[str, Any]] = []
        if is_git and numstat_result is not None:
            stats = self._parse_numstat(numstat_result.stdout)
            name_statuses, rename_old_paths = (
                self._parse_name_status(name_status_result.stdout)
                if name_status_result is not None
                else ({}, {})
            )
            for path in sorted(stats):
                item = stats[path]
                item["status"] = name_statuses.get(path, "M")
                if path in rename_old_paths:
                    item["old_path"] = rename_old_paths[path]
                if item["binary"]:
                    self.warnings.append(
                        "binary_not_text_reviewed: %s 未进行文本语义审查" % path
                    )
                tracked_files.append(item)

        empty_diff = len(patch_payload) == 0 and not untracked_entries
        status = "unverifiable" if empty_diff else "completed"
        reason = "empty_diff" if empty_diff else ""
        if empty_diff:
            self.warnings.append(
                "empty_diff: tracked patch 为空且没有 untracked 快照；"
                "不得制造已审查代码结论"
            )

        base_data = (
            {"ref": "provided_base_sha", "sha": self.base_sha}
            if is_git
            else {"ref": None, "sha": None}
        )
        head_data = (
            {"sha": head_sha, "worktree_dirty": bool(dirty)}
            if is_git
            else {"sha": None, "worktree_dirty": None}
        )
        bundle = ReviewBundle(
            bundle_id=bundle_id,
            run_id=self.run_id,
            diff_hash=diff_hash,
            base=base_data,
            head=head_data,
            merge_base=self.merge_base,
            task_ids=self.task_ids,
            attempt_id=self.attempt_id,
            round=self.round_no,
            tracked={
                "patch_path": "tracked.patch",
                "files": tracked_files,
            },
            untracked=untracked_entries,
            excluded=self.excluded,
            changed_paths=sorted(set(tracked_paths) | set(untracked_paths)),
            created_at=utc_now(),
            warnings=self.warnings,
            status=status,
            reason=reason,
            mode="git" if is_git else "non_git",
            bundle_dir=bundle_relative.as_posix(),
            run_dir=str(self.run_dir),
            project_root=str(self.project_root),
            schema_version=SCHEMA_VERSION,
        )
        write_json_atomic(bundle_dir / "bundle.json", bundle.to_dict())
        return bundle


class ReviewService:
    """对同一 Bundle 串行执行两次独立评审并聚合。"""

    def __init__(
        self,
        gateway: Any,
        evidence_store: EvidenceStore,
        *,
        agent_types: Optional[Mapping[str, str]] = None,
        max_attempts: int = 2,
    ) -> None:
        if hasattr(gateway, "invoke"):
            gateway = gateway.invoke
        if not callable(gateway):
            raise TypeError("gateway 必须可调用，或提供 invoke(agent_type, task, context)")
        self.gateway = gateway
        self.store = evidence_store
        self.agent_types = {"spec": "spec", "standards": "standards"}
        self.agent_types.update(dict(agent_types or {}))
        if max_attempts != 2:
            # 架构只允许一次有界重试，即总尝试次数固定为 2；不开放无限重试。
            raise ValueError("max_attempts 只能为 2（首次 + 一次重试）")
        self.max_attempts = 2

    # ------------------------------------------------------------------ #
    # 输入读取与缓存
    # ------------------------------------------------------------------ #
    def _project_root(self, bundle: ReviewBundle) -> Path:
        if bundle.project_root:
            return Path(bundle.project_root).expanduser().resolve()
        return self.store.run_dir.parent.resolve()

    def _bundle_directory(self, bundle: ReviewBundle) -> Path:
        if bundle.bundle_dir:
            candidate = self.store.run_dir / bundle.bundle_dir
        else:
            candidate = (
                self.store.run_dir
                / "evidence"
                / "review"
                / bundle.bundle_id
            )
        resolved = candidate.resolve()
        try:
            resolved.relative_to(self.store.run_dir)
        except ValueError:
            raise PathSecurityError("bundle_dir 逃逸 run_dir：%s" % bundle.bundle_dir)
        return resolved

    def _read_document(
        self,
        value: Optional[Union[str, Path]],
        axis: str,
        project_root: Path,
    ) -> Dict[str, Any]:
        """读取显式 Spec/Standards；绝对只读输入允许位于项目外。"""
        if value is None or not str(value).strip():
            return {
                "axis": axis,
                "present": False,
                "path": None,
                "content": "",
                "sha256": hash_text(""),
                "reason": "未提供文档路径",
            }
        raw = Path(str(value)).expanduser()
        path = raw if raw.is_absolute() else project_root / raw
        try:
            resolved = path.resolve()
            content = resolved.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {
                "axis": axis,
                "present": False,
                "path": str(path),
                "content": "",
                "sha256": hash_text(""),
                "reason": "文档不存在：%s" % path,
            }
        except OSError as exc:
            return {
                "axis": axis,
                "present": False,
                "path": str(path),
                "content": "",
                "sha256": hash_text(""),
                "reason": "文档不可读：%s" % exc,
                "read_error": True,
            }
        if not content.strip():
            return {
                "axis": axis,
                "present": False,
                "path": str(resolved),
                "content": "",
                "sha256": hash_text(""),
                "reason": "文档内容为空：%s" % resolved,
            }
        try:
            display_path = resolved.relative_to(project_root).as_posix()
        except ValueError:
            # 绝对只读输入可以位于项目外；只记录来源，不赋予写权限。
            display_path = str(resolved)
        return {
            "axis": axis,
            "present": True,
            "path": display_path,
            "content": content,
            "sha256": hash_text(content),
            "reason": "",
        }

    def _find_previous_verdict(
        self,
        bundle: ReviewBundle,
        spec_hash: str,
        standards_hash: str,
        input_hash: str,
    ) -> Optional[ReviewVerdict]:
        """查找同输入旧 verdict，但只把它当作原始证据索引。

        ``verdict.json`` 位于普通证据目录，可能被人为修改。因此这里只读取
        ``bundle_id``、轮次和输入哈希等**定位信息**；返回前必须由
        :meth:`_rebuild_axes_from_raw_evidence` 从原始 review 输出重建 axes
        与 findings。旧 verdict 的 status/overall_passed/counts/gaps 一律
        不参与复用决策。
        """
        review_root = self.store.evidence_dir / "review"
        if not review_root.is_dir():
            return None
        candidates: List[Tuple[int, str, ReviewVerdict]] = []
        for path in review_root.glob("*/verdict.json"):
            try:
                data = read_json(path)
                previous = ReviewVerdict.from_dict(data)
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                # 损坏的旧 verdict 不能作为缓存命中；新评审仍会真实执行，
                # 并写入当前 bundle 的独立文件。
                continue
            if previous.run_id != bundle.run_id:
                continue
            if previous.diff_hash != bundle.diff_hash:
                continue
            if previous.spec_hash != spec_hash:
                continue
            if previous.standards_hash != standards_hash:
                continue
            if previous.metadata.get("verdict_input_hash") != input_hash:
                continue
            candidates.append((previous.round, previous.created_at, previous))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        return candidates[-1][2]

    def _rebuild_axes_from_raw_evidence(
        self,
        previous: ReviewVerdict,
        bundle: ReviewBundle,
        *,
        project_root: Path,
        spec_document: Mapping[str, Any],
        standards_document: Mapping[str, Any],
        allowed_paths: set,
        finding_history: Mapping[str, Mapping[str, Any]],
        na_approvals: Mapping[str, Any],
        spec_hash: str,
        standards_hash: str,
    ) -> Tuple[Dict[str, Any], List[ReviewFinding], List[str]]:
        """从 EvidenceStore 中的原始 axis 输出重建评审结论。

        只接受属于旧 bundle、review stage、对应 axis 且 schema 合法的
        记录；输出文件必须与 evidence index 的 SHA-256/size 一致。N/A 和
        缺失文档轴没有 gateway 输出，因此从当次已验证的 N/A 输入重建，
        而不是信任旧 axes。任一必要轴无法重建时抛出 ReviewSchemaError，
        调用方应放弃缓存并重新调用 Agent。
        """
        records = [
            record
            for record in self.store.list_records()
            if record.stage == "review"
            and record.metadata.get("bundle_id") == previous.bundle_id
        ]
        axes: Dict[str, Any] = {}
        findings: List[ReviewFinding] = []
        evidence_ids: List[str] = []
        for axis, document in (
            ("spec", spec_document),
            ("standards", standards_document),
        ):
            if axis in na_approvals:
                approval = na_approvals[axis]
                # N/A 证据同样必须来自旧 bundle 的 skipped 记录，不能仅凭
                # 当前请求中的理由伪造“以前已经审批”的证据链。
                na_records = [
                    record for record in records
                    if record.kind == "review-na-%s" % axis
                    and record.status == "skipped"
                ]
                if not na_records:
                    raise ReviewSchemaError("旧 N/A 原始证据缺失: %s" % axis)
                record = na_records[-1]
                axes[axis] = {
                    "status": "not_applicable",
                    "summary": approval["reason"],
                    "findings": [],
                    "evidence_ids": [record.evidence_id],
                    "attempts": 0,
                    "document_sha256": approval["document_sha256"],
                }
                evidence_ids.append(record.evidence_id)
                continue
            if not document.get("present"):
                # 缺文档且无 N/A 时本应为 na_pending；这种状态不应复用为
                # 通过，直接要求重新执行当前输入分支。
                raise ReviewSchemaError("缺文档轴不能复用旧 verdict: %s" % axis)

            axis_records = [
                record for record in records
                if record.kind == "review-%s" % axis
                and record.metadata.get("schema_valid") is True
            ]
            if not axis_records:
                raise ReviewSchemaError("旧 axis 原始证据缺失: %s" % axis)
            record = axis_records[-1]
            try:
                output_path = self.store.resolve_record_output(record)
                payload = output_path.read_bytes()
            except (OSError, EvidenceError, ValueError) as exc:
                raise ReviewSchemaError("旧 axis 输出不可读: %s" % axis) from exc
            if hashlib.sha256(payload).hexdigest() != record.output_sha256:
                raise ReviewSchemaError("旧 axis 输出哈希不符: %s" % axis)
            if len(payload) != record.output_size_bytes:
                raise ReviewSchemaError("旧 axis 输出大小不符: %s" % axis)
            try:
                data = parse_review_output(
                    payload.decode("utf-8", errors="replace"),
                    axis,
                    previous.bundle_id,
                )
                axis_findings = self._parse_findings(
                    data,
                    axis,
                    bundle,
                    allowed_paths,
                    previous.round,
                    finding_history,
                )
            except (ReviewSchemaError, UnicodeError) as exc:
                raise ReviewSchemaError("旧 axis 输出无法重建: %s" % axis) from exc
            blocking = sum(1 for item in axis_findings if item.blocking)
            axis_status = "failed" if blocking else "passed"
            axes[axis] = {
                "status": axis_status,
                "summary": data.get("summary", ""),
                "findings": axis_findings,
                "evidence_ids": [record.evidence_id],
                "request_ids": [str(record.metadata.get("request_id", "") or "")],
                "attempts": int(record.metadata.get("attempt", 1) or 1),
                "review_id": "%s:%s" % (previous.bundle_id, axis),
                "error_code": "",
                "raw_status": str(record.metadata.get("gateway_status", "")),
                "document_path": document["path"],
                "document_sha256": (
                    spec_hash if axis == "spec" else standards_hash
                ),
            }
            findings.extend(axis_findings)
            evidence_ids.append(record.evidence_id)
        return axes, findings, evidence_ids

    # ------------------------------------------------------------------ #
    # Gateway 调用与 findings 校验
    # ------------------------------------------------------------------ #
    def _build_context(
        self,
        bundle: ReviewBundle,
        axis: str,
        document: Mapping[str, Any],
        *,
        objective: str,
        acceptance_criteria: Sequence[str],
        project_constraints: Sequence[str],
        task_ids: Sequence[str],
        round_no: int,
        attempt: int,
        previous_findings: Sequence[Mapping[str, Any]],
    ) -> Dict[str, Any]:
        """为单个轴创建全新字典，不引用另一轴的上下文对象。"""
        bundle_dir = self._bundle_directory(bundle)
        common = {
            "run_id": bundle.run_id,
            "bundle_id": bundle.bundle_id,
            "review_id": "%s:%s" % (bundle.bundle_id, axis),
            "review_type": axis,
            "round": round_no,
            "attempt": attempt,
            "task_ids": list(task_ids),
            "changed_paths": list(bundle.changed_paths),
            "diff_hash": bundle.diff_hash,
            "bundle": bundle.to_dict(),
            "bundle_dir": str(bundle_dir),
            "tracked_patch_path": str(bundle_dir / "tracked.patch"),
            "untracked_dir": str(bundle_dir / "untracked"),
            "output_schema": {
                "schema_version": 1,
                "review_type": axis,
                "bundle_id": bundle.bundle_id,
                "status": "completed",
                "summary": "string",
                "findings": [
                    {
                        "finding_id": "string",
                        "severity": "P0|P1|P2|P3",
                        "category": "string",
                        "title": "string",
                        "description": "string",
                        "file": "repo-relative path",
                        "line_start": 1,
                        "line_end": 1,
                        "evidence_refs": ["ev-..."],
                        "task_id": "string",
                        "acceptance_criterion": "AC-...",
                        "suggested_fix": "string",
                        "confidence": "high|medium|low",
                    }
                ],
            },
        }
        if axis == "spec":
            common.update(
                {
                    "objective": objective,
                    "acceptance_criteria": list(acceptance_criteria),
                    "spec_doc": dict(document),
                    "previous_findings": list(previous_findings),
                    "isolation_rule": (
                        "你只能执行 Spec 轴评审；不要读取或推测 Standards 轴结论，"
                        "也不要输出双轴合并结果。"
                    ),
                }
            )
        else:
            common.update(
                {
                    "standards_doc": dict(document),
                    "project_constraints": list(project_constraints),
                    "previous_findings": list(previous_findings),
                    "isolation_rule": (
                        "你只能执行 Standards 轴评审；上下文不包含 Spec 文档、"
                        "Spec findings 或另一轴对话历史。"
                    ),
                }
            )
        return common

    def _invoke_once(
        self, agent_type: str, task: str, context: Dict[str, Any]
    ) -> AgentCallResult:
        try:
            raw = self.gateway(agent_type, task, context)
            return AgentCallResult.from_adapter(raw)
        except Exception as exc:
            # gateway 异常是不可伪造的调用失败；保留类型和脱敏后的消息。
            return AgentCallResult(
                success=False,
                error="%s: %s" % (type(exc).__name__, exc),
                status="error",
            )

    def _allowed_finding_paths(
        self,
        bundle: ReviewBundle,
        project_root: Path,
        document_paths: Sequence[str],
    ) -> set:
        allowed = set()
        for item in bundle.tracked.get("files", []):
            for path_key in ("path", "old_path"):
                if item.get(path_key):
                    allowed.add(normalize_repository_path(item[path_key]))
        for item in bundle.untracked:
            if item.get("path"):
                allowed.add(normalize_repository_path(item["path"]))
        for raw in document_paths:
            if not raw:
                continue
            path = Path(str(raw)).expanduser()
            if not path.is_absolute():
                path = project_root / path
            try:
                relative = path.resolve().relative_to(project_root)
            except (ValueError, OSError):
                continue
            allowed.add(relative.as_posix())
        return allowed

    def _parse_findings(
        self,
        data: Mapping[str, Any],
        axis: str,
        bundle: ReviewBundle,
        allowed_paths: set,
        round_no: int,
        finding_history: Mapping[str, Mapping[str, Any]],
    ) -> List[ReviewFinding]:
        """构造并校验 findings，处理无效定位与跨轮指纹。"""
        findings: List[ReviewFinding] = []
        for raw_item in data.get("findings", []):
            if not isinstance(raw_item, dict):
                raise ReviewSchemaError("findings 的每一项必须是 object")
            item = dict(raw_item)
            item["review_type"] = axis
            # Agent 无权自行宣布 finding 已修复或指定首轮编号。这些状态
            # 只能由可信的跨轮 history/聚合器设置，否则 P1 可通过自报
            # fixed/accepted 绕过阻断。
            item.pop("status", None)
            item.pop("first_seen_round", None)
            original_severity = str(item.get("severity", "")).upper()
            if item.get("file"):
                try:
                    item["file"] = normalize_repository_path(item["file"])
                except ValueError:
                    # 保留原始非法定位用于审计；清空 file 后由后续白名单
                    # 逻辑标记 invalid_evidence。P0/P1 无其他证据时降级。
                    item.setdefault("extra", {})
                    if not isinstance(item["extra"], dict):
                        raise ReviewSchemaError("finding.extra 必须是 object")
                    item["extra"]["invalid_file"] = str(item["file"])
                    item["extra"]["invalid_evidence"] = True
                    item["file"] = ""
            # P0/P1 完全没有定位信息时，先降为 P2 再通过数据类校验，
            # 同时保留原始级别和降级原因；不能让它成为阻断依据。
            if original_severity in ("P0", "P1"):
                if not item.get("file") and not item.get("evidence_refs"):
                    item["severity"] = "P2"
                    item.setdefault("extra", {})
                    if not isinstance(item["extra"], dict):
                        raise ReviewSchemaError("finding.extra 必须是 object")
                    item["extra"]["downgraded_from"] = original_severity
                    item["extra"]["downgrade_reason"] = "missing_file_or_evidence_refs"
            try:
                finding = ReviewFinding.from_dict(item)
            except (TypeError, ValueError) as exc:
                raise ReviewSchemaError("非法 finding：%s" % exc) from exc

            if finding.file and finding.file not in allowed_paths:
                finding.extra["invalid_evidence"] = True
                finding.extra["invalid_file"] = finding.file
                if not finding.evidence_refs and finding.severity in ("P0", "P1"):
                    original = finding.severity
                    finding.severity = "P2"
                    finding.extra["downgraded_from"] = original
                    finding.extra["downgrade_reason"] = "file_not_in_bundle_or_documents"

            fingerprint = finding.fingerprint()
            history = finding_history.get(fingerprint, {})
            finding.first_seen_round = int(
                history.get("first_seen_round", round_no) or round_no
            )
            previous_status = history.get("status", "open")
            # 本轮再次报告同一问题即说明未修复；只有用户明确 accepted 的
            # 历史结论继续保持 accepted，不能由 Agent 自行宣称 fixed。
            finding.status = "accepted" if previous_status == "accepted" else "open"
            findings.append(finding)
        return findings

    def _review_axis(
        self,
        bundle: ReviewBundle,
        axis: str,
        document: Mapping[str, Any],
        *,
        objective: str,
        acceptance_criteria: Sequence[str],
        project_constraints: Sequence[str],
        task_ids: Sequence[str],
        round_no: int,
        task_id: str,
        attempt_id: str,
        iter_index: int,
        allowed_paths: set,
        finding_history: Mapping[str, Mapping[str, Any]],
    ) -> Dict[str, Any]:
        """执行一个轴的全部尝试；任何协议失败都不会变成通过。"""
        if document.get("read_error"):
            return {
                "status": "unverifiable",
                "summary": document["reason"],
                "findings": [],
                "evidence_ids": [],
                "attempts": 0,
                "error_code": "review_document_unreadable",
            }
        if not document.get("present"):
            # 没有显式 N/A 时由上层生成 na_pending；本函数不应发起调用。
            return {
                "status": "na_pending",
                "summary": document["reason"],
                "findings": [],
                "evidence_ids": [],
                "attempts": 0,
                "error_code": "review_input_missing",
            }

        agent_type = self.agent_types[axis]
        task = (
            "你是独立 Spec 评审员。只依据给定 objective、AC、Spec 和 bundle "
            "核对需求与验收；只输出符合 output_schema 的单个 JSON 对象。"
            if axis == "spec"
            else
            "你是独立 Standards 评审员。只依据给定 Standards、项目约束和 bundle "
            "核对架构、测试、安全与工程标准；只输出符合 output_schema 的 JSON。"
        )
        evidence_ids: List[str] = []
        request_ids: List[str] = []
        last_error = ""
        last_result: Optional[AgentCallResult] = None
        last_data: Optional[Dict[str, Any]] = None
        last_findings: List[ReviewFinding] = []

        for attempt in range(1, self.max_attempts + 1):
            context = self._build_context(
                bundle,
                axis,
                document,
                objective=objective,
                acceptance_criteria=acceptance_criteria,
                project_constraints=project_constraints,
                task_ids=task_ids,
                round_no=round_no,
                attempt=attempt,
                previous_findings=[],
            )
            result = self._invoke_once(agent_type, task, context)
            last_result = result
            request_ids.append(result.request_id)
            try:
                if not result.success or result.timed_out:
                    raise ReviewSchemaError(
                        result.error
                        or ("review gateway 超时" if result.timed_out else "gateway 调用失败")
                    )
                data = parse_review_output(result.output, axis, bundle.bundle_id)
                findings = self._parse_findings(
                    data,
                    axis,
                    bundle,
                    allowed_paths,
                    round_no,
                    finding_history,
                )
            except ReviewSchemaError as exc:
                last_error = str(exc)
                record = self.store.record_review(
                    axis,
                    result,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    bundle_id=bundle.bundle_id,
                    iter_index=iter_index,
                    summary="第 %d 次评审协议失败：%s" % (attempt, last_error),
                    status="error",
                    error_type="review_schema_or_gateway_error",
                    metadata={
                        "round": round_no,
                        "attempt": attempt,
                        "review_id": context["review_id"],
                        "schema_valid": False,
                    },
                )
                evidence_ids.append(record.evidence_id)
                continue

            blocking = sum(1 for item in findings if item.blocking)
            axis_status = "failed" if blocking else "passed"
            record = self.store.record_review(
                axis,
                result,
                task_id=task_id,
                attempt_id=attempt_id,
                bundle_id=bundle.bundle_id,
                iter_index=iter_index,
                summary=data.get("summary", ""),
                status="failed" if axis_status == "failed" else "passed",
                findings=findings,
                metadata={
                    "round": round_no,
                    "attempt": attempt,
                    "review_id": context["review_id"],
                    "schema_valid": True,
                    "axis_status": axis_status,
                    "blocking_count": blocking,
                    "finding_fingerprints": [item.fingerprint() for item in findings],
                },
            )
            evidence_ids.append(record.evidence_id)
            last_data = data
            last_findings = findings
            return {
                "status": axis_status,
                "summary": data.get("summary", ""),
                "findings": findings,
                "evidence_ids": evidence_ids,
                "request_ids": request_ids,
                "attempts": attempt,
                "review_id": context["review_id"],
                "error_code": "",
                "raw_status": result.status,
            }

        assert last_result is not None
        return {
            "status": "unverifiable",
            "summary": "两次尝试均未得到合法评审：%s" % last_error,
            "findings": [],
            "evidence_ids": evidence_ids,
            "request_ids": request_ids,
            "attempts": self.max_attempts,
            "review_id": "%s:%s" % (bundle.bundle_id, axis),
            "error_code": "review_unverifiable",
            "raw_status": last_result.status,
        }

    # ------------------------------------------------------------------ #
    # D1-D6、测试与聚合
    # ------------------------------------------------------------------ #
    def _normalize_dimensions(
        self,
        dimension_results: Optional[Union[Mapping[str, Any], Sequence[Any]]],
        evidence_ids: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        """规范化 D1-D6；只要调用方提供该参数，缺失维度也不能默认通过。

        同时接受 ``[{"id": "D1", ...}]`` 与 ``{"D1": {...}}``。映射的值
        可以是状态字符串或完整字典；非法项保留为额外 INVALID 阻断项，
        防止调用方写错维度键后被静默忽略。
        """
        if dimension_results is None:
            # None 表示调用方未启用可选的 D1-D6 聚合（例如仅运行双轴的
            # 独立评审场景），不虚构六项检查结果。显式传 {} 则不同：
            # 调用方声明提供 D1-D6 但为空，下方会补齐六项 unverifiable。
            return []
        raw_items: List[Tuple[str, Any]] = []
        if isinstance(dimension_results, Mapping):
            raw_items = [(str(key), value) for key, value in dimension_results.items()]
        elif isinstance(dimension_results, Sequence) and not isinstance(
            dimension_results, (str, bytes, bytearray)
        ):
            for raw in dimension_results:
                if isinstance(raw, Mapping):
                    raw_items.append(
                        (
                            str(raw.get("id") or raw.get("dimension") or raw.get("name") or ""),
                            raw,
                        )
                    )
                else:
                    raw_items.append(("", raw))
        else:
            raw_items = [("", dimension_results)]

        by_id: Dict[str, Dict[str, Any]] = {}
        invalid_items: List[Dict[str, Any]] = []
        status_aliases = {
            "pass": "pass",
            "passed": "pass",
            "fail": "fail",
            "failed": "fail",
            "unverifiable": "unverifiable",
            "error": "unverifiable",
            "skipped": "unverifiable",
            "needs_info": "unverifiable",
        }
        for index, (key, raw) in enumerate(raw_items):
            if isinstance(raw, Mapping):
                item = dict(raw)
            elif isinstance(raw, str):
                item = {"status": raw}
            else:
                item = {"status": "unverifiable", "reason": "维度结果不是 object/string"}
            dimension_id = str(
                item.get("id") or item.get("dimension") or item.get("name") or key or ""
            ).upper()
            invalid_id = dimension_id not in {"D1", "D2", "D3", "D4", "D5", "D6"}
            if invalid_id:
                dimension_id = "INVALID-%d" % index
                item["status"] = "unverifiable"
                item["reason"] = "非法维度 ID：%r" % key
            raw_status = str(item.get("status", "unverifiable")).strip().lower()
            status = status_aliases.get(raw_status, "unverifiable")
            if raw_status not in status_aliases:
                item["reason"] = "未知维度状态 %r，按 unverifiable 处理" % raw_status
            refs = item.get("evidence_refs") or item.get("evidence_ids") or []
            if isinstance(refs, str):
                refs = [refs]
            refs = [str(ref) for ref in refs if str(ref)]
            # 显式 pass 必须带证据，否则与“未发现问题但无法验证”无法区分。
            if status == "pass" and not refs:
                status = "unverifiable"
                item["reason"] = "pass 维度缺少 evidence_refs"
            normalized = {
                "id": dimension_id,
                "status": status,
                "critical": bool(item.get("critical", item.get("blocking", True))),
                "requirement_ids": item.get("requirement_ids", []),
                "acceptance_criteria": item.get("acceptance_criteria", []),
                "evidence_refs": refs,
                "gap": item.get("gap") or item.get("reason") or item.get("summary") or "",
                "rollback_target": item.get("rollback_target", ""),
                "summary": item.get("summary", ""),
            }
            if invalid_id:
                invalid_items.append(normalized)
            else:
                by_id[dimension_id] = normalized
        for number in range(1, 7):
            dimension_id = "D%d" % number
            if dimension_id not in by_id:
                by_id[dimension_id] = {
                    "id": dimension_id,
                    "status": "unverifiable",
                    "critical": True,
                    "evidence_refs": list(evidence_ids or []),
                    "gap": "调用方未提供该维度结果",
                    "rollback_target": "",
                    "requirement_ids": [],
                    "acceptance_criteria": [],
                    "summary": "",
                }
        # 非法 ID 也保留，防止调用方传错键后被静默丢弃。
        return [by_id[key] for key in sorted(by_id)] + invalid_items

    def _resolve_test_status(
        self,
        test_status: Optional[str],
        test_evidence_ids: Optional[Sequence[str]],
        iter_index: int,
        test_na_reason: str,
        approved_by: str,
        approved_at: str,
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """解析测试状态；未显式传入时只读取真实 test 类型证据。"""
        ids = [str(item) for item in (test_evidence_ids or [])]
        if test_status is None:
            records = [
                record
                for record in self.store.list_records()
                if record.kind == "test"
                and (not iter_index or record.iter_index == iter_index)
            ]
            if records:
                latest = records[-1]
                test_status = latest.status
                ids = ids or [latest.evidence_id]
            else:
                test_status = "missing"
        status = str(test_status or "missing").strip().lower()
        aliases = {
            "passed": "passed",
            "pass": "passed",
            "failed": "failed",
            "fail": "failed",
            "error": "error",
            "timeout": "error",
            "skipped": "skipped",
            "needs_info": "needs_info",
            "missing": "missing",
            "not_run": "missing",
            "unverifiable": "unverifiable",
        }
        normalized = aliases.get(status, "unverifiable")
        approval = None
        if normalized in ("skipped", "missing", "not_applicable") and test_na_reason.strip():
            normalized = "not_applicable"
            approval = {
                "axis": "tests",
                "reason": test_na_reason.strip(),
                # 只有显式理由而没有 approver 时，如实标记来源，不虚构
                # 审批人身份；调用方传入 approved_by 时保留真实值。
                "approved_by": approved_by.strip() or "explicit_na_reason",
                "approval_source": (
                    "user_approval" if approved_by.strip() else "explicit_na_reason"
                ),
                "approved_at": approved_at or utc_now(),
                "evidence_ids": ids,
            }
        if normalized == "passed":
            if not ids:
                normalized = "unverifiable"
            else:
                # 防止调用方只传 test_status=passed 或伪造一个 evidence_id。
                # 所有引用必须能在本 run 的统一证据索引中找到，且每条都
                # 是显式 passed；失败/错误证据按更保守结论处理。
                test_records = {
                    record.evidence_id: record
                    for record in self.store.list_records()
                    if record.kind == "test"
                }
                selected = [test_records.get(evidence_id) for evidence_id in ids]
                if any(record is None for record in selected):
                    normalized = "unverifiable"
                elif any(record.status == "failed" for record in selected):
                    normalized = "failed"
                elif any(record.status != "passed" for record in selected):
                    normalized = "unverifiable"
                elif any(record.returncode not in (0, None) for record in selected):
                    # 不允许 status=passed 与真实非零退出码共存时仍放行。
                    normalized = "failed"
                elif any(record.returncode is None for record in selected):
                    # 测试命令证据必须能证明进程确实启动并返回退出码。
                    normalized = "unverifiable"
        result = {
            "status": normalized,
            "evidence_ids": ids,
            "required": True,
            "summary": "test_status=%s" % normalized,
        }
        return result, approval

    def review(
        self,
        bundle: ReviewBundle,
        *,
        spec_doc: Optional[Union[str, Path]] = None,
        standards_doc: Optional[Union[str, Path]] = None,
        objective: str = "",
        acceptance_criteria: Optional[Sequence[str]] = None,
        project_constraints: Optional[Sequence[str]] = None,
        document_paths: Optional[Sequence[str]] = None,
        dimension_results: Optional[Sequence[Mapping[str, Any]]] = None,
        d1_d6_results: Optional[Sequence[Mapping[str, Any]]] = None,
        test_status: Optional[str] = None,
        test_evidence_ids: Optional[Sequence[str]] = None,
        test_na_reason: str = "",
        spec_na_reason: str = "",
        standards_na_reason: str = "",
        approved_by: str = "",
        approved_at: str = "",
        finding_history: Optional[Mapping[str, Mapping[str, Any]]] = None,
        task_id: str = "",
        attempt_id: str = "",
        iter_index: int = 0,
        task_ids: Optional[Sequence[str]] = None,
        reuse: bool = True,
    ) -> ReviewVerdict:
        """执行或复用双轴评审，并把 verdict/summary 写入当前 bundle。"""
        if not isinstance(bundle, ReviewBundle):
            bundle = ReviewBundle.from_dict(bundle)
        if bundle.run_id != self.store.run_id:
            raise ReviewError(
                "bundle run_id=%s 与 evidence store=%s 不一致"
                % (bundle.run_id, self.store.run_id)
            )
        if bundle.status == "unverifiable" and bundle.reason == "empty_diff":
            # 空 diff 不调用 Agent。仍生成明确 verdict，防止上层把
            # “没有评审发现”误解为“没有代码问题”。
            verdict = ReviewVerdict(
                run_id=bundle.run_id,
                bundle_id=bundle.bundle_id,
                diff_hash=bundle.diff_hash,
                status="unverifiable",
                exit_code=EXIT_FAILED,
                error_code="empty_diff",
                round=bundle.round,
                summary="空 diff：没有 tracked patch 或 untracked 文件，评审不可验证",
                axes={},
                dimensions=[],
                test={"status": "not_evaluated", "evidence_ids": []},
                metadata={"verdict_input_hash": "", "bundle_dir": bundle.bundle_dir},
            )
            return self._persist_verdict(bundle, verdict, "# 评审不可验证\n\nempty_diff\n")

        project_root = self._project_root(bundle)
        criteria = [str(item) for item in (acceptance_criteria or [])]
        constraints = [str(item) for item in (project_constraints or [])]
        all_task_ids = [str(item) for item in (task_ids or bundle.task_ids)]
        history = dict(finding_history or {})
        dimensions_input = (
            dimension_results if dimension_results is not None else d1_d6_results
        )

        spec_document = self._read_document(spec_doc, "spec", project_root)
        standards_document = self._read_document(
            standards_doc, "standards", project_root
        )
        spec_hash = spec_document["sha256"]
        standards_hash = standards_document["sha256"]
        objective_hash = hash_json(
            {"objective": objective, "acceptance_criteria": criteria}
        )
        dimensions = self._normalize_dimensions(dimensions_input, test_evidence_ids)
        test_result, test_approval = self._resolve_test_status(
            test_status,
            test_evidence_ids,
            iter_index,
            test_na_reason,
            approved_by,
            approved_at,
        )

        na_approvals: Dict[str, Any] = {}
        for axis, document, reason in (
            ("spec", spec_document, spec_na_reason),
            ("standards", standards_document, standards_na_reason),
        ):
            if document["present"] or not str(reason).strip():
                continue
            na_approvals[axis] = {
                "axis": axis,
                "reason": str(reason).strip(),
                # 显式 --spec-na-reason/--standards-na-reason 本身就是架构
                # 认可的用户批准；approved_by 可选，缺省时不得冒充真人。
                "approved_by": approved_by.strip() or "explicit_na_reason",
                "approval_source": (
                    "user_approval" if approved_by.strip() else "explicit_na_reason"
                ),
                "approved_at": approved_at or utc_now(),
                "document_path": document.get("path"),
                "document_sha256": spec_hash if axis == "spec" else standards_hash,
            }
        if test_approval:
            na_approvals["tests"] = test_approval

        # 缓存键除架构要求的 diff/spec/standards hash 外，还包含 AC、D1-D6
        # 和测试证据，避免代码没变但验证输入变化时复用旧的通过结论。
        # approved_at 是审计时间，不是评审内容；相同批准理由/批准人的
        # 后续轮次不应仅因时间变化而失去复用。证据 ID 同样是定位信息，
        # 新轮次产生新 ID 不改变“批准 N/A”这一事实。
        cache_na_approvals = {}
        for axis, approval in na_approvals.items():
            cache_na_approvals[axis] = {
                key: value
                for key, value in approval.items()
                if key not in ("approved_at", "evidence_ids")
            }
        cache_dimensions = [
            {
                key: value
                for key, value in item.items()
                if key != "evidence_refs"
            }
            for item in dimensions
        ]
        cache_test = {
            key: value for key, value in test_result.items() if key != "evidence_ids"
        }
        verdict_input = {
            "objective_hash": objective_hash,
            "dimensions": cache_dimensions,
            "test": cache_test,
            "na_approvals": cache_na_approvals,
            "finding_history": history,
        }
        input_hash = hash_json(verdict_input)
        allowed_paths = self._allowed_finding_paths(
            bundle,
            project_root,
            list(document_paths or [])
            + [item["path"] for item in (spec_document, standards_document) if item.get("present")],
        )
        if reuse:
            previous = self._find_previous_verdict(
                bundle, spec_hash, standards_hash, input_hash
            )
            if previous is not None:
                try:
                    cached_axes, cached_findings, cached_evidence = (
                        self._rebuild_axes_from_raw_evidence(
                            previous,
                            bundle,
                            project_root=project_root,
                            spec_document=spec_document,
                            standards_document=standards_document,
                            allowed_paths=allowed_paths,
                            finding_history=history,
                            na_approvals=na_approvals,
                            spec_hash=spec_hash,
                            standards_hash=standards_hash,
                        )
                    )
                except (ReviewSchemaError, EvidenceError, ValueError, OSError):
                    # 缓存定位信息可能被篡改或原始证据已缺失。此时不能复用
                    # 旧 verdict 的任何结论，继续走真实 Agent 评审。
                    previous = None
                if previous is not None:
                    if test_approval:
                        cached_evidence.extend(test_approval.get("evidence_ids", []))
                    verdict = self._aggregate(
                        bundle=bundle,
                        axes=cached_axes,
                        findings=cached_findings,
                        dimensions=dimensions,
                        test_result=test_result,
                        na_approvals=na_approvals,
                        evidence_ids=cached_evidence,
                        spec_hash=spec_hash,
                        standards_hash=standards_hash,
                        objective_hash=objective_hash,
                        input_hash=input_hash,
                    )
                    verdict.reused = True
                    verdict.reused_from = previous.bundle_id
                    verdict.metadata["reused_from"] = previous.bundle_id
                    verdict.metadata["bundle_dir"] = bundle.bundle_dir
                    verdict.summary = (
                        "复用原始 axis 证据并重新聚合；来源 %s。%s"
                        % (previous.bundle_id, verdict.summary)
                    )
                    markdown = self._render_summary(bundle, verdict)
                    return self._persist_verdict(bundle, verdict, markdown)

        axes: Dict[str, Any] = {}
        all_findings: List[ReviewFinding] = []
        evidence_ids: List[str] = []
        for axis, document, reason in (
            ("spec", spec_document, spec_na_reason),
            ("standards", standards_document, standards_na_reason),
        ):
            if axis in na_approvals:
                approval = na_approvals[axis]
                record = self.store.append_agent_result(
                    AgentCallResult(
                        success=True,
                        output=json.dumps(approval, ensure_ascii=False),
                        status="skipped",
                    ),
                    stage="review",
                    kind="review-na-%s" % axis,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    iter_index=iter_index,
                    summary="用户批准 %s N/A：%s" % (axis, approval["reason"]),
                    status="skipped",
                    skip_reason=approval["reason"],
                    metadata={
                        "review_type": axis,
                        "bundle_id": bundle.bundle_id,
                        "na_approval": approval,
                    },
                )
                axes[axis] = {
                    "status": "not_applicable",
                    "summary": approval["reason"],
                    "findings": [],
                    "evidence_ids": [record.evidence_id],
                    "attempts": 0,
                    "document_sha256": approval["document_sha256"],
                }
                evidence_ids.append(record.evidence_id)
                continue

            if not document["present"]:
                record = self.store.append_agent_result(
                    AgentCallResult(
                        success=False,
                        output="",
                        error=document["reason"],
                        status="needs_info",
                        questions=["请提供 %s 文档，或显式提交该轴 N/A 理由与批准人" % axis],
                    ),
                    stage="review",
                    kind="review-na-pending-%s" % axis,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    iter_index=iter_index,
                    summary=document["reason"],
                    status="needs_info",
                    metadata={"review_type": axis, "bundle_id": bundle.bundle_id},
                )
                axes[axis] = {
                    "status": "na_pending",
                    "summary": document["reason"],
                    "findings": [],
                    "evidence_ids": [record.evidence_id],
                    "attempts": 0,
                    "document_sha256": spec_hash if axis == "spec" else standards_hash,
                }
                evidence_ids.append(record.evidence_id)
                continue

            axis_result = self._review_axis(
                bundle,
                axis,
                document,
                objective=objective,
                acceptance_criteria=criteria,
                project_constraints=constraints,
                task_ids=all_task_ids,
                round_no=bundle.round,
                task_id=task_id,
                attempt_id=attempt_id,
                iter_index=iter_index,
                allowed_paths=allowed_paths,
                finding_history=history,
            )
            axis_result["document_path"] = document["path"]
            axis_result["document_sha256"] = spec_hash if axis == "spec" else standards_hash
            axes[axis] = axis_result
            all_findings.extend(axis_result["findings"])
            evidence_ids.extend(axis_result["evidence_ids"])

        if test_approval:
            evidence_ids.extend(test_approval.get("evidence_ids", []))

        verdict = self._aggregate(
            bundle=bundle,
            axes=axes,
            findings=all_findings,
            dimensions=dimensions,
            test_result=test_result,
            na_approvals=na_approvals,
            evidence_ids=evidence_ids,
            spec_hash=spec_hash,
            standards_hash=standards_hash,
            objective_hash=objective_hash,
            input_hash=input_hash,
        )
        markdown = self._render_summary(bundle, verdict)
        return self._persist_verdict(bundle, verdict, markdown)

    def _aggregate(
        self,
        *,
        bundle: ReviewBundle,
        axes: Mapping[str, Any],
        findings: Sequence[ReviewFinding],
        dimensions: Sequence[Mapping[str, Any]],
        test_result: Mapping[str, Any],
        na_approvals: Mapping[str, Any],
        evidence_ids: Sequence[str],
        spec_hash: str,
        standards_hash: str,
        objective_hash: str,
        input_hash: str,
    ) -> ReviewVerdict:
        """根据 findings、D1-D6、测试和 N/A 计算最终状态。"""
        counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
        for finding in findings:
            counts[finding.severity] += 1
        blocking_findings = [finding for finding in findings if finding.blocking]
        blocking_count = len(blocking_findings)

        dimension_fail = [item for item in dimensions if item["status"] == "fail"]
        dimension_unverifiable = [
            item
            for item in dimensions
            if item["status"] == "unverifiable" and item["critical"]
        ]
        dimension_blocking_count = len(dimension_fail) + len(dimension_unverifiable)

        axis_unverifiable = any(
            axes.get(axis, {}).get("status") == "unverifiable"
            for axis in ("spec", "standards")
        )
        axis_failed = any(
            axes.get(axis, {}).get("status") == "failed"
            for axis in ("spec", "standards")
        )
        waiting_axes = [
            axis
            for axis in ("spec", "standards")
            if axes.get(axis, {}).get("status") == "na_pending"
        ]
        test_status = test_result["status"]
        test_failed = test_status == "failed"
        test_unverifiable = test_status in ("error", "unverifiable")
        test_waiting = test_status in ("missing", "skipped", "needs_info")

        gaps: List[Dict[str, Any]] = []
        for finding in blocking_findings:
            gaps.append(
                {
                    "dimension": finding.review_type,
                    "severity": finding.severity,
                    "gap": finding.title or finding.description,
                    "description": finding.description,
                    "requirement_ids": finding.requirement_ids,
                    "acceptance_criterion": finding.acceptance_criterion,
                    "file": finding.file,
                    "line_start": finding.line_start,
                    "evidence_refs": finding.evidence_refs,
                    "fingerprint": finding.fingerprint(),
                    "suggested_fix": finding.suggested_fix,
                    "rollback_target": finding.gap_target
                    or ("TEST_VERIFICATION" if finding.dimension == "D3" else "DEVELOPMENT"),
                }
            )
        for item in dimension_fail + dimension_unverifiable:
            gaps.append(
                {
                    "dimension": item["id"],
                    "severity": "P1" if item["status"] == "fail" else "P2",
                    "gap": item["gap"],
                    "requirement_ids": item["requirement_ids"],
                    "acceptance_criteria": item["acceptance_criteria"],
                    "evidence_refs": item["evidence_refs"],
                    "rollback_target": item["rollback_target"]
                    or ("TEST_VERIFICATION" if item["id"] == "D3" else "DEVELOPMENT"),
                }
            )
        if test_failed or test_unverifiable or test_waiting:
            gaps.append(
                {
                    "dimension": "tests",
                    "severity": "P1" if test_failed else "P2",
                    "gap": "测试证据状态为 %s，不能计为通过" % test_status,
                    "evidence_refs": test_result["evidence_ids"],
                    "rollback_target": "TEST_VERIFICATION" if test_failed else "DEVELOPMENT",
                }
            )

        has_blocking_failure = bool(
            blocking_count or dimension_fail or axis_failed or test_failed
        )
        has_unverifiable = bool(
            dimension_unverifiable or axis_unverifiable or test_unverifiable
        )
        has_waiting = bool(waiting_axes or test_waiting)

        if has_blocking_failure:
            status = "failed"
            error_code = "review_blocked" if blocking_count or axis_failed else "verification_failed"
        elif has_waiting:
            # 缺少 Spec/Standards/测试批准是可恢复的用户输入问题；即使
            # 同时存在其他不可验证项，也优先返回等待码 4 和具体缺口。
            status = "waiting_for_user"
            error_code = "waiting_for_user"
        elif has_unverifiable:
            status = "unverifiable"
            error_code = "review_unverifiable"
        elif na_approvals:
            status = "passed_with_approved_na"
            error_code = ""
        else:
            status = "passed"
            error_code = ""

        overall_passed = status in ("passed", "passed_with_approved_na")
        if overall_passed:
            # 这是一道独立的最终不变量检查，防止后续修改状态优先级时
            # 意外把 waiting/error/skipped 放行。
            if blocking_count or dimension_fail or dimension_unverifiable:
                overall_passed = False
            if any(
                axes.get(axis, {}).get("status") not in ("passed", "not_applicable")
                for axis in ("spec", "standards")
            ):
                overall_passed = False
            if test_status not in ("passed", "not_applicable"):
                overall_passed = False
            if not all(
                item["status"] in ("pass",) or (
                    item["status"] == "unverifiable" and not item["critical"]
                )
                for item in dimensions
            ):
                overall_passed = False

        exit_code = exit_code_for_verdict(status) if overall_passed else (
            EXIT_WAITING if status == "waiting_for_user" else EXIT_FAILED
        )
        if status == "unverifiable" and error_code != "review_unverifiable":
            error_code = error_code or "verification_unverifiable"

        axis_summary = ", ".join(
            "%s=%s" % (axis, axes.get(axis, {}).get("status", "missing"))
            for axis in ("spec", "standards")
        )
        dimension_summary = ", ".join(
            "%s=%s" % (item["id"], item["status"]) for item in dimensions
        )
        summary = (
            "%s；%s；tests=%s；P0=%d P1=%d P2=%d P3=%d；"
            "blocking_findings=%d，dimension_blocking=%d"
            % (
                status,
                axis_summary,
                test_status,
                counts["P0"],
                counts["P1"],
                counts["P2"],
                counts["P3"],
                blocking_count,
                dimension_blocking_count,
            )
        )
        if dimension_summary:
            summary += "；" + dimension_summary
        if waiting_axes:
            summary += "；等待输入=" + ",".join(waiting_axes)
        if na_approvals:
            summary += "；已批准 N/A=" + ",".join(sorted(na_approvals))

        return ReviewVerdict(
            run_id=bundle.run_id,
            bundle_id=bundle.bundle_id,
            diff_hash=bundle.diff_hash,
            verdict_id="rv-%s" % uuid.uuid4().hex[:12],
            status=status,
            overall_passed=overall_passed,
            round=bundle.round,
            exit_code=exit_code,
            error_code=error_code,
            blocking_count=blocking_count,
            dimension_blocking_count=dimension_blocking_count,
            p0_count=counts["P0"],
            p1_count=counts["P1"],
            p2_count=counts["P2"],
            p3_count=counts["P3"],
            axes=dict(axes),
            dimensions=list(dimensions),
            test=dict(test_result),
            findings=[finding.to_dict() for finding in findings],
            gaps=gaps,
            na_approvals=dict(na_approvals),
            evidence_ids=list(dict.fromkeys(evidence_ids)),
            summary=summary,
            spec_hash=spec_hash,
            standards_hash=standards_hash,
            objective_hash=objective_hash,
            warning_count=len(bundle.warnings),
            metadata={
                "verdict_input_hash": input_hash,
                "bundle_dir": bundle.bundle_dir,
                "waiting_axes": waiting_axes,
                "bundle_warnings": list(bundle.warnings),
            },
        )

    # ------------------------------------------------------------------ #
    # 持久化与报告
    # ------------------------------------------------------------------ #
    def _render_summary(self, bundle: ReviewBundle, verdict: ReviewVerdict) -> str:
        """生成供人和主代理阅读的 Markdown 摘要，结构化数据以 verdict 为准。"""
        lines = [
            "# 融合工程评审摘要",
            "",
            "- run_id: `%s`" % verdict.run_id,
            "- bundle_id: `%s`" % verdict.bundle_id,
            "- round: `%d`" % verdict.round,
            "- diff_hash: `%s`" % verdict.diff_hash,
            "- status: **%s**" % verdict.status,
            "- overall_passed: `%s`" % str(verdict.overall_passed).lower(),
            "- exit_code: `%d`" % verdict.exit_code,
            "- error_code: `%s`" % (verdict.error_code or ""),
            "- reused: `%s`" % str(verdict.reused).lower(),
            "",
            "## 双轴",
            "",
        ]
        for axis in ("spec", "standards"):
            item = verdict.axes.get(axis, {})
            lines.append(
                "- %s: `%s`；attempts=%s；evidence=%s；%s"
                % (
                    axis,
                    item.get("status", "missing"),
                    item.get("attempts", 0),
                    ", ".join(item.get("evidence_ids", [])) or "无",
                    item.get("summary", ""),
                )
            )
        lines.extend(["", "## D1-D6", ""])
        if verdict.dimensions:
            for item in verdict.dimensions:
                lines.append(
                    "- %s: `%s`；critical=%s；evidence=%s；gap=%s"
                    % (
                        item["id"],
                        item["status"],
                        item["critical"],
                        ", ".join(item["evidence_refs"]) or "无",
                        item.get("gap", ""),
                    )
                )
        else:
            lines.append("- 未提供 D1-D6 输入；未将其伪装成 pass。")
        lines.extend(
            [
                "",
                "## 测试",
                "",
                "- status: `%s`；evidence=%s"
                % (
                    verdict.test.get("status", "missing"),
                    ", ".join(verdict.test.get("evidence_ids", [])) or "无",
                ),
                "",
                "## Findings",
                "",
                "- P0=%d，P1=%d，P2=%d，P3=%d；阻断数=%d"
                % (
                    verdict.p0_count,
                    verdict.p1_count,
                    verdict.p2_count,
                    verdict.p3_count,
                    verdict.blocking_count,
                ),
            ]
        )
        for finding in verdict.findings:
            location = finding.get("file") or ", ".join(finding.get("evidence_refs", []))
            lines.append(
                "- `%s` %s/%s %s（%s）fix=%s"
                % (
                    finding.get("fingerprint", "")[:12],
                    finding.get("review_type"),
                    finding.get("severity"),
                    finding.get("title", ""),
                    location,
                    finding.get("suggested_fix", ""),
                )
            )
        if verdict.na_approvals:
            lines.extend(["", "## 显式 N/A 批准", ""])
            for axis, approval in verdict.na_approvals.items():
                lines.append(
                    "- %s: approved_by=%s at=%s reason=%s"
                    % (axis, approval.get("approved_by"), approval.get("approved_at"),
                       approval.get("reason"))
                )
        if bundle.warnings:
            lines.extend(["", "## Bundle warnings", ""])
            for warning in bundle.warnings:
                lines.append("- " + warning)
        lines.append("")
        return "\n".join(lines)

    def _persist_verdict(
        self, bundle: ReviewBundle, verdict: ReviewVerdict, markdown: str
    ) -> ReviewVerdict:
        """原子写 verdict.json 与 summary.md，再返回内存对象。"""
        directory = self._bundle_directory(bundle)
        directory.mkdir(parents=True, exist_ok=True)
        safe_verdict = sanitize_data(verdict.to_dict())
        write_json_atomic(directory / "verdict.json", safe_verdict)
        _write_text_atomic(directory / "summary.md", sanitize_text(markdown))
        return verdict


__all__ = [
    "ReviewBundleBuilder",
    "ReviewService",
    "ReviewError",
    "ReviewBuildError",
    "ReviewSchemaError",
    "parse_review_output",
]
