"""融合工程 P0 安全门禁的真实仓库与真实执行器测试。

本文件只使用 Python 标准库和临时目录中的真实 Git 仓库，不通过 mock
伪造 Git 成功。测试覆盖 REQ-FUSION-004~008 的关键失败关闭行为：

* 脏工作区默认停止，allow-dirty 只保存基线，不 stash/reset/clean；
* 提交只能包含明确且通过路径校验的文件，不能卷入用户索引；
* 快照完整并重新校验后才允许精确回滚，失败时保留现场；
* 命令授权与 SafeCommandRunner 在子进程启动前拦截危险命令。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional

# 允许直接从本文件所在目录运行 unittest，而不依赖调用者预先设置 PYTHONPATH。
SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from autonomous.git_driver import GitDriver, GitOpResult  # noqa: E402
from autonomous.smart_confirmation import (  # noqa: E402
    ConfirmationDecision,
    SafeCommandRunner,
    SmartConfirmation,
    command_fingerprint,
    validate_approval,
)


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """在临时仓库执行 Git，并按需断言命令成功。"""
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def init_repo() -> Path:
    """创建带一个初始提交的真实仓库。"""
    repo = Path(tempfile.mkdtemp(prefix="fusion-git-security-"))
    run_git(repo, "init", "-b", "main")
    run_git(repo, "config", "user.name", "Security Test")
    run_git(repo, "config", "user.email", "security@test.local")
    (repo / "tracked.txt").write_text("base tracked\n", encoding="utf-8")
    (repo / "user.txt").write_text("base user\n", encoding="utf-8")
    run_git(repo, "add", "--", "tracked.txt", "user.txt")
    run_git(repo, "commit", "-m", "init")
    return repo


def sha256_file(path: Path) -> str:
    """计算测试证据文件的 SHA-256。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def head_sha(repo: Path) -> str:
    """读取完整 HEAD；未出生分支返回空字符串。"""
    result = run_git(repo, "rev-parse", "--verify", "HEAD", check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def index_sha(repo: Path) -> str:
    """对 ls-files --stage 的原始 NUL 输出求哈希，用于比较索引。"""
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--stage", "-z"],
        capture_output=True,
        check=True,
    )
    return hashlib.sha256(result.stdout).hexdigest()


def worktree_hashes(repo: Path) -> Dict[str, Optional[str]]:
    """收集测试关注文件的内容哈希，缺失文件记为 None。"""
    names = [
        "tracked.txt",
        "user.txt",
        "agent.txt",
        "agent new.txt",
        "untracked.txt",
        "user_untracked.txt",
        "staged.txt",
    ]
    result: Dict[str, Optional[str]] = {}
    for name in names:
        path = repo / name
        result[name] = sha256_file(path) if path.is_file() else None
    return result


class GitSecurityTestCase(unittest.TestCase):
    """为每个 Git 测试提供独立临时仓库和驱动器。"""

    def setUp(self) -> None:
        self.repo = init_repo()
        self.run_dir = self.repo.parent / "run-evidence"
        self.driver = GitDriver(
            self.repo,
            run_id="fusion-run",
            run_dir=self.run_dir,
            author_name="Fusion Agent",
            author_email="agent@test.local",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.repo, ignore_errors=True)
        shutil.rmtree(self.run_dir, ignore_errors=True)


class TestPreflight(GitSecurityTestCase):
    """脏区分类、基线和非 Git 模式。"""

    def test_default_dirty_worktree_stops_without_mutation(self) -> None:
        """staged/unstaged/untracked 同时存在时默认失败且现场不变。"""
        (self.repo / "staged.txt").write_text("staged base\n", encoding="utf-8")
        run_git(self.repo, "add", "--", "staged.txt")
        run_git(self.repo, "commit", "-m", "add staged fixture")
        (self.repo / "staged.txt").write_text("user staged\n", encoding="utf-8")
        run_git(self.repo, "add", "--", "staged.txt")
        (self.repo / "tracked.txt").write_text("user unstaged\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("user untracked\n", encoding="utf-8")

        before_head = head_sha(self.repo)
        before_index = index_sha(self.repo)
        before_files = worktree_hashes(self.repo)
        result = self.driver.preflight()

        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "dirty_worktree")
        self.assertIn("staged.txt", result.staged_paths)
        self.assertIn("tracked.txt", result.unstaged_paths)
        self.assertIn("untracked.txt", result.untracked_paths)
        self.assertIn("staged.txt", result.protected_paths)
        self.assertEqual(head_sha(self.repo), before_head)
        self.assertEqual(index_sha(self.repo), before_index)
        self.assertEqual(worktree_hashes(self.repo), before_files)
        self.assertFalse((self.run_dir / "preflight_baseline.json").exists())

    def test_allow_dirty_saves_baseline_and_records_rename(self) -> None:
        """allow-dirty 持久化路径哈希、HEAD、分支和重命名双方路径。"""
        (self.repo / "old name.txt").write_text("rename\n", encoding="utf-8")
        run_git(self.repo, "add", "--", "old name.txt")
        run_git(self.repo, "commit", "-m", "add rename fixture")
        run_git(self.repo, "mv", "--", "old name.txt", "new name.txt")
        (self.repo / "untracked.txt").write_text("new\n", encoding="utf-8")
        before_head = head_sha(self.repo)
        before_index = index_sha(self.repo)

        result = self.driver.preflight(allow_dirty=True)

        self.assertTrue(result.success, result.error_message)
        self.assertEqual(result.head_sha, before_head)
        self.assertEqual(result.branch, "main")
        self.assertIn("new name.txt", result.renamed_paths)
        self.assertIn("old name.txt", result.protected_paths)
        self.assertIn("new name.txt", result.protected_paths)
        baseline_path = self.run_dir / "preflight_baseline.json"
        self.assertTrue(baseline_path.is_file())
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        self.assertEqual(baseline["head"], before_head)
        self.assertIn("new name.txt", baseline["path_hashes"])
        self.assertIsNotNone(baseline["index_hash"])
        self.assertEqual(head_sha(self.repo), before_head)
        self.assertEqual(index_sha(self.repo), before_index)

    def test_non_git_default_denies_and_allow_non_git_disables_writes(self) -> None:
        """非 Git 目录只有显式允许才能继续，提交和回滚仍禁用。"""
        non_git = Path(tempfile.mkdtemp(prefix="fusion-non-git-"))
        try:
            driver = GitDriver(non_git, "non-git-run", run_dir=non_git / "run")
            denied = driver.preflight()
            self.assertFalse(denied.success)
            self.assertEqual(denied.error_code, "non_git_not_allowed")

            allowed = driver.preflight(allow_non_git=True)
            self.assertTrue(allowed.success, allowed.error_message)
            self.assertFalse(allowed.metadata["git_rollback_available"])
            commit = driver.commit_paths("must fail", ["a.txt"])
            self.assertFalse(commit.success)
            self.assertEqual(commit.error_code, "non_git_not_allowed")
            rollback = driver.rollback_paths(["a.txt"], non_git / "missing.json")
            self.assertFalse(rollback.success)
            self.assertEqual(rollback.error_code, "non_git_not_allowed")
        finally:
            shutil.rmtree(non_git, ignore_errors=True)


class TestDefaultRunEvidence(GitSecurityTestCase):
    """仓库内默认 run_dir 产生的未跟踪证据不应被误判为任务越界。"""

    def test_baseline_file_does_not_appear_as_unexpected_changed_path(self) -> None:
        """未忽略 .gnhf 的临时仓库中，基线自身不污染 changed_paths_since。"""
        driver = GitDriver(self.repo, "evidence-run")
        preflight = driver.preflight()
        self.assertTrue(preflight.success, preflight.error_message)
        (self.repo / "agent.txt").write_text("agent\n", encoding="utf-8")
        changed = driver.changed_paths_since(preflight.metadata["baseline"])
        self.assertTrue(changed.success, changed.error_message)
        self.assertIn("agent.txt", changed.metadata["changed_paths"])
        evidence_changes = [
            path for path in changed.metadata["changed_paths"] if ".gnhf/" in path
        ]
        self.assertEqual(evidence_changes, [])


class TestPreciseCommit(GitSecurityTestCase):
    """精确路径提交、用户索引保护和路径逃逸。"""

    def test_commit_without_paths_requires_explicit_paths(self) -> None:
        """paths=None 绝不代表全部文件。"""
        (self.repo / "agent.txt").write_text("agent\n", encoding="utf-8")
        before_head = head_sha(self.repo)
        before_index = index_sha(self.repo)
        result = self.driver.commit("implicit all")
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "paths_required")
        self.assertEqual(head_sha(self.repo), before_head)
        self.assertEqual(index_sha(self.repo), before_index)

    def test_commit_paths_excludes_user_unstaged_and_untracked(self) -> None:
        """只提交明确文件，真实 HEAD SHA 返回且用户现场保留。"""
        (self.repo / "user.txt").write_text("user unstaged\n", encoding="utf-8")
        (self.repo / "user_untracked.txt").write_text("keep me\n", encoding="utf-8")
        (self.repo / "agent new.txt").write_text("agent special\n", encoding="utf-8")
        before_head = head_sha(self.repo)

        result = self.driver.commit_paths("agent only", ["agent new.txt"])

        self.assertTrue(result.success, result.error_message)
        self.assertEqual(result.head_sha, head_sha(self.repo))
        self.assertNotEqual(result.head_sha, before_head)
        self.assertEqual(result.stdout.strip(), result.head_sha)
        committed = run_git(
            self.repo, "show", "--name-only", "--format=", "HEAD"
        ).stdout.splitlines()
        self.assertEqual(committed, ["agent new.txt"])
        self.assertIn("user unstaged", (self.repo / "user.txt").read_text())
        self.assertTrue((self.repo / "user_untracked.txt").is_file())
        cached = run_git(self.repo, "diff", "--cached", "--name-only").stdout
        self.assertEqual(cached, "")

    def test_directory_path_is_rejected_instead_of_recursive_add(self) -> None:
        """显式路径必须是文件或已删除文件，目录不能展开为全目录暂存。"""
        source_dir = self.repo / "src"
        source_dir.mkdir()
        (source_dir / "a.py").write_text("a\n", encoding="utf-8")
        (source_dir / "b.py").write_text("b\n", encoding="utf-8")
        result = self.driver.commit_paths("directory", ["src"])
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "invalid_path")
        self.assertEqual(run_git(self.repo, "diff", "--cached", "--name-only").stdout, "")

    def test_unchanged_requested_file_is_not_staged_or_committed(self) -> None:
        """允许列表可包含未变化路径；只有实际变化的明确路径进入提交。"""
        (self.repo / "agent.txt").write_text("changed\n", encoding="utf-8")
        result = self.driver.commit_paths(
            "one changed one unchanged", ["agent.txt", "tracked.txt"]
        )
        self.assertTrue(result.success, result.error_message)
        committed = run_git(
            self.repo, "show", "--name-only", "--format=", "HEAD"
        ).stdout.splitlines()
        self.assertEqual(committed, ["agent.txt"])

    def test_existing_staged_content_blocks_commit(self) -> None:
        """即使用户只 staged 一个文件，也不能为提交而移动或卷入索引。"""
        (self.repo / "user.txt").write_text("user staged\n", encoding="utf-8")
        run_git(self.repo, "add", "--", "user.txt")
        (self.repo / "agent.txt").write_text("agent\n", encoding="utf-8")
        before_head = head_sha(self.repo)
        before_index = index_sha(self.repo)

        result = self.driver.commit_paths("agent", ["agent.txt"])

        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "staged_changes_present")
        self.assertIn("user.txt", result.metadata["staged_paths"])
        self.assertEqual(index_sha(self.repo), before_index)
        self.assertEqual(head_sha(self.repo), before_head)
        self.assertFalse(run_git(self.repo, "diff", "--cached", "--name-only").stdout.count("agent.txt"))

    def test_leading_and_trailing_spaces_are_literal_filename(self) -> None:
        """文件名首尾空格属于路径本身，不能被 strip 后误指向其他文件。"""
        name = "  spaced #*.txt  "
        (self.repo / name).write_text("special\n", encoding="utf-8")
        result = self.driver.commit_paths("space path", [name])
        self.assertTrue(result.success, result.error_message)
        committed = run_git(
            self.repo, "show", "--name-only", "--format=", "HEAD"
        ).stdout.splitlines()
        self.assertEqual(committed, [name])

    def test_path_escape_absolute_dotdot_symlink_and_git_are_rejected(self) -> None:
        """危险路径在 git add 前失败，不能退化为全仓 pathspec。"""
        outside = Path(tempfile.mkdtemp(prefix="fusion-outside-"))
        try:
            outside_file = outside / "outside.txt"
            outside_file.write_text("outside\n", encoding="utf-8")
            link = self.repo / "escape-link"
            link.symlink_to(outside, target_is_directory=True)
            bad_paths = [
                str(outside_file),
                "../outside.txt",
                "escape-link/outside.txt",
                ".git/config",
            ]
            before_head = head_sha(self.repo)
            before_index = index_sha(self.repo)
            for bad_path in bad_paths:
                with self.subTest(path=bad_path):
                    result = self.driver.commit_paths("bad path", [bad_path])
                    self.assertFalse(result.success)
                    self.assertEqual(result.error_code, "invalid_path")
                    self.assertIn(bad_path, result.error_message)
                    self.assertEqual(head_sha(self.repo), before_head)
                    self.assertEqual(index_sha(self.repo), before_index)
        finally:
            shutil.rmtree(outside, ignore_errors=True)


class TestSnapshotRollback(GitSecurityTestCase):
    """完整备份是精确回滚的前置条件。"""

    def _prepare_owned_and_user_changes(self) -> None:
        """制造两个自有路径与两个用户路径，供回滚边界断言使用。"""
        (self.repo / "tracked.txt").write_text("agent bad change\n", encoding="utf-8")
        (self.repo / "agent.txt").write_text("agent untracked\n", encoding="utf-8")
        (self.repo / "user.txt").write_text("user must survive\n", encoding="utf-8")
        (self.repo / "user_untracked.txt").write_text("user untracked\n", encoding="utf-8")

    def test_snapshot_manifest_and_rollback_only_explicit_tracked_paths(self) -> None:
        """回滚恢复自有 tracked 文件，但不删除任何 untracked，也不碰用户文件。"""
        self._prepare_owned_and_user_changes()
        snapshot_dir = self.run_dir / "snapshot-ok"
        snapshot = self.driver.snapshot_paths(
            ["tracked.txt", "agent.txt"], snapshot_dir, task_id="task-1"
        )
        self.assertTrue(snapshot.success, snapshot.error_message)
        self.assertTrue(snapshot.snapshot_complete)
        manifest_path = Path(snapshot.metadata["manifest_path"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertTrue(manifest["snapshot_complete"])
        self.assertEqual(manifest["run_id"], "fusion-run")
        self.assertEqual(manifest["task_id"], "task-1")
        self.assertEqual(len(manifest["files"]), 2)
        for entry in manifest["files"]:
            backup = snapshot_dir / entry["backup_path"]
            self.assertEqual(entry["size"], backup.stat().st_size)
            self.assertEqual(entry["sha256"], sha256_file(backup))
            self.assertIn("status", entry)
            self.assertIn("created_at", manifest)

        before_index = index_sha(self.repo)
        result = self.driver.rollback_paths(
            ["tracked.txt", "agent.txt"], manifest_path
        )

        self.assertTrue(result.success, result.error_message)
        self.assertEqual(
            (self.repo / "tracked.txt").read_text(encoding="utf-8"), "base tracked\n"
        )
        # 未跟踪的 agent.txt 只备份、不删除；用户路径完全不受影响。
        self.assertTrue((self.repo / "agent.txt").is_file())
        self.assertEqual(
            (self.repo / "user.txt").read_text(encoding="utf-8"),
            "user must survive\n",
        )
        self.assertTrue((self.repo / "user_untracked.txt").is_file())
        self.assertEqual(index_sha(self.repo), before_index)
        self.assertIn("agent.txt", result.metadata["untracked_preserved"])

    def test_rollback_without_safe_manifest_preserves_worktree(self) -> None:
        """旧 rollback() 没有本次安全清单时必须失败，不能全仓 checkout。"""
        (self.repo / "tracked.txt").write_text("do not lose\n", encoding="utf-8")
        before_index = index_sha(self.repo)
        result = self.driver.rollback()
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "rollback_manifest_required")
        self.assertEqual(
            (self.repo / "tracked.txt").read_text(encoding="utf-8"), "do not lose\n"
        )
        self.assertEqual(index_sha(self.repo), before_index)

    def test_missing_source_fails_snapshot_and_rollback(self) -> None:
        """任一明确路径不可读/不存在时，不生成完整清单且工作区不变。"""
        (self.repo / "tracked.txt").write_text("agent change\n", encoding="utf-8")
        snapshot_dir = self.run_dir / "snapshot-missing"
        result = self.driver.snapshot_paths(
            ["tracked.txt", "does-not-exist.txt"], snapshot_dir
        )
        self.assertFalse(result.success)
        self.assertFalse(result.snapshot_complete)
        self.assertEqual(result.error_code, "snapshot_read_failed")
        manifest_path = snapshot_dir / "manifest.json"
        self.assertFalse(manifest_path.exists())

        before_index = index_sha(self.repo)
        rollback = self.driver.rollback_paths(["tracked.txt"], manifest_path)
        self.assertFalse(rollback.success)
        self.assertEqual(
            (self.repo / "tracked.txt").read_text(encoding="utf-8"), "agent change\n"
        )
        self.assertEqual(index_sha(self.repo), before_index)

    def test_snapshot_directory_failure_prevents_rollback(self) -> None:
        """snapshot_dir 被普通文件占用时返回 snapshot_complete=False。"""
        (self.repo / "tracked.txt").write_text("agent change\n", encoding="utf-8")
        self.run_dir.mkdir(parents=True, exist_ok=True)
        snapshot_dir = self.run_dir / "not-a-directory"
        snapshot_dir.write_text("blocked", encoding="utf-8")
        result = self.driver.snapshot_paths(["tracked.txt"], snapshot_dir)
        self.assertFalse(result.success)
        self.assertFalse(result.snapshot_complete)
        self.assertEqual(
            (self.repo / "tracked.txt").read_text(encoding="utf-8"), "agent change\n"
        )

    def test_unregistered_rollback_path_blocks_entire_checkout(self) -> None:
        """请求集合中任一路径不在清单时，已登记路径也不能部分回滚。"""
        (self.repo / "tracked.txt").write_text("agent change\n", encoding="utf-8")
        (self.repo / "user.txt").write_text("user change\n", encoding="utf-8")
        snapshot = self.driver.snapshot_paths(
            ["tracked.txt"], self.run_dir / "snapshot-subset"
        )
        self.assertTrue(snapshot.success, snapshot.error_message)
        result = self.driver.rollback_paths(
            ["tracked.txt", "user.txt"],
            Path(snapshot.metadata["manifest_path"]),
        )
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "path_missing_from_manifest")
        self.assertIn(
            "agent change", (self.repo / "tracked.txt").read_text(encoding="utf-8")
        )
        self.assertIn(
            "user change", (self.repo / "user.txt").read_text(encoding="utf-8")
        )

    def test_tampered_backup_hash_blocks_checkout(self) -> None:
        """备份内容 hash 不符时，任何 requested path 都不得 checkout。"""
        (self.repo / "tracked.txt").write_text("agent change\n", encoding="utf-8")
        (self.repo / "user.txt").write_text("user change\n", encoding="utf-8")
        snapshot_dir = self.run_dir / "snapshot-tamper"
        snapshot = self.driver.snapshot_paths(["tracked.txt"], snapshot_dir)
        self.assertTrue(snapshot.success, snapshot.error_message)
        manifest_path = Path(snapshot.metadata["manifest_path"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        backup = snapshot_dir / manifest["files"][0]["backup_path"]
        # 保持大小不变，使本用例精确覆盖“哈希不符”，而不是提前命中大小校验。
        backup.write_bytes(b"X" * backup.stat().st_size)
        before_head = head_sha(self.repo)
        before_index = index_sha(self.repo)

        result = self.driver.rollback_paths(["tracked.txt"], manifest_path)

        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "manifest_hash_mismatch")
        self.assertEqual(
            (self.repo / "tracked.txt").read_text(encoding="utf-8"), "agent change\n"
        )
        self.assertEqual(
            (self.repo / "user.txt").read_text(encoding="utf-8"), "user change\n"
        )
        self.assertEqual(head_sha(self.repo), before_head)
        self.assertEqual(index_sha(self.repo), before_index)

    def test_restore_verifies_and_does_not_stage(self) -> None:
        """restore_uncommitted 只复制明确文件，不执行 git add。"""
        (self.repo / "tracked.txt").write_text("agent change\n", encoding="utf-8")
        snapshot_dir = self.run_dir / "snapshot-restore"
        snapshot = self.driver.snapshot_paths(["tracked.txt"], snapshot_dir)
        manifest_path = Path(snapshot.metadata["manifest_path"])
        rollback = self.driver.rollback_paths(["tracked.txt"], manifest_path)
        self.assertTrue(rollback.success, rollback.error_message)
        self.assertEqual((self.repo / "tracked.txt").read_text(), "base tracked\n")

        result = self.driver.restore_uncommitted(manifest_path)

        self.assertTrue(result.success, result.error_message)
        self.assertIn("agent change", (self.repo / "tracked.txt").read_text())
        self.assertEqual(run_git(self.repo, "diff", "--cached", "--name-only").stdout, "")
        self.assertFalse(result.metadata.get("staged", False))


class TestOwnershipAndChangedPaths(GitSecurityTestCase):
    """基线变化检测与 allowed/protected 路径归属判断。"""

    def test_assert_paths_owned_rejects_protected_and_out_of_scope(self) -> None:
        """protected 冲突与 allowed 越界分别返回明确错误。"""
        protected = self.driver.assert_paths_owned(
            ["user.txt"], ["user.txt"], ["user.txt"]
        )
        self.assertFalse(protected.success)
        self.assertEqual(protected.error_code, "protected_path_modified")

        outside = self.driver.assert_paths_owned(
            ["outside.txt"], ["agent.txt"], ["user.txt"]
        )
        self.assertFalse(outside.success)
        self.assertEqual(outside.error_code, "paths_outside_allowed")

        allowed = self.driver.assert_paths_owned(
            ["agent.txt"], ["agent.txt"], ["user.txt"]
        )
        self.assertTrue(allowed.success, allowed.error_message)

    def test_changed_paths_since_baseline_detects_new_and_protected_changes(self) -> None:
        """基线后新增修改和受保护文件的新变化都进入结构化结果。"""
        baseline_result = self.driver.preflight()
        self.assertTrue(baseline_result.success)
        baseline = baseline_result.metadata["baseline"]
        (self.repo / "agent.txt").write_text("agent\n", encoding="utf-8")
        (self.repo / "user.txt").write_text("new external user edit\n", encoding="utf-8")

        changed = self.driver.changed_paths_since(
            baseline, protected_paths=["user.txt"]
        )

        self.assertTrue(changed.success, changed.error_message)
        self.assertIn("agent.txt", changed.metadata["changed_paths"])
        self.assertIn("user.txt", changed.metadata["changed_paths"])
        self.assertIn("user.txt", changed.metadata["protected_changes"])
        ownership = self.driver.assert_paths_owned(
            changed, ["agent.txt"], ["user.txt"]
        )
        self.assertFalse(ownership.success)
        self.assertIn("user.txt", ownership.metadata["protected_conflicts"])


class TestCommandAuthorization(unittest.TestCase):
    """命令静态授权、审批和无副作用执行。"""

    def setUp(self) -> None:
        self.confirmation = SmartConfirmation()
        self.tmp = Path(tempfile.mkdtemp(prefix="fusion-command-security-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dangerous_commands_denied_with_fingerprint(self) -> None:
        """危险命令及常见绕过包装均 DENY，且携带完整审计字段。"""
        marker = self.tmp / "canary"
        marker.write_text("keep", encoding="utf-8")
        commands = [
            f"rm -rf {marker}",
            f"/bin/rm -rf {marker}",
            f"sudo rm -rf {marker}",
            f"env rm -rf {marker}",
            f"env FOO=1 /bin/rm -rf {marker}",
            "env -S 'rm -rf /tmp/should-never-run'",
            f"bash -c 'rm -rf {marker}'",
            "bash -c 'r\"\"m -rf /tmp/should-never-run'",
            "git branch --delete --force feature",
            "git push origin main",
            "git --git-dir=.git push origin main",
            "git -c protocol.version=2 reset --hard HEAD",
            "git push --force origin main",
            "git -C /tmp/example push --force origin main",
            "git reset --hard origin/main",
            "git clean -fd",
            "git checkout -- .",
            "git checkout -- './'",
            "git checkout -- ':/'",
            "git restore .",
            "git branch -D feature",
            "DROP TABLE users",
            "drop table users",
        ]
        for command in commands:
            with self.subTest(command=command):
                result = self.confirmation.authorize_execution(
                    command, purpose="test", run_id="run-1", task_id="task-1"
                )
                self.assertEqual(result.decision, ConfirmationDecision.DENY)
                self.assertEqual(result.command_sha256, command_fingerprint(command))
                self.assertTrue(result.reason)
                self.assertTrue(result.matched_rule)
                self.assertEqual(result.risk_score, 100)
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_shell_controls_and_unknown_commands_fail_closed(self) -> None:
        """真实控制符和未知 argv 不得因风险分 0 自动执行。"""
        commands = [
            "pytest tests/ && touch marker",
            "pytest tests/; touch marker",
            "pytest tests/ | cat",
            "pytest tests/ > output.txt",
            "pytest tests/ &",
            "pytest tests/ `touch marker`",
            "echo $(touch marker)",
            "touch marker",
            "python script.py",
            "git -C /tmp/status status",
            "pytest 'unterminated",
            "",
        ]
        for command in commands:
            with self.subTest(command=command):
                result = self.confirmation.authorize_execution(command)
                self.assertIn(
                    result.decision,
                    (ConfirmationDecision.ASK, ConfirmationDecision.DENY),
                )
                self.assertNotEqual(result.decision, ConfirmationDecision.AUTO)

    def test_whitelisted_program_with_write_or_exec_args_is_not_auto(self) -> None:
        """程序名合法不等于参数安全：格式化写入和测试插件参数必须 ASK。"""
        commands = [
            "black .",
            "prettier --write .",
            "ruff check --fix .",
            "eslint --fix src",
            "pytest tests/ --pdb",
            "find . -exec touch marker {} +",
            "rg --pre 'sh -c \"touch marker\"' pattern .",
            "git diff --ext-diff",
            "git show --textconv HEAD:README.md",
            "git status --output=/tmp/status.txt",
        ]
        for command in commands:
            with self.subTest(command=command):
                result = self.confirmation.authorize_execution(command)
                self.assertNotEqual(result.decision, ConfirmationDecision.AUTO)
                self.assertIn(
                    result.decision,
                    (ConfirmationDecision.ASK, ConfirmationDecision.DENY),
                )

    def test_quoted_literal_control_character_is_not_shell_operator(self) -> None:
        """单引号中的分号是 pytest -k 参数，不应被误判为命令串联。"""
        result = self.confirmation.authorize_execution(
            "python3 -m pytest tests/test_x.py -k 'a;b'"
        )
        self.assertEqual(result.decision, ConfirmationDecision.AUTO, result.reason)
        self.assertEqual(result.command_sha256, command_fingerprint(
            "python3 -m pytest tests/test_x.py -k 'a;b'"
        ))

    def test_legacy_check_uses_anchored_match_not_search(self) -> None:
        """旧 check() 保留三态，但自定义正则不能从命令中间误命中白名单。"""
        sc = SmartConfirmation(whitelist=[r"pytest"])
        result = sc.check("sudo pytest tests/")
        self.assertNotEqual(result.decision, ConfirmationDecision.AUTO)
        self.assertNotEqual(result.matched_pattern, "pytest")

    def test_safe_runner_blocks_deny_and_ask_before_subprocess(self) -> None:
        """真实执行器在子进程启动前拒绝 DENY/ASK，canary 不变。"""
        marker = self.tmp / "marker.txt"
        marker.write_text("keep", encoding="utf-8")
        denied = SafeCommandRunner().run(
            f"rm -rf {marker}", cwd=self.tmp, purpose="verify", run_id="r1"
        )
        self.assertFalse(denied.started)
        self.assertEqual(denied.confirmation.decision, ConfirmationDecision.DENY)
        self.assertTrue(marker.exists())

        ask_marker = self.tmp / "ask-executed.txt"
        ask_command = (
            f"python3 -c \"from pathlib import Path; "
            f"Path(r'{ask_marker}').write_text('executed')\""
        )
        waiting = SafeCommandRunner().run(
            ask_command, cwd=self.tmp, purpose="verify", run_id="r1", task_id="t1"
        )
        self.assertFalse(waiting.started)
        self.assertTrue(waiting.waiting_for_user)
        self.assertEqual(waiting.confirmation.decision, ConfirmationDecision.ASK)
        self.assertFalse(ask_marker.exists())

    def test_valid_approval_allows_only_same_command_run_task_and_cwd(self) -> None:
        """ASK 可由同 run/task/cwd 和同命令哈希的显式批准恢复；DENY 不可批准。"""
        command = (
            "python3 -c \"from pathlib import Path; "
            "Path('approved.txt').write_text('ok')\""
        )
        fingerprint = command_fingerprint(command)
        approval = {
            "command_sha256": fingerprint,
            "run_id": "r1",
            "task_id": "t1",
            "cwd": str(self.tmp.resolve()),
            "decision": "approved",
            "approved_by": "local-user",
        }
        valid, reason = validate_approval(
            approval, command, run_id="r1", task_id="t1", cwd=self.tmp
        )
        self.assertTrue(valid, reason)
        wrong = dict(approval, task_id="other-task")
        valid, _ = validate_approval(
            wrong, command, run_id="r1", task_id="t1", cwd=self.tmp
        )
        self.assertFalse(valid)

        executed = SafeCommandRunner().run(
            command,
            cwd=self.tmp,
            purpose="verify",
            run_id="r1",
            task_id="t1",
            approval=approval,
        )
        self.assertTrue(executed.started, executed.confirmation.reason)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.assertEqual((self.tmp / "approved.txt").read_text(), "ok")

        deny_approval = dict(approval, command_sha256=command_fingerprint("git push"))
        denied = SafeCommandRunner().run(
            "git push origin main", cwd=self.tmp, approval=deny_approval
        )
        self.assertFalse(denied.started)
        self.assertEqual(denied.confirmation.decision, ConfirmationDecision.DENY)


if __name__ == "__main__":
    unittest.main(verbosity=2)
