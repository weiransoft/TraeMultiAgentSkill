"""Git 操作封装（预检、精确提交、完整快照与限定回滚）。

本模块服务于无人值守场景，安全边界如下：

* 所有 Git 调用都通过 ``subprocess`` 的 argv 形式执行，不经过 shell；
* 预检只读，不 stash、不 reset、不 clean，也不替用户提交；
* 提交只接受明确的仓库相对路径，禁止 ``-A``、``.``、绝对路径、
  ``..``、符号链接逃逸和 ``.git`` 内部路径；
* 已有暂存内容时停止，避免把用户 index 卷入自动提交；
* 只有快照完整落盘、清单复读成功且全部备份哈希通过后，才允许回滚；
* 回滚只处理清单中的明确 tracked 路径，不删除 untracked 文件。

兼容说明：旧 ``commit(message)`` 曾默认提交整个工作区。现在该形式一律
返回 ``paths_required``；调用方必须使用 ``commit_paths(message, paths)``，
或向 ``commit(message, paths)`` 显式传入路径。
"""
from __future__ import annotations

import datetime as _datetime
import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


@dataclass
class GitOpResult:
    """Git 或文件安全操作的结构化结果。

    原有 ``stdout/stderr/returncode/error_message`` 字段继续保留，方便旧
    调用方读取。新增字段用于上层直接做退出码、等待审批和证据记录：

    * ``error_code``：稳定的机器可读失败原因；
    * ``metadata``：基线、路径清单、备份位置和逐项报告等结构化数据；
    * ``snapshot_complete``：仅在快照目录原子发布且复读校验成功后为 True；
    * ``head_sha`` / ``branch``：预检或提交后的完整 HEAD 与分支名；
    * ``staged_paths`` / ``unstaged_paths`` / ``untracked_paths`` 等：
      预检和变化检测得到的路径集合。
    """

    success: bool
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    error_message: str = ""
    error_code: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    snapshot_complete: bool = False
    head_sha: str = ""
    branch: str = ""
    staged_paths: List[str] = field(default_factory=list)
    unstaged_paths: List[str] = field(default_factory=list)
    untracked_paths: List[str] = field(default_factory=list)
    renamed_paths: List[str] = field(default_factory=list)
    protected_paths: List[str] = field(default_factory=list)


@dataclass
class DiffStats:
    """diff 统计。

    字段说明：
    - files_changed: 变更文件数
    - lines_added: 新增行数
    - lines_removed: 删除行数
    - binary_files: 二进制文件数
    """

    files_changed: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    binary_files: int = 0


@dataclass
class _StatusEntry:
    """一条 ``status --porcelain=v1 -z`` 原始记录。"""

    path: str
    index_status: str
    worktree_status: str
    original_path: str = ""

    @property
    def xy(self) -> str:
        """返回两字符状态码，例如 ``M ``、`` M`` 或 ``??``。"""
        return self.index_status + self.worktree_status

    @property
    def all_paths(self) -> List[str]:
        """返回新路径以及重命名/复制时的源路径。"""
        if self.original_path:
            return [self.original_path, self.path]
        return [self.path]


class GitDriver:
    """真实 Git 仓库驱动器，所有写操作均限定到显式路径。"""

    # 清单格式版本。字段不兼容时必须拒绝，而不是猜测旧清单含义。
    MANIFEST_SCHEMA_VERSION = 1
    BASELINE_SCHEMA_VERSION = 1

    def __init__(
        self,
        repo_root: Path,
        run_id: str,
        author_name: str = "Ralph Autonomous Agent",
        author_email: str = "ralph@trae-multi-agent.local",
        run_dir: Optional[Path] = None,
        git_timeout_sec: float = 30.0,
    ):
        """构造 GitDriver。

        Args:
            repo_root: 项目目录；可以不是 Git 仓库。
            run_id: 本次运行 ID，用于隔离基线、快照和清单。
            author_name: 自动提交作者名，通过子进程环境变量注入。
            author_email: 自动提交作者邮箱，不修改用户 Git 配置。
            run_dir: 运行证据目录；默认 ``<repo>/.gnhf/runs/<run_id>``。
            git_timeout_sec: 单条 Git 命令超时时间，最小 1 秒。
        """
        self._repo_root = Path(repo_root).resolve()
        self._run_id = run_id
        self._author_name = author_name
        self._author_email = author_email
        self._run_dir = (
            Path(run_dir).resolve()
            if run_dir is not None
            else self._repo_root / ".gnhf" / "runs" / run_id
        )
        self._uncommitted_dir = self._run_dir / "uncommitted"
        self._baseline_path = self._run_dir / "preflight_baseline.json"
        self._git_timeout = max(1.0, float(git_timeout_sec))
        # 缓存 Git 仓库探测结果，保持旧测试对 ``_is_repo_cache`` 的断言。
        self._is_repo_cache: Optional[bool] = None
        # 仅登记当前驱动实例通过 snapshot_paths 成功发布的清单。旧
        # rollback() 不带参数时只能使用这些清单，不能扫描目录后自行回滚。
        self._registered_snapshots: Dict[str, List[str]] = {}
        self._latest_snapshot: str = ""

    # ------------------------------------------------------------------ #
    # 只读 API                                                            #
    # ------------------------------------------------------------------ #

    def is_git_repo(self) -> bool:
        """检测 ``repo_root`` 是否位于 Git 工作树内。"""
        if self._is_repo_cache is not None:
            return self._is_repo_cache
        result = self._run_git("rev-parse", "--is-inside-work-tree", check=False)
        self._is_repo_cache = result.success and result.stdout.strip() == "true"
        return self._is_repo_cache

    def status(self) -> GitOpResult:
        """执行旧格式 ``git status --porcelain``，保留原公共 API。"""
        return self._run_git("status", "--porcelain")

    def diff_stats(self, since_commit: Optional[str] = None) -> DiffStats:
        """获取工作区或指定提交到 HEAD 的 diff 统计。

        Args:
            since_commit: 起始 commit；None 表示比较工作区与 HEAD。
        """
        if since_commit:
            # 该值只作为 revision 参数，不经过 shell；仍限制为常见 SHA 或
            # Git revision 字符，避免把意外选项当作参数。
            if not self._is_safe_revision(since_commit):
                return DiffStats()
            range_spec = f"{since_commit}..HEAD"
        else:
            range_spec = "HEAD"
        name_result = self._run_git("diff", "--name-only", range_spec, check=False)
        if not name_result.success:
            return DiffStats()
        files = [f for f in name_result.stdout.splitlines() if f.strip()]
        numstat_result = self._run_git("diff", "--numstat", range_spec, check=False)
        added = 0
        removed = 0
        binary = 0
        if numstat_result.success:
            for line in numstat_result.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 3:
                    add_text, remove_text = parts[0], parts[1]
                    if add_text == "-" and remove_text == "-":
                        binary += 1
                    else:
                        try:
                            added += int(add_text)
                            removed += int(remove_text)
                        except ValueError:
                            # 无法解析的统计行不参与计数，但不影响其他行。
                            continue
        return DiffStats(
            files_changed=len(files),
            lines_added=added,
            lines_removed=removed,
            binary_files=binary,
        )

    def log_last_n(self, n: int = 10) -> List[str]:
        """返回最近 N 条 ``--oneline`` 日志；失败时返回空列表。"""
        result = self._run_git("log", f"-{max(1, n)}", "--oneline", check=False)
        if not result.success:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def get_current_sha(self) -> str:
        """获取当前 HEAD 的短哈希；无 HEAD 或失败时返回空字符串。"""
        result = self._run_git("rev-parse", "--short", "HEAD", check=False)
        if not result.success:
            return ""
        return result.stdout.strip()

    # ------------------------------------------------------------------ #
    # 预检、基线和路径归属                                                #
    # ------------------------------------------------------------------ #

    def preflight(
        self,
        allow_dirty: bool = False,
        allow_non_git: bool = False,
    ) -> GitOpResult:
        """在任何开发写入前检查 Git 现场并保存结构化基线。

        默认情况下，只要存在 staged、unstaged、untracked、重命名或冲突
        路径，就返回 ``dirty_worktree``。``allow_dirty=True`` 时不修改
        Git 索引和 HEAD，只把状态、路径哈希、index 摘要和 HEAD 信息写入
        运行证据目录，并把所有现有改动路径列入 ``protected_paths``。

        非 Git 目录默认返回 ``non_git_not_allowed``；显式允许后仍会在
        metadata 中标记 ``git_rollback_available=False``。

        Returns:
            GitOpResult: 成功或拒绝均携带可审计的路径分类与基线信息。
        """
        if not self._is_git_worktree_uncached():
            if not allow_non_git:
                return GitOpResult(
                    success=False,
                    error_code="non_git_not_allowed",
                    error_message=(
                        f"不是 Git 仓库: {self._repo_root}；默认停止。"
                        "如确需在无 Git 保护下运行，请显式允许非 Git 模式。"
                    ),
                    metadata={"git_rollback_available": False},
                )
            baseline = self._base_baseline(git_available=False)
            write_error = self._write_baseline(baseline)
            if write_error:
                return write_error
            return GitOpResult(
                success=True,
                stdout="已显式允许非 Git 模式；无 Git 回滚能力",
                head_sha="",
                branch="",
                metadata={
                    "git_rollback_available": False,
                    "baseline": baseline,
                    "baseline_path": str(self._baseline_path),
                },
            )

        head_result = self._run_git("rev-parse", "--verify", "HEAD", check=False)
        head_sha = head_result.stdout.strip() if head_result.success else ""
        tree_result = self._run_git(
            "rev-parse", "--verify", "HEAD^{tree}", check=False
        )
        head_tree = tree_result.stdout.strip() if tree_result.success else ""
        branch_result = self._run_git(
            "symbolic-ref", "--quiet", "--short", "HEAD", check=False
        )
        branch = branch_result.stdout.strip() if branch_result.success else ""

        entries, status_error = self._read_status_entries()
        if status_error is not None:
            return status_error

        staged = sorted({e.path for e in entries if e.index_status not in (" ", "?")})
        unstaged = sorted({e.path for e in entries if e.worktree_status not in (" ", "?")})
        untracked = sorted({e.path for e in entries if e.index_status == "?"})
        renamed = sorted(
            {
                e.path
                for e in entries
                if "R" in (e.index_status, e.worktree_status)
                or "C" in (e.index_status, e.worktree_status)
            }
        )
        conflicted = sorted(
            {
                e.path
                for e in entries
                if "U" in e.xy or e.xy in ("AA", "DD")
            }
        )
        all_paths = sorted({p for e in entries for p in e.all_paths})
        path_hashes, path_kinds, hash_errors = self._hash_paths_for_baseline(all_paths)
        if hash_errors:
            return GitOpResult(
                success=False,
                error_code="baseline_hash_failed",
                error_message="预检无法读取部分路径: " + "; ".join(hash_errors[:5]),
                metadata={"errors": hash_errors, "paths": all_paths},
                head_sha=head_sha,
                branch=branch,
            )

        index_result = self._run_git("ls-files", "--stage", "-z", check=False)
        if not index_result.success:
            return GitOpResult(
                success=False,
                error_code="index_read_failed",
                stderr=index_result.stderr,
                returncode=index_result.returncode,
                error_message="无法读取 Git index: " + index_result.stderr.strip(),
            )
        index_hash = hashlib.sha256(index_result.stdout.encode("utf-8", "surrogateescape")).hexdigest()
        protected = list(all_paths)
        baseline = self._base_baseline(git_available=True)
        baseline.update(
            {
                "head": head_sha,
                "head_tree": head_tree,
                "branch": branch,
                "index_hash": index_hash,
                "staged_paths": staged,
                "unstaged_paths": unstaged,
                "untracked_paths": untracked,
                "renamed_paths": renamed,
                "conflicted_paths": conflicted,
                "status_entries": [
                    {
                        "path": e.path,
                        "original_path": e.original_path,
                        "status": e.xy,
                    }
                    for e in entries
                ],
                "path_hashes": path_hashes,
                "path_kinds": path_kinds,
                "protected_paths": protected,
            }
        )

        common = {
            "head_sha": head_sha,
            "branch": branch,
            "staged_paths": staged,
            "unstaged_paths": unstaged,
            "untracked_paths": untracked,
            "renamed_paths": renamed,
            "protected_paths": protected,
        }
        dirty = bool(entries)
        if dirty and not allow_dirty:
            details = "\n".join(f"  - {p}" for p in all_paths)
            return GitOpResult(
                success=False,
                error_code="dirty_worktree",
                error_message=(
                    "工作区存在用户改动，默认在写入前停止。冲突路径：\n"
                    f"{details}\n请先提交、自行 stash，或使用 --allow-dirty "
                    "并逐项确认路径归属；程序不会替你 checkout/clean。"
                ),
                metadata={
                    "baseline": baseline,
                    "baseline_written": False,
                    "conflicted_paths": conflicted,
                },
                **common,
            )

        write_error = self._write_baseline(baseline)
        if write_error:
            return write_error
        return GitOpResult(
            success=True,
            stdout=(
                "预检通过，已保存干净基线"
                if not dirty
                else "已显式允许脏工作区；所有现有改动路径均受保护"
            ),
            metadata={
                "git_rollback_available": True,
                "baseline": baseline,
                "baseline_path": str(self._baseline_path),
                "index_hash": index_hash,
                "conflicted_paths": conflicted,
            },
            **common,
        )

    def changed_paths_since(
        self,
        baseline: Any,
        protected_paths: Optional[Sequence[str]] = None,
    ) -> GitOpResult:
        """比较当前状态、路径内容和 HEAD 与预检基线。

        ``baseline`` 可以是 :meth:`preflight` 返回的 ``metadata["baseline"]``
        字典，也可以是基线 JSON 路径。返回的 ``metadata`` 包含：

        * ``changed_paths``：新增、删除、内容变化或提交涉及的路径；
        * ``protected_changes``：发生变化的受保护路径；
        * ``head_changed`` / ``index_changed``：HEAD 或索引摘要是否变化。

        注意：该检测只能发现调用时可见的差异，无法捕获并回溯两次调用之间
        曾发生又恢复的外部写入；上层仍需使用 ``allowed_paths`` 做范围约束。
        """
        data, error = self._load_baseline(baseline)
        if error is not None:
            return error
        if not self.is_git_repo():
            return GitOpResult(
                success=False,
                error_code="non_git_not_allowed",
                error_message="非 Git 模式没有 changed_paths_since 基线比较能力",
            )

        entries, status_error = self._read_status_entries()
        if status_error is not None:
            return status_error
        current_paths = {p for e in entries for p in e.all_paths}
        old_hashes = data.get("path_hashes", {})
        if not isinstance(old_hashes, dict):
            return GitOpResult(
                success=False,
                error_code="invalid_baseline",
                error_message="基线缺少合法 path_hashes 对象",
            )
        current_paths.update(str(p) for p in old_hashes)

        old_head = str(data.get("head", "") or "")
        current_head_result = self._run_git("rev-parse", "--verify", "HEAD", check=False)
        current_head = current_head_result.stdout.strip() if current_head_result.success else ""
        head_changed = old_head != current_head
        committed_paths: Set[str] = set()
        if head_changed and old_head and current_head:
            if not self._is_safe_revision(old_head):
                return GitOpResult(
                    success=False,
                    error_code="invalid_baseline",
                    error_message="基线 HEAD 不是合法 revision，禁止用于 diff",
                )
            diff_result = self._run_git(
                "diff", "--name-only", "-z", old_head, current_head, check=False
            )
            if not diff_result.success:
                return GitOpResult(
                    success=False,
                    error_code="head_diff_failed",
                    stderr=diff_result.stderr,
                    error_message="无法比较基线 HEAD 与当前 HEAD",
                )
            committed_paths = {p for p in diff_result.stdout.split("\0") if p}
            current_paths.update(committed_paths)

        index_result = self._run_git("ls-files", "--stage", "-z", check=False)
        if not index_result.success:
            return GitOpResult(
                success=False,
                error_code="index_read_failed",
                error_message="无法读取当前 Git index",
            )
        current_index = hashlib.sha256(
            index_result.stdout.encode("utf-8", "surrogateescape")
        ).hexdigest()
        old_index = str(data.get("index_hash", "") or "")
        index_changed = bool(old_index) and old_index != current_index

        normalized_current, _current_kinds, hash_errors = self._hash_paths_for_baseline(
            sorted(current_paths)
        )
        if hash_errors:
            return GitOpResult(
                success=False,
                error_code="baseline_hash_failed",
                error_message="无法计算当前路径哈希: " + "; ".join(hash_errors[:5]),
            )
        changed: Set[str] = set(committed_paths)
        for path in current_paths:
            old_value = old_hashes.get(path)
            new_value = normalized_current.get(path)
            # 新出现的脏路径、消失的旧路径以及内容变化都属于变化。若某
            # 路径只是从脏状态恢复为 HEAD，其哈希也会不同于基线。
            if path not in old_hashes or old_value != new_value:
                changed.add(path)
        if index_changed:
            # 索引变化但状态解析未给出路径时，不能假装没有变化。将当前
            # staged 路径纳入结果；仍无法定位时由上层按未知索引变化停止。
            changed.update(e.path for e in entries if e.index_status not in (" ", "?"))

        # 基线文件是在 preflight 状态采集之后才写入的。若仓库没有忽略
        # .gnhf，它会显示为新的 untracked；只豁免当前 run_dir 内、基线中
        # 不存在且仍未跟踪的证据文件，不豁免用户已有或已暂存的路径。
        evidence_prefix = self._run_dir_repo_prefix()
        current_untracked = {
            e.path for e in entries if e.index_status == "?" and e.worktree_status == "?"
        }
        evidence_changes = sorted(
            path
            for path in changed
            if evidence_prefix
            and path.startswith(evidence_prefix)
            and path in current_untracked
            and path not in old_hashes
        )
        changed.difference_update(evidence_changes)

        protected_input = (
            list(protected_paths)
            if protected_paths is not None
            else list(data.get("protected_paths", []) or [])
        )
        normalized_protected, path_error = self.normalize_repo_paths(protected_input)
        if path_error is not None:
            return path_error
        protected_set = set(normalized_protected)
        protected_changes = sorted(changed & protected_set)
        changed_sorted = sorted(changed)
        staged = sorted({e.path for e in entries if e.index_status not in (" ", "?")})
        unstaged = sorted({e.path for e in entries if e.worktree_status not in (" ", "?")})
        untracked = sorted({e.path for e in entries if e.index_status == "?"})
        renamed = sorted(
            {e.path for e in entries if "R" in e.xy or "C" in e.xy}
        )
        return GitOpResult(
            success=True,
            head_sha=current_head,
            staged_paths=staged,
            unstaged_paths=unstaged,
            untracked_paths=untracked,
            renamed_paths=renamed,
            protected_paths=sorted(protected_set),
            metadata={
                "baseline_path": str(baseline) if isinstance(baseline, (str, Path)) else "",
                "changed_paths": changed_sorted,
                "protected_changes": protected_changes,
                "head_changed": head_changed,
                "index_changed": index_changed,
                "current_head": current_head,
                "current_index_hash": current_index,
                "path_hashes": normalized_current,
                "committed_paths": sorted(committed_paths),
                "run_evidence_changes_ignored": evidence_changes,
            },
        )

    def _run_dir_repo_prefix(self) -> str:
        """返回当前 run_dir 的仓库相对目录前缀；在仓库外时返回空串。"""
        try:
            relative = self._run_dir.relative_to(self._repo_root)
        except ValueError:
            return ""
        parts = [part for part in relative.parts if part not in ("", ".")]
        if not parts or ".." in parts:
            return ""
        return "/".join(parts).rstrip("/") + "/"

    def assert_paths_owned(
        self,
        paths: Any,
        allowed_paths: Sequence[str],
        protected_paths: Sequence[str],
    ) -> GitOpResult:
        """检查变化路径是否越界或覆盖用户受保护路径。

        Args:
            paths: 路径序列，或包含 ``changed_paths`` 的 GitOpResult。
            allowed_paths: 任务明确允许的路径。非空时，任何范围外路径都
                失败；为空时沿用架构中的旧任务归因兼容语义，不做范围
                白名单限制，但仍禁止修改 protected paths。
            protected_paths: 预检发现的用户改动路径及用户逐项授权后仍需
                特别保护的路径。

        Returns:
            GitOpResult: ``protected_path_modified`` 或
            ``paths_outside_allowed`` 分别对应等待用户与范围冲突；成功时
            metadata 中含规范化路径和冲突列表。
        """
        if isinstance(paths, GitOpResult):
            if not paths.success:
                return paths
            raw_paths = paths.metadata.get("changed_paths", [])
        else:
            raw_paths = list(paths or [])
        changed, error = self.normalize_repo_paths(raw_paths)
        if error is not None:
            return error
        allowed, error = self.normalize_repo_paths(allowed_paths or [])
        if error is not None:
            return self._with_context(error, "allowed_paths")
        protected, error = self.normalize_repo_paths(protected_paths or [])
        if error is not None:
            return self._with_context(error, "protected_paths")

        changed_set = set(changed)
        protected_set = set(protected)
        protected_conflicts = sorted(changed_set & protected_set)
        if protected_conflicts:
            return GitOpResult(
                success=False,
                error_code="protected_path_modified",
                error_message="检测到受保护路径被修改: " + ", ".join(protected_conflicts),
                protected_paths=sorted(protected_set),
                metadata={
                    "changed_paths": sorted(changed_set),
                    "protected_conflicts": protected_conflicts,
                    "allowed_paths": sorted(set(allowed)),
                },
            )

        allowed_set = set(allowed)
        outside = sorted(changed_set - allowed_set) if allowed_set else []
        if outside:
            return GitOpResult(
                success=False,
                error_code="paths_outside_allowed",
                error_message="检测到 allowed_paths 之外的修改: " + ", ".join(outside),
                metadata={
                    "changed_paths": sorted(changed_set),
                    "outside_paths": outside,
                    "allowed_paths": sorted(allowed_set),
                    "protected_conflicts": [],
                },
            )
        return GitOpResult(
            success=True,
            metadata={
                "changed_paths": sorted(changed_set),
                "allowed_paths": sorted(allowed_set),
                "protected_paths": sorted(protected_set),
                "protected_conflicts": [],
                "outside_paths": [],
            },
        )

    def normalize_repo_paths(self, paths: Optional[Sequence[str]]) -> Tuple[List[str], Optional[GitOpResult]]:
        """把路径规范化为仓库相对 posix 路径，并执行逃逸检查。

        该方法公开给上层复用。成功时返回 ``(paths, None)``；失败时返回
        ``([], GitOpResult)``。检查包括空路径、NUL、绝对路径、Windows
        驱动器/UNC、``..``、``.git`` 内部路径，以及现有父目录或最终文件
        的符号链接真实位置是否仍在仓库内。
        """
        if paths is None:
            return [], self._invalid_path("<None>", "路径列表不能为 None")
        if isinstance(paths, (str, bytes, os.PathLike)):
            return [], self._invalid_path(str(paths), "路径集合必须是列表，不能是单个字符串")
        normalized: List[str] = []
        seen: Set[str] = set()
        for raw in paths:
            if isinstance(raw, bytes):
                try:
                    raw = raw.decode("utf-8")
                except UnicodeDecodeError:
                    return [], self._invalid_path(repr(raw), "路径不是合法 UTF-8")
            if not isinstance(raw, str):
                return [], self._invalid_path(repr(raw), "路径必须是字符串")
            # 只用 strip() 判断是否全为空白，不能用其返回值作为真实路径：
            # 文件名首尾空格在 Unix 上是合法且有意义的字符。
            path = raw
            if not path.strip():
                return [], self._invalid_path(raw, "路径为空或仅含空白")
            if "\x00" in path:
                return [], self._invalid_path(raw, "路径包含 NUL")
            if "\ud800" <= path[-1] <= "\udfff" or any("\ud800" <= ch <= "\udfff" for ch in path):
                return [], self._invalid_path(raw, "路径包含无法编码的字符")

            # Git 仓库内部路径统一使用 '/'。反斜杠在 Unix 文件名中虽可
            # 存在，但把它当分隔符会使调用方看到的路径与实际 Git 路径不
            # 一致；为避免跨平台歧义，本安全 API 直接拒绝而非猜测。
            if "\\" in path:
                return [], self._invalid_path(raw, "禁止反斜杠路径分隔符或歧义字符")
            windows_path = PureWindowsPath(path)
            posix_path = PurePosixPath(path)
            if (
                os.path.isabs(path)
                or Path(path).is_absolute()
                or windows_path.is_absolute()
                or bool(windows_path.drive)
                or path.startswith("\\\\")
                or posix_path.is_absolute()
            ):
                return [], self._invalid_path(raw, "禁止绝对路径")
            parts = [part for part in posix_path.parts if part not in ("", ".")]
            if not parts or ".." in parts:
                return [], self._invalid_path(raw, "禁止 '.'、空路径或 '..' 路径遍历")
            if any(part.casefold() == ".git" for part in parts):
                return [], self._invalid_path(raw, "禁止访问 .git 内部路径")
            rel = "/".join(parts)

            candidate = self._repo_root.joinpath(*parts)
            try:
                resolved = candidate.resolve(strict=False)
                resolved.relative_to(self._repo_root)
            except (OSError, RuntimeError, ValueError) as exc:
                return [], self._invalid_path(raw, f"路径逃逸或无法解析: {exc}")
            if rel not in seen:
                seen.add(rel)
                normalized.append(rel)
        return normalized, None

    def _validate_commit_path_types(self, paths: Sequence[str]) -> Optional[GitOpResult]:
        """拒绝目录/设备文件及不存在的未跟踪路径，防止递归 add。"""
        tracked_result = self._run_git(
            "ls-files", "--stage", "-z", "--", *paths,
            literal_pathspecs=True, check=False,
        )
        if not tracked_result.success:
            return GitOpResult(
                success=False,
                error_code="tracked_path_check_failed",
                error_message="提交前无法确认路径类型与 tracked 状态",
            )
        tracked: Set[str] = set()
        for token in tracked_result.stdout.split("\0"):
            if "\t" in token:
                tracked.add(token.split("\t", 1)[1])
        for rel in paths:
            candidate = self._repo_root.joinpath(*rel.split("/"))
            try:
                mode = candidate.lstat().st_mode
            except FileNotFoundError:
                if rel not in tracked:
                    return self._invalid_path(rel, "路径不存在且不是已跟踪文件的删除")
                continue
            except OSError as exc:
                return self._invalid_path(rel, f"无法读取路径状态: {exc}")
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                return self._invalid_path(rel, "只允许普通文件、符号链接或已删除文件，禁止目录递归")
        return None

    # ------------------------------------------------------------------ #
    # 提交：默认不 stage，且只允许精确路径                                #
    # ------------------------------------------------------------------ #

    def add_all(self) -> GitOpResult:
        """禁用旧的全仓暂存 API。

        保留方法名是为了让旧调用得到明确失败，而不是因为方法消失被误判为
        其他异常。任何情况下都不再执行 ``git add -A``。
        """
        return GitOpResult(
            success=False,
            error_code="add_all_disabled",
            error_message="禁止全仓 git add；请使用 commit_paths(message, paths)",
        )

    def commit(self, message: str, paths: Optional[Sequence[str]] = None) -> GitOpResult:
        """兼容包装：必须显式提供 paths，绝不表示提交全部文件。"""
        if paths is None:
            # 只读判断工作区是否干净，使旧“无变更”诊断仍然准确；无论
            # 干净与否都不会回退到全仓 add/commit。
            if self.is_git_repo():
                entries, status_error = self._read_status_entries()
                if status_error is None and not entries:
                    return GitOpResult(
                        success=False,
                        error_code="no_changes_for_paths",
                        error_message=(
                            "工作区干净，无变更可提交；commit 仍必须显式提供 paths，"
                            "不支持 paths=None 的全仓提交"
                        ),
                    )
            return GitOpResult(
                success=False,
                error_code="paths_required",
                error_message=(
                    "commit 不再支持 paths=None 的全仓提交；"
                    "请明确传入允许提交的文件路径列表"
                ),
            )
        return self.commit_paths(message, paths)

    def commit_paths(self, message: str, paths: Sequence[str]) -> GitOpResult:
        """在确认 index 为空后，仅暂存并提交指定路径。

        安全顺序：

        1. 校验非 Git、提交消息和全部路径；
        2. 读取 ``git diff --cached --name-status -z``，已有任何 staged
           内容（包括用户文件）立即停止；
        3. 使用 ``git --literal-pathspecs add -- <paths>`` 精确暂存；
        4. 重新读取 cached 集合，包含重命名源/目标，要求与请求集合一致；
        5. 注入本次运行作者并执行 ``git commit -m``；
        6. 读取真实完整 HEAD SHA，成功时写入 ``head_sha``。

        本方法不 push，也不 reset 用户索引。若 ``git add`` 后发现集合不
        一致，返回失败并保留现场，由上层决定人工处理，绝不自行清空 index。
        """
        if not self.is_git_repo():
            return GitOpResult(
                success=False,
                error_code="non_git_not_allowed",
                error_message="非 Git 模式禁止 add/commit",
                metadata={"git_rollback_available": False},
            )
        if not message or not message.strip():
            return GitOpResult(
                success=False,
                error_code="empty_commit_message",
                error_message="commit message 不能为空",
            )
        normalized, path_error = self.normalize_repo_paths(paths)
        if path_error is not None:
            return path_error
        if not normalized:
            return GitOpResult(
                success=False,
                error_code="paths_required",
                error_message="至少提供一个明确的提交路径；空列表不代表全部",
            )
        path_type_error = self._validate_commit_path_types(normalized)
        if path_type_error is not None:
            return path_type_error

        staged_entries, staged_result = self._read_cached_entries()
        if staged_result is not None:
            return staged_result
        if staged_entries:
            staged_paths = sorted({p for e in staged_entries for p in e.all_paths})
            return GitOpResult(
                success=False,
                error_code="staged_changes_present",
                error_message=(
                    "Git index 已有暂存内容，停止自动提交以避免卷入用户改动；"
                    "请先由用户处理这些路径: " + ", ".join(staged_paths)
                ),
                staged_paths=staged_paths,
                metadata={"staged_paths": staged_paths},
            )

        add_result = self._run_git(
            "add", "--", *normalized, literal_pathspecs=True
        )
        if not add_result.success:
            return GitOpResult(
                success=False,
                stdout=add_result.stdout,
                stderr=add_result.stderr,
                returncode=add_result.returncode,
                error_code="git_add_failed",
                error_message="精确 git add 失败: " + add_result.error_message,
                metadata={"requested_paths": normalized},
            )

        cached_entries, cached_error = self._read_cached_entries()
        if cached_error is not None:
            return cached_error
        cached_paths = {p for e in cached_entries for p in e.all_paths}
        requested = set(normalized)
        unexpected = sorted(cached_paths - requested)
        if unexpected:
            return GitOpResult(
                success=False,
                error_code="staged_path_mismatch",
                error_message=(
                    "git add 后出现请求范围之外的 cached 路径，停止提交；"
                    f"额外暂存={unexpected}"
                ),
                staged_paths=sorted(cached_paths),
                metadata={
                    "requested_paths": sorted(requested),
                    "cached_paths": sorted(cached_paths),
                    "unexpected_paths": unexpected,
                    "index_left_untouched_by_cleanup": True,
                },
            )
        unchanged_paths = sorted(requested - cached_paths)
        if not cached_entries:
            return GitOpResult(
                success=False,
                error_code="no_changes_for_paths",
                error_message="指定路径没有可提交的变化",
                metadata={"requested_paths": normalized},
            )

        env = os.environ.copy()
        env["GIT_AUTHOR_NAME"] = self._author_name
        env["GIT_AUTHOR_EMAIL"] = self._author_email
        env["GIT_COMMITTER_NAME"] = self._author_name
        env["GIT_COMMITTER_EMAIL"] = self._author_email
        commit_result = self._run_git_with_env(
            env, "commit", "-m", message, check=True
        )
        if not commit_result.success:
            return GitOpResult(
                success=False,
                stdout=commit_result.stdout,
                stderr=commit_result.stderr,
                returncode=commit_result.returncode,
                error_code="git_commit_failed",
                error_message="git commit 失败: " + commit_result.error_message,
                metadata={"requested_paths": normalized, "cached_paths": sorted(cached_paths)},
            )
        head_result = self._run_git("rev-parse", "HEAD", check=False)
        if not head_result.success or not head_result.stdout.strip():
            return GitOpResult(
                success=False,
                stdout=commit_result.stdout,
                stderr=commit_result.stderr,
                returncode=commit_result.returncode,
                error_code="head_verification_failed",
                error_message="commit 已执行，但无法读取真实 HEAD SHA",
                metadata={"commit_output": commit_result.stdout},
            )
        sha = head_result.stdout.strip()
        return GitOpResult(
            success=True,
            stdout=sha,
            stderr=commit_result.stderr,
            returncode=0,
            head_sha=sha,
            metadata={
                "requested_paths": normalized,
                "committed_paths": sorted(cached_paths),
                "unchanged_paths": unchanged_paths,
                "commit_output": commit_result.stdout,
                "pushed": False,
            },
        )

    # ------------------------------------------------------------------ #
    # 快照、回滚与恢复                                                    #
    # ------------------------------------------------------------------ #

    def snapshot_paths(
        self,
        paths: Sequence[str],
        snapshot_dir: Path,
        task_id: str = "",
    ) -> GitOpResult:
        """复制明确路径并生成经过复读校验的 SHA-256 清单。

        快照先写入目标目录旁边的临时目录。所有文件复制完成后写
        ``manifest.json``，重新读取 JSON、检查必要字段并再次哈希全部备份；
        只有全部通过才把临时目录原子改名为 ``snapshot_dir``。因此调用方
        看到 ``success=True`` 时，清单才可用于回滚。

        对当前不存在但 Git 状态明确标记为删除的 tracked 文件，清单记录
        ``exists=False``，使回滚可以恢复删除；其他不存在路径按读取失败
        处理。目录、设备文件和无法安全解析的路径不会递归复制。
        """
        normalized, path_error = self.normalize_repo_paths(paths)
        if path_error is not None:
            return self._snapshot_failure(path_error.error_code, path_error.error_message)
        if not normalized:
            return self._snapshot_failure("paths_required", "至少提供一个快照路径")

        target_dir = Path(snapshot_dir).expanduser()
        if not target_dir.is_absolute():
            target_dir = (Path.cwd() / target_dir).resolve()
        else:
            target_dir = target_dir.resolve()
        if target_dir == self._repo_root:
            return self._snapshot_failure("invalid_snapshot_dir", "快照目录不能是仓库根")
        if target_dir.exists():
            return self._snapshot_failure(
                "snapshot_dir_exists",
                f"快照目标已存在，拒绝覆盖既有证据: {target_dir}",
                snapshot_dir=str(target_dir),
            )
        parent = target_dir.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return self._snapshot_failure(
                "snapshot_io_failure",
                f"无法创建快照父目录 {parent}: {exc}",
                snapshot_dir=str(target_dir),
            )

        temp_dir = parent / f".{target_dir.name}.tmp-{os.getpid()}-{time.time_ns()}"
        try:
            temp_dir.mkdir(parents=False, exist_ok=False)
        except OSError as exc:
            return self._snapshot_failure(
                "snapshot_io_failure",
                f"无法创建临时快照目录 {temp_dir}: {exc}",
                snapshot_dir=str(target_dir),
            )

        try:
            status_map: Dict[str, str] = {}
            head_sha = ""
            index_hash = ""
            if self.is_git_repo():
                entries, status_error = self._read_status_entries()
                if status_error is not None:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                    return self._snapshot_failure(
                        status_error.error_code,
                        status_error.error_message,
                        snapshot_dir=str(target_dir),
                    )
                for entry in entries:
                    status_map[entry.path] = entry.xy
                    if entry.original_path:
                        # 对重命名/复制的源路径而言，它在 index 中表现为
                        # 删除；这样源文件已不存在时可记录 exists=False。
                        status_map[entry.original_path] = "D" + entry.xy[1]
                head_result = self._run_git("rev-parse", "--verify", "HEAD", check=False)
                head_sha = head_result.stdout.strip() if head_result.success else ""
                index_result = self._run_git("ls-files", "--stage", "-z", check=False)
                if not index_result.success:
                    raise OSError("无法读取 Git index 摘要")
                index_hash = hashlib.sha256(
                    index_result.stdout.encode("utf-8", "surrogateescape")
                ).hexdigest()

            file_records: List[Dict[str, Any]] = []
            for rel in normalized:
                source = self._repo_root.joinpath(*rel.split("/"))
                original_status = status_map.get(rel, "clean")
                record, copy_error = self._copy_one_snapshot_source(
                    rel, source, temp_dir, original_status
                )
                if copy_error:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                    return self._snapshot_failure(
                        "snapshot_read_failed",
                        copy_error,
                        snapshot_dir=str(target_dir),
                        path=rel,
                    )
                file_records.append(record)

            now = self._utc_now()
            manifest: Dict[str, Any] = {
                "schema_version": self.MANIFEST_SCHEMA_VERSION,
                "snapshot_complete": True,
                "run_id": self._run_id,
                "task_id": task_id,
                "created_at": now,
                "timestamp_ms": int(time.time() * 1000),
                "repo_root": str(self._repo_root),
                "snapshot_dir": str(target_dir),
                "head": head_sha,
                "index_hash": index_hash,
                "git_available": self.is_git_repo(),
                "files": file_records,
            }
            manifest_path = temp_dir / "manifest.json"
            self._write_manifest_and_fsync(manifest_path, manifest)
            # 发布前重新读取并校验全部条目。该步骤同时覆盖 JSON 写入截断、
            # 备份损坏以及 manifest 自身字段缺失。
            reread, validation_error = self._read_and_validate_manifest(
                manifest_path, require_run_match=False
            )
            if validation_error is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
                return self._snapshot_failure(
                    validation_error.error_code,
                    validation_error.error_message,
                    snapshot_dir=str(target_dir),
                )
            if not reread.get("snapshot_complete"):
                shutil.rmtree(temp_dir, ignore_errors=True)
                return self._snapshot_failure(
                    "manifest_incomplete", "复读后的清单未标记 snapshot_complete"
                )
            os.replace(str(temp_dir), str(target_dir))
            self._fsync_directory(parent)
        except (OSError, TypeError, ValueError) as exc:
            shutil.rmtree(temp_dir, ignore_errors=True)
            return self._snapshot_failure(
                "snapshot_io_failure",
                f"快照写入或校验失败，未发布完整清单: {exc}",
                snapshot_dir=str(target_dir),
            )

        resolved_manifest = target_dir / "manifest.json"
        self._registered_snapshots[str(resolved_manifest.resolve())] = list(normalized)
        self._latest_snapshot = str(resolved_manifest.resolve())
        return GitOpResult(
            success=True,
            stdout=f"已完整备份 {len(file_records)} 个路径到 {target_dir}",
            snapshot_complete=True,
            metadata={
                "snapshot_dir": str(target_dir),
                "manifest_path": str(resolved_manifest),
                "files": file_records,
                "verified_count": len(file_records),
            },
        )

    def rollback(self, paths: Optional[Sequence[str]] = None, manifest_path: Optional[Path] = None) -> GitOpResult:
        """回滚本次已登记快照；没有安全清单时失败并保留现场。

        无参数调用只使用当前驱动最近一次成功快照及其登记路径。显式传入
        ``paths``/``manifest_path`` 时委托给 :meth:`rollback_paths`，但仍
        要求该清单由本实例的 ``snapshot_paths`` 成功发布，防止旧调用方
        随意指向一个不完整或外部清单。
        """
        if manifest_path is None and paths is None:
            if not self._latest_snapshot:
                return GitOpResult(
                    success=False,
                    error_code="rollback_manifest_required",
                    error_message=(
                        "没有本次已登记且完整校验的快照清单，拒绝回滚；"
                        "工作区原样保留。请先对明确路径调用 snapshot_paths"
                    ),
                )
            manifest_path = Path(self._latest_snapshot)
            paths = list(self._registered_snapshots.get(self._latest_snapshot, []))
        elif manifest_path is None or paths is None:
            return GitOpResult(
                success=False,
                error_code="rollback_arguments_required",
                error_message="paths 与 manifest_path 必须同时提供，或两者都省略",
            )
        resolved = str(Path(manifest_path).resolve())
        if resolved not in self._registered_snapshots:
            return GitOpResult(
                success=False,
                error_code="rollback_manifest_not_registered",
                error_message=(
                    "清单不是本次运行通过 snapshot_paths 成功登记的安全快照，"
                    f"拒绝回滚: {manifest_path}"
                ),
                metadata={"manifest_path": str(manifest_path)},
            )
        return self.rollback_paths(paths, manifest_path)

    def rollback_paths(self, paths: Sequence[str], manifest_path: Path) -> GitOpResult:
        """在完整清单和全部哈希验证通过后，checkout 明确 tracked 路径。

        校验范围覆盖清单中的**全部条目**，而不仅是本次要回滚的子集；只要
        任一备份缺失、大小或哈希不符，就不会执行任何 checkout。随后还会
        比较 HEAD、index 摘要和当前源文件哈希，避免快照后新增的外部修改
        被覆盖。untracked 路径只报告“保留”，绝不删除。
        """
        if not self.is_git_repo():
            return GitOpResult(
                success=False,
                error_code="non_git_not_allowed",
                error_message="非 Git 模式禁止 checkout/rollback",
                metadata={"git_rollback_available": False},
            )
        normalized, path_error = self.normalize_repo_paths(paths)
        if path_error is not None:
            return path_error
        if not normalized:
            return GitOpResult(
                success=False,
                error_code="paths_required",
                error_message="rollback 至少需要一个明确路径，禁止全仓回滚",
            )

        manifest, error = self._read_and_validate_manifest(
            Path(manifest_path), require_run_match=True
        )
        if error is not None:
            return error
        entries = manifest.get("files", [])
        by_path: Dict[str, Dict[str, Any]] = {}
        for entry in entries:
            by_path[entry["path"]] = entry
        missing_requested = [p for p in normalized if p not in by_path]
        if missing_requested:
            return GitOpResult(
                success=False,
                error_code="path_missing_from_manifest",
                error_message="请求回滚的路径不在安全清单中: " + ", ".join(missing_requested),
                metadata={"missing_paths": missing_requested, "manifest_path": str(manifest_path)},
            )

        # 快照后如果 HEAD/index 改变，继续 checkout 可能覆盖用户新操作。
        current_head_result = self._run_git("rev-parse", "--verify", "HEAD", check=False)
        current_head = current_head_result.stdout.strip() if current_head_result.success else ""
        if manifest.get("head", "") != current_head:
            return GitOpResult(
                success=False,
                error_code="head_changed_since_snapshot",
                error_message="快照后 HEAD 已变化，拒绝用旧清单覆盖现场",
                metadata={"snapshot_head": manifest.get("head", ""), "current_head": current_head},
            )
        current_index_result = self._run_git("ls-files", "--stage", "-z", check=False)
        if not current_index_result.success:
            return GitOpResult(
                success=False,
                error_code="index_read_failed",
                error_message="回滚前无法读取 Git index",
            )
        current_index = hashlib.sha256(
            current_index_result.stdout.encode("utf-8", "surrogateescape")
        ).hexdigest()
        if manifest.get("index_hash", "") != current_index:
            return GitOpResult(
                success=False,
                error_code="index_changed_since_snapshot",
                error_message="快照后 Git index 已变化，拒绝回滚以免覆盖用户暂存状态",
                metadata={
                    "snapshot_index_hash": manifest.get("index_hash", ""),
                    "current_index_hash": current_index,
                },
            )

        # 比较当前工作区与快照时记录的源哈希。如果文件在快照后又变化，
        # 则新变化没有备份，必须停止而不是直接覆盖。
        changed_since_snapshot: List[str] = []
        for rel in normalized:
            entry = by_path[rel]
            source = self._repo_root.joinpath(*rel.split("/"))
            source_exists = source.exists() or source.is_symlink()
            if bool(entry.get("exists", True)) != source_exists:
                changed_since_snapshot.append(rel)
                continue
            if not source_exists:
                continue
            try:
                if entry.get("kind") == "symlink" or source.is_symlink():
                    current_hash = hashlib.sha256(
                        os.readlink(source).encode("utf-8", "surrogateescape")
                    ).hexdigest()
                else:
                    current_hash = self._sha256_file(source)
            except (OSError, UnicodeError):
                changed_since_snapshot.append(rel)
                continue
            if current_hash != entry.get("sha256"):
                changed_since_snapshot.append(rel)
        if changed_since_snapshot:
            return GitOpResult(
                success=False,
                error_code="worktree_changed_since_snapshot",
                error_message=(
                    "快照后这些路径又发生变化，继续回滚会丢失未备份修改: "
                    + ", ".join(changed_since_snapshot)
                ),
                metadata={"changed_paths": changed_since_snapshot},
            )

        tracked_result = self._run_git(
            "ls-files", "--stage", "-z", "--", *normalized,
            literal_pathspecs=True, check=False,
        )
        if not tracked_result.success:
            return GitOpResult(
                success=False,
                error_code="tracked_path_check_failed",
                stderr=tracked_result.stderr,
                error_message="无法确认回滚路径的 tracked 状态",
            )
        tracked_tokens = [token for token in tracked_result.stdout.split("\0") if token]
        tracked_paths: Set[str] = set()
        for token in tracked_tokens:
            # ls-files --stage 记录格式："<mode> <sha> <stage>\t<path>"。
            if "\t" in token:
                tracked_paths.add(token.split("\t", 1)[1])

        checkout_paths = [p for p in normalized if p in tracked_paths]
        untracked_preserved = [p for p in normalized if p not in tracked_paths]
        checkout_stdout = ""
        checkout_stderr = ""
        returncode = 0
        if checkout_paths:
            checkout_result = self._run_git(
                "checkout", "--", *checkout_paths, literal_pathspecs=True
            )
            checkout_stdout = checkout_result.stdout
            checkout_stderr = checkout_result.stderr
            returncode = checkout_result.returncode
            if not checkout_result.success:
                return GitOpResult(
                    success=False,
                    stdout=checkout_stdout,
                    stderr=checkout_stderr,
                    returncode=returncode,
                    error_code="git_checkout_failed",
                    error_message="精确 git checkout 失败，未执行任何全仓回滚: "
                    + checkout_result.error_message,
                    metadata={
                        "requested_paths": normalized,
                        "checkout_paths": checkout_paths,
                        "untracked_preserved": untracked_preserved,
                        "manifest_path": str(manifest_path),
                    },
                )

        reports = []
        for rel in normalized:
            if rel in checkout_paths:
                action = "restored_tracked_worktree"
            else:
                action = "preserved_untracked"
            reports.append({"path": rel, "action": action})
        return GitOpResult(
            success=True,
            stdout=(
                f"已精确回滚 {len(checkout_paths)} 个 tracked 路径；"
                f"保留 {len(untracked_preserved)} 个 untracked 路径"
            ),
            stderr=checkout_stderr,
            returncode=returncode,
            metadata={
                "restored_paths": checkout_paths,
                "untracked_preserved": untracked_preserved,
                "reports": reports,
                "manifest_path": str(manifest_path),
                "index_changed_by_rollback": False,
            },
        )

    def restore_uncommitted(self, manifest_path: Path) -> GitOpResult:
        """从完整快照恢复明确文件，恢复后不执行任何 ``git add``。

        所有备份先通过与回滚相同的完整清单校验，然后逐个以临时文件加
        ``os.replace`` 的方式写回。该函数只改变工作区文件，不主动改变
        index；用户原有暂存状态由当前 Git index 自然保留。
        """
        manifest, error = self._read_and_validate_manifest(
            Path(manifest_path), require_run_match=True
        )
        if error is not None:
            return error
        entries = manifest.get("files", [])
        restored: List[str] = []
        errors: List[str] = []
        for entry in entries:
            rel = entry["path"]
            if not entry.get("exists", True):
                errors.append(f"{rel}: 快照记录的是删除，没有可恢复的文件内容")
                continue
            source = Path(manifest_path).resolve().parent / entry["backup_path"]
            dest = self._repo_root.joinpath(*rel.split("/"))
            try:
                # 每次写回前重新做路径校验，防止快照后父目录被替换为链接。
                _, path_error = self.normalize_repo_paths([rel])
                if path_error is not None:
                    errors.append(f"{rel}: {path_error.error_message}")
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                if entry.get("kind") == "symlink":
                    link_target = source.read_text(encoding="utf-8")
                    temp_link = dest.parent / f".{dest.name}.restore-{os.getpid()}-{time.time_ns()}"
                    try:
                        os.symlink(link_target, temp_link)
                        os.replace(temp_link, dest)
                    finally:
                        if temp_link.is_symlink() or temp_link.exists():
                            temp_link.unlink()
                else:
                    temp_file = dest.parent / f".{dest.name}.restore-{os.getpid()}-{time.time_ns()}"
                    try:
                        shutil.copy2(source, temp_file)
                        os.replace(temp_file, dest)
                    finally:
                        if temp_file.exists():
                            temp_file.unlink()
                restored.append(rel)
            except OSError as exc:
                errors.append(f"{rel}: 恢复失败: {exc}")
        if errors:
            return GitOpResult(
                success=False,
                stdout=f"已恢复 {len(restored)} 个文件",
                error_code="restore_io_failed",
                error_message="恢复过程中发生错误: " + "; ".join(errors[:5]),
                metadata={"restored_paths": restored, "errors": errors, "staging_performed": False},
            )
        return GitOpResult(
            success=True,
            stdout=f"已恢复 {len(restored)} 个文件；未执行 git add",
            metadata={
                "restored_paths": restored,
                "staged": False,
                "staging_performed": False,
                "manifest_path": str(manifest_path),
            },
        )

    # ------------------------------------------------------------------ #
    # Git 子进程与状态解析                                                #
    # ------------------------------------------------------------------ #

    def _run_git(
        self,
        *args: str,
        check: bool = True,
        literal_pathspecs: bool = False,
    ) -> GitOpResult:
        """使用 argv 执行 Git；``literal_pathspecs`` 关闭通配符 pathspec。"""
        return self._run_git_with_env(
            os.environ.copy(),
            *args,
            check=check,
            literal_pathspecs=literal_pathspecs,
        )

    def _run_git_with_env(
        self,
        env: dict,
        *args: str,
        check: bool = True,
        literal_pathspecs: bool = False,
    ) -> GitOpResult:
        """使用指定环境执行 Git，不调用 shell，也不拼接命令字符串。"""
        if shutil.which("git") is None:
            return GitOpResult(
                success=False,
                error_code="git_binary_missing",
                error_message="git 命令未找到，请先安装 git",
            )
        cmd = ["git", "-C", str(self._repo_root)]
        if literal_pathspecs:
            # 该全局选项必须位于 Git 子命令之前，确保 * 等字符是文件名的
            # 一部分，而不是可能匹配多个用户文件的 pathspec 通配符。
            cmd.append("--literal-pathspecs")
        cmd.extend(args)
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="surrogateescape",
                timeout=self._git_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return GitOpResult(
                success=False,
                error_code="git_timeout",
                error_message=f"git 命令超时（>{self._git_timeout}s）",
            )
        except OSError as exc:
            return GitOpResult(
                success=False,
                error_code="git_execution_failed",
                error_message=f"无法执行 git: {exc}",
            )
        success = proc.returncode == 0
        if check and not success:
            return GitOpResult(
                success=False,
                stdout=proc.stdout,
                stderr=proc.stderr,
                returncode=proc.returncode,
                error_code="git_command_failed",
                error_message=proc.stderr.strip() or f"git 退出码 {proc.returncode}",
            )
        return GitOpResult(
            success=success,
            stdout=proc.stdout,
            stderr=proc.stderr,
            returncode=proc.returncode,
            error_code="" if success else "git_command_failed",
            error_message="" if success else (proc.stderr.strip() or f"git 退出码 {proc.returncode}"),
        )

    def _is_git_worktree_uncached(self) -> bool:
        """强制重新探测 Git，避免缓存影响目录变化后的预检。"""
        result = self._run_git("rev-parse", "--is-inside-work-tree", check=False)
        value = result.success and result.stdout.strip() == "true"
        self._is_repo_cache = value
        return value

    def _read_status_entries(self) -> Tuple[List[_StatusEntry], Optional[GitOpResult]]:
        """读取 NUL 分隔状态，正确处理空格、中文和重命名源路径。"""
        result = self._run_git(
            "status", "--porcelain=v1", "-z", "--untracked-files=all", check=False
        )
        if not result.success:
            return [], GitOpResult(
                success=False,
                error_code="status_read_failed",
                stdout=result.stdout,
                stderr=result.stderr,
                returncode=result.returncode,
                error_message="无法读取 Git status: " + result.stderr.strip(),
            )
        tokens = result.stdout.split("\0")
        entries: List[_StatusEntry] = []
        index = 0
        while index < len(tokens):
            record = tokens[index]
            index += 1
            if not record:
                continue
            if len(record) < 4:
                return [], GitOpResult(
                    success=False,
                    error_code="status_parse_failed",
                    error_message="Git status 记录无法可靠解析，停止: " + repr(record),
                )
            xy = record[:2]
            path = record[3:]
            original = ""
            if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
                if index >= len(tokens) or not tokens[index]:
                    return [], GitOpResult(
                        success=False,
                        error_code="status_parse_failed",
                        error_message=f"重命名/复制记录缺少源路径: {path}",
                    )
                original = tokens[index]
                index += 1
            entries.append(
                _StatusEntry(
                    path=path,
                    index_status=xy[0],
                    worktree_status=xy[1],
                    original_path=original,
                )
            )
        return entries, None

    def _read_cached_entries(self) -> Tuple[List[_StatusEntry], Optional[GitOpResult]]:
        """读取 index 相对 HEAD 的 name-status；重命名包含源和目标。"""
        result = self._run_git(
            "diff", "--cached", "--name-status", "-z", "--no-renames", check=False
        )
        # 先用 no-renames，使普通 staged 集合就是删除/新增路径列表；提交
        # 精确路径时不依赖 Git 的重命名猜测，cached 核对更直接。
        if not result.success:
            return [], GitOpResult(
                success=False,
                error_code="cached_index_read_failed",
                stderr=result.stderr,
                returncode=result.returncode,
                error_message="无法读取 Git cached 集合: " + result.stderr.strip(),
            )
        tokens = [token for token in result.stdout.split("\0") if token]
        entries: List[_StatusEntry] = []
        index = 0
        while index < len(tokens):
            status = tokens[index]
            index += 1
            if not status:
                continue
            code = status[0]
            if code in ("R", "C"):
                if index + 1 >= len(tokens):
                    return [], GitOpResult(
                        success=False,
                        error_code="cached_index_parse_failed",
                        error_message="cached 重命名记录不完整",
                    )
                original = tokens[index]
                path = tokens[index + 1]
                index += 2
                entries.append(_StatusEntry(path, code, " ", original))
            else:
                if index >= len(tokens):
                    return [], GitOpResult(
                        success=False,
                        error_code="cached_index_parse_failed",
                        error_message=f"cached 状态记录缺少路径: {status}",
                    )
                path = tokens[index]
                index += 1
                entries.append(_StatusEntry(path, code, " "))
        return entries, None

    # ------------------------------------------------------------------ #
    # 哈希、清单和文件安全辅助                                            #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _sha256_file(path: Path) -> str:
        """流式计算普通文件 SHA-256，避免把大文件一次性读入内存。"""
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _hash_paths_for_baseline(
        self, paths: Sequence[str]
    ) -> Tuple[Dict[str, Optional[str]], Dict[str, str], List[str]]:
        """为预检路径计算内容/链接目标哈希；缺失文件哈希为 None。"""
        hashes: Dict[str, Optional[str]] = {}
        kinds: Dict[str, str] = {}
        errors: List[str] = []
        for rel in paths:
            path = self._repo_root.joinpath(*rel.split("/"))
            try:
                if path.is_symlink():
                    target = os.readlink(path)
                    hashes[rel] = hashlib.sha256(
                        target.encode("utf-8", "surrogateescape")
                    ).hexdigest()
                    kinds[rel] = "symlink"
                elif path.is_file():
                    hashes[rel] = self._sha256_file(path)
                    kinds[rel] = "file"
                elif path.exists():
                    # 目录或 submodule 不递归哈希；记录类型，后续精确提交
                    # 会拒绝目录，避免意外扩大范围。
                    hashes[rel] = None
                    kinds[rel] = "non_file"
                else:
                    hashes[rel] = None
                    kinds[rel] = "missing"
            except (OSError, UnicodeError) as exc:
                errors.append(f"{rel}: {exc}")
        return hashes, kinds, errors

    def _copy_one_snapshot_source(
        self,
        rel: str,
        source: Path,
        temp_dir: Path,
        original_status: str,
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        """复制单个文件/链接并生成清单记录。"""
        backup_rel = f"files/{rel}"
        destination = temp_dir.joinpath(*backup_rel.split("/"))
        try:
            source_lstat = source.lstat()
        except FileNotFoundError:
            # 已删除的 tracked 文件没有可复制内容，但 Git checkout 可以
            # 从 index/HEAD 恢复；必须明确记录 exists=False。
            if "D" in original_status:
                return (
                    {
                        "path": rel,
                        "backup_path": "",
                        "status": original_status,
                        "original_status": original_status,
                        "exists": False,
                        "kind": "missing",
                        "size": 0,
                        "sha256": None,
                    },
                    None,
                )
            return {}, f"路径不存在或不可读: {rel}"
        except OSError as exc:
            return {}, f"无法读取 {rel}: {exc}"

        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(source_lstat.st_mode):
                # normalize_repo_paths 已用 resolve + relative_to 检查链接
                # 目标；Python 3.8 因此也不依赖 Path.is_relative_to。
                link_target = os.readlink(source)
                target_bytes = link_target.encode("utf-8", "surrogateescape")
                destination.write_text(link_target, encoding="utf-8")
                sha = hashlib.sha256(target_bytes).hexdigest()
                kind = "symlink"
                size = len(target_bytes)
            elif stat.S_ISREG(source_lstat.st_mode):
                before = source.lstat()
                sha = self._copy_regular_with_hash(source, destination)
                after = source.lstat()
                if (
                    before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_ino != after.st_ino
                ):
                    return {}, f"复制期间源文件发生变化: {rel}"
                backup_sha = self._sha256_file(destination)
                if backup_sha != sha:
                    return {}, f"复制后哈希不一致: {rel}"
                size = destination.stat().st_size
                kind = "file"
            else:
                return {}, f"不是普通文件或符号链接，拒绝递归复制: {rel}"
            return (
                {
                    "path": rel,
                    "backup_path": backup_rel,
                    "status": original_status,
                    "original_status": original_status,
                    "exists": True,
                    "kind": kind,
                    "size": size,
                    "sha256": sha,
                    "source_size": source_lstat.st_size,
                    "source_mtime_ns": source_lstat.st_mtime_ns,
                },
                None,
            )
        except (OSError, UnicodeError) as exc:
            return {}, f"复制 {rel} 失败: {exc}"

    @staticmethod
    def _copy_regular_with_hash(source: Path, destination: Path) -> str:
        """复制普通文件、持久化备份并返回复制后的源内容 SHA-256。

        这里使用 ``shutil.copy2`` 保留元数据，同时让真实 OSError 以及上层
        故障注入都能沿快照失败路径传播。复制完成后重新流式读取源文件计算
        哈希；调用方还会读取备份哈希并比较，任何不一致都禁止发布清单。
        """
        shutil.copy2(source, destination, follow_symlinks=False)
        with destination.open("rb+") as handle:
            handle.flush()
            os.fsync(handle.fileno())
        return GitDriver._sha256_file(source)

    def _read_and_validate_manifest(
        self, manifest_path: Path, require_run_match: bool
    ) -> Tuple[Dict[str, Any], Optional[GitOpResult]]:
        """读取并完整验证清单及所有备份，不做任何工作区写入。"""
        try:
            path = manifest_path.expanduser().resolve(strict=True)
            if not path.is_file():
                raise OSError("manifest 不是普通文件")
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, GitOpResult(
                success=False,
                error_code="manifest_missing",
                error_message=f"安全清单不存在: {manifest_path}；工作区保持不变",
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return {}, GitOpResult(
                success=False,
                error_code="manifest_unreadable",
                error_message=f"无法读取安全清单 {manifest_path}: {exc}；工作区保持不变",
            )
        if not isinstance(data, dict):
            return {}, GitOpResult(
                success=False,
                error_code="manifest_incomplete",
                error_message="manifest 顶层必须是 JSON 对象",
            )
        if data.get("schema_version") != self.MANIFEST_SCHEMA_VERSION:
            return {}, GitOpResult(
                success=False,
                error_code="manifest_schema_unsupported",
                error_message="manifest schema_version 不受支持，拒绝回滚",
            )
        if data.get("snapshot_complete") is not True:
            return {}, GitOpResult(
                success=False,
                error_code="manifest_incomplete",
                error_message="清单未标记 snapshot_complete=True，拒绝回滚",
            )
        if require_run_match and data.get("run_id") != self._run_id:
            return {}, GitOpResult(
                success=False,
                error_code="manifest_run_mismatch",
                error_message=(
                    f"清单 run_id={data.get('run_id')!r} 与当前 run_id={self._run_id!r} 不一致"
                ),
            )
        if str(data.get("repo_root", "")) != str(self._repo_root):
            return {}, GitOpResult(
                success=False,
                error_code="manifest_repo_mismatch",
                error_message="清单记录的 repo_root 与当前仓库不一致，禁止跨仓库回滚或恢复",
            )
        required_top_level = ("run_id", "task_id", "created_at", "repo_root", "files")
        missing_top_level = [key for key in required_top_level if key not in data]
        if missing_top_level:
            return {}, GitOpResult(
                success=False,
                error_code="manifest_incomplete",
                error_message="清单缺少必要审计字段: " + ", ".join(missing_top_level),
            )
        try:
            created_at = _datetime.datetime.fromisoformat(
                str(data["created_at"]).replace("Z", "+00:00")
            )
        except (TypeError, ValueError):
            return {}, GitOpResult(
                success=False,
                error_code="manifest_incomplete",
                error_message="清单 created_at 不是合法 ISO-8601 时间",
            )
        if created_at.tzinfo is None:
            return {}, GitOpResult(
                success=False,
                error_code="manifest_incomplete",
                error_message="清单 created_at 必须包含时区",
            )
        files = data.get("files")
        if not isinstance(files, list) or not files:
            return {}, GitOpResult(
                success=False,
                error_code="manifest_incomplete",
                error_message="清单 files 必须是非空数组；空清单不能证明备份完整",
            )

        seen: Set[str] = set()
        base_dir = path.parent
        for entry in files:
            if not isinstance(entry, dict):
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_incomplete",
                    error_message="files 中存在非对象条目",
                )
            rel = entry.get("path")
            sha = entry.get("sha256")
            size = entry.get("size")
            exists = entry.get("exists", True)
            if not isinstance(rel, str) or not rel or rel in seen:
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_incomplete",
                    error_message=f"清单路径缺失或重复: {rel!r}",
                )
            if not isinstance(entry.get("status"), str) or not entry["status"]:
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_incomplete",
                    error_message=f"清单条目缺少原始 Git status: {rel}",
                )
            seen.add(rel)
            normalized, path_error = self.normalize_repo_paths([rel])
            if path_error is not None or normalized != [rel]:
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_path_invalid",
                    error_message=f"清单路径不安全或未规范化: {rel}",
                )
            if not exists:
                if entry.get("kind") != "missing" or sha is not None:
                    return {}, GitOpResult(
                        success=False,
                        error_code="manifest_incomplete",
                        error_message=f"删除条目字段不一致: {rel}",
                    )
                continue
            if not isinstance(sha, str) or len(sha) != 64:
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_incomplete",
                    error_message=f"清单缺少合法 SHA-256: {rel}",
                )
            if not isinstance(size, int) or size < 0:
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_incomplete",
                    error_message=f"清单缺少合法 size: {rel}",
                )
            backup_rel = entry.get("backup_path")
            if not isinstance(backup_rel, str) or not backup_rel:
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_incomplete",
                    error_message=f"清单缺少 backup_path: {rel}",
                )
            backup_path = base_dir.joinpath(*PurePosixPath(backup_rel).parts)
            try:
                backup_resolved = backup_path.resolve(strict=True)
                backup_resolved.relative_to(base_dir)
            except (OSError, ValueError, RuntimeError):
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_path_invalid",
                    error_message=f"备份路径逃逸快照目录或不存在: {rel} -> {backup_rel}",
                )
            if not backup_resolved.is_file():
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_backup_missing",
                    error_message=f"备份不是普通文件: {rel}",
                )
            try:
                actual_size = backup_resolved.stat().st_size
                if actual_size != size:
                    return {}, GitOpResult(
                        success=False,
                        error_code="manifest_size_mismatch",
                        error_message=(
                            f"备份大小不符: {rel}，期望 {size}，实际 {actual_size}"
                        ),
                    )
                if entry.get("kind") == "symlink":
                    # 链接备份是文本形式的 link target，仍按普通文件哈希。
                    actual_sha = self._sha256_file(backup_resolved)
                else:
                    actual_sha = self._sha256_file(backup_resolved)
            except OSError as exc:
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_backup_unreadable",
                    error_message=f"无法读取备份 {rel}: {exc}",
                )
            if actual_sha != sha:
                return {}, GitOpResult(
                    success=False,
                    error_code="manifest_hash_mismatch",
                    error_message=(
                        f"备份 SHA-256 不符: {rel}，期望 {sha[:12]}，"
                        f"实际 {actual_sha[:12]}；拒绝任何 checkout"
                    ),
                    metadata={"path": rel, "expected_sha256": sha, "actual_sha256": actual_sha},
                )
        return data, None

    def _write_manifest_and_fsync(self, path: Path, data: Dict[str, Any]) -> None:
        """原子-ish 写入清单内容并 fsync；调用方负责目录发布。"""
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
        with path.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        """尽力同步目录项；文件系统不支持目录 fsync 时忽略特定错误。"""
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        try:
            descriptor = os.open(str(path), flags)
        except OSError:
            # 某些平台不允许打开目录；文件内容已经 fsync，不能因此把
            # 已完成的复制误报为失败。
            return
        try:
            os.fsync(descriptor)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP, getattr(errno, "EBADF", 9)):
                raise
        finally:
            os.close(descriptor)

    def _write_baseline(self, baseline: Dict[str, Any]) -> Optional[GitOpResult]:
        """把预检基线写入 run_dir，不触碰 Git index/HEAD。"""
        try:
            self._run_dir.mkdir(parents=True, exist_ok=True)
            temp_path = self._run_dir / f".preflight-{os.getpid()}-{time.time_ns()}.tmp"
            self._write_manifest_and_fsync(temp_path, baseline)
            os.replace(str(temp_path), str(self._baseline_path))
            self._fsync_directory(self._run_dir)
            return None
        except (OSError, TypeError, ValueError, UnicodeError) as exc:
            return GitOpResult(
                success=False,
                error_code="baseline_write_failed",
                error_message=f"预检基线写入失败，停止: {exc}",
                metadata={"baseline_path": str(self._baseline_path)},
            )

    def _load_baseline(self, baseline: Any) -> Tuple[Dict[str, Any], Optional[GitOpResult]]:
        """从字典或 JSON 路径加载并基本校验预检基线。"""
        if isinstance(baseline, GitOpResult):
            baseline = baseline.metadata.get("baseline")
        if isinstance(baseline, dict):
            data = baseline
        elif isinstance(baseline, (str, os.PathLike)):
            try:
                data = json.loads(Path(baseline).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                return {}, GitOpResult(
                    success=False,
                    error_code="invalid_baseline",
                    error_message=f"无法读取预检基线: {exc}",
                )
        else:
            return {}, GitOpResult(
                success=False,
                error_code="invalid_baseline",
                error_message="baseline 必须是字典、GitOpResult 或 JSON 路径",
            )
        if not isinstance(data, dict) or data.get("complete") is not True:
            return {}, GitOpResult(
                success=False,
                error_code="invalid_baseline",
                error_message="预检基线不完整或未成功保存，拒绝旧 run 自动接管",
            )
        return data, None

    def _base_baseline(self, git_available: bool) -> Dict[str, Any]:
        """创建所有预检模式共享的基线头部。"""
        return {
            "schema_version": self.BASELINE_SCHEMA_VERSION,
            "complete": True,
            "run_id": self._run_id,
            "created_at": self._utc_now(),
            "repo_root": str(self._repo_root),
            "git_available": git_available,
            "git_rollback_available": git_available,
            "head": "",
            "head_tree": "",
            "branch": "",
            "index_hash": "",
            "staged_paths": [],
            "unstaged_paths": [],
            "untracked_paths": [],
            "renamed_paths": [],
            "protected_paths": [],
            "path_hashes": {},
        }

    @staticmethod
    def _invalid_path(raw: str, reason: str) -> GitOpResult:
        """生成包含原始输入的路径错误，便于审计和提示用户。"""
        return GitOpResult(
            success=False,
            error_code="invalid_path",
            error_message=f"拒绝不安全仓库路径 {raw!r}: {reason}",
            metadata={"path": raw, "reason": reason},
        )

    @staticmethod
    def _with_context(result: GitOpResult, field_name: str) -> GitOpResult:
        """为 allowed/protected 路径解析错误补充字段上下文。"""
        result.metadata["path_field"] = field_name
        return result

    @staticmethod
    def _snapshot_failure(
        code: str,
        message: str,
        snapshot_dir: str = "",
        path: str = "",
    ) -> GitOpResult:
        """构造快照失败结果；所有失败均显式设置 snapshot_complete=False。"""
        metadata: Dict[str, Any] = {}
        if snapshot_dir:
            metadata["snapshot_dir"] = snapshot_dir
        if path:
            metadata["path"] = path
        return GitOpResult(
            success=False,
            error_code=code,
            error_message=message,
            snapshot_complete=False,
            metadata=metadata,
        )

    @staticmethod
    def _is_safe_revision(value: str) -> bool:
        """限制内部 diff 使用的 revision 字符，避免选项注入。"""
        if not value or value.startswith("-") or "\x00" in value:
            return False
        allowed = set("0123456789abcdefABCDEF")
        if len(value) >= 7 and all(ch in allowed for ch in value):
            return True
        # 分支名可能包含 /、_、- 和 .，但不允许空白、冒号、波浪号等复杂
        # revision 表达式；本模块自动生成的基线始终是完整 SHA。
        return all(ch.isalnum() or ch in "/_.-" for ch in value) and ".." not in value

    @staticmethod
    def _utc_now() -> str:
        """返回带时区的 ISO-8601 UTC 时间。"""
        return _datetime.datetime.now(_datetime.timezone.utc).isoformat()


# Python 3.8 兼容：Path.is_relative_to 在 3.9 才提供。模块中统一使用
# relative_to 捕获 ValueError；此标记仅用于说明支持版本，不改变行为。
__all__ = ["GitOpResult", "DiffStats", "GitDriver"]
