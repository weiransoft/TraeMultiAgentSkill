#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立复审 P0/P1/P2 阻断项的任务票据回归测试。"""

import json
import multiprocessing
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from engineering.evidence import EvidenceError, EvidenceStore  # noqa: E402
from task_list_manager import (  # noqa: E402
    TaskListConflictError,
    TaskListManager,
    TaskListSchemaError,
    TaskStatus,
    TaskTransitionError,
)


def _record_test(store, task, attempt_id, *, status="passed", returncode=0, **stats):
    values = {"total": 1, "passed": 1, "failed": 0, "skipped": 0}
    values.update(stats)
    if returncode == 0 and values["failed"] == 0:
        stdout = "Ran %d tests in 0.01s\nOK" % values["total"]
        if values["skipped"]:
            stdout += " (skipped=%d)" % values["skipped"]
    else:
        stdout = (
            "Ran %d tests in 0.01s\nFAILED (failures=%d)"
            % (values["total"], max(1, values["failed"]))
        )
    return store.record_test(
        status,
        task_id=task.task_id,
        attempt_id=attempt_id,
        command=["python3", "-m", "unittest"],
        returncode=returncode,
        stdout=stdout,
        metadata=values,
    )


def _claim(storage, tasklist_id, run_id="run-blocker"):
    manager = TaskListManager(storage)
    claim = manager.claim_next(tasklist_id, run_id=run_id, agent_id="worker")
    if claim is None:
        raise AssertionError("claim returned None")
    return manager, claim


def _hold_flock_until_killed(storage, tasklist_id, ready_path):
    """子进程持有 flock 后等待 SIGKILL，不模拟 PID/陈旧锁。"""

    manager = TaskListManager(storage)
    token = manager._acquire_file_lock(tasklist_id, timeout_sec=5)
    Path(ready_path).write_text(str(os.getpid()), encoding="utf-8")
    try:
        import time

        while True:
            time.sleep(0.2)
    finally:  # pragma: no cover - SIGKILL 不执行 finally，由内核释放
        manager._release_file_lock(tasklist_id, token)


class TaskReviewBlockerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="fusion-task-blockers-")
        self.manager = TaskListManager(self.temp)
        self.tasklist = self.manager.create_tasklist("blockers")
        self.tasklist_id = self.tasklist.tasklist_id
        self.manager.import_items(
            self.tasklist_id,
            [
                {
                    "task_id": "A",
                    "title": "A",
                    "requirement_ids": ["REQ-A"],
                    "created_at": "2026-01-01T00:00:00",
                },
                {
                    "task_id": "B",
                    "title": "B",
                    "requirement_ids": ["REQ-B"],
                    "depends_on": ["A"],
                    "created_at": "2026-01-01T00:00:01",
                },
            ],
        )
        self.run_id = "run-blocker"
        self.store = EvidenceStore(Path(self.temp) / "run-evidence", self.run_id)

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_arbitrary_string_and_forged_record_cannot_complete(self):
        manager, claim = _claim(self.temp, self.tasklist_id, self.run_id)

        with self.assertRaises(TaskTransitionError) as ctx:
            manager.complete_task(
                self.tasklist_id,
                "A",
                lease_token=claim.lease_token,
                attempt_id=claim.attempt_id,
                evidence_refs=["任意字符串"],
                run_id=self.run_id,
            )
        self.assertEqual(ctx.exception.error_code, "invalid_evidence_id")
        self.assertEqual(self._task("A").status, TaskStatus.IN_PROGRESS)

        forged_record = {
            "evidence_id": "ev-000001",
            "run_id": self.run_id,
            "task_id": "A",
            "attempt_id": claim.attempt_id,
            "status": "passed",
            "kind": "test",
            "returncode": 0,
            "metadata": {"total": 1, "passed": 1, "failed": 0},
        }
        # 结构合法的伪造记录可通过 records 预检，但真实 store 中不存在该
        # evidence_id 时，注入 verifier 必须拒绝且不得写 completed。
        with self.assertRaises(EvidenceError):
            manager.complete_task(
                self.tasklist_id,
                "A",
                lease_token=claim.lease_token,
                attempt_id=claim.attempt_id,
                evidence_refs=["ev-000001"],
                evidence_records=[forged_record],
                evidence_verifier=self.store.verify_task_completion,
                run_id=self.run_id,
            )
        self.assertEqual(self._task("A").status, TaskStatus.IN_PROGRESS)

    def test_explicit_real_evidence_records_channel(self):
        manager, claim = _claim(self.temp, self.tasklist_id, self.run_id)
        record = _record_test(self.store, claim.task, claim.attempt_id)
        done = manager.complete_task(
            self.tasklist_id,
            "A",
            lease_token=claim.lease_token,
            attempt_id=claim.attempt_id,
            evidence_refs=[record.evidence_id],
            evidence_records=[record],
            run_id=self.run_id,
        )
        self.assertEqual(done.status, TaskStatus.COMPLETED)

    def test_real_store_verifies_attempt_run_and_test_statistics(self):
        manager, claim = _claim(self.temp, self.tasklist_id, self.run_id)
        record = _record_test(self.store, claim.task, claim.attempt_id)

        # 错误 attempt 的真实记录不能用于当前完成。
        wrong_attempt = _record_test(self.store, claim.task, "old-attempt")
        with self.assertRaises(EvidenceError):
            manager.complete_task(
                self.tasklist_id,
                "A",
                lease_token=claim.lease_token,
                attempt_id=claim.attempt_id,
                evidence_refs=[wrong_attempt.evidence_id],
                run_id=self.run_id,
                evidence_verifier=self.store.verify_task_completion,
            )

        # rc!=0 / total=0 / passed=0 / failed>0 均不能通过。
        bad_records = [
            _record_test(self.store, claim.task, claim.attempt_id, returncode=1),
            _record_test(self.store, claim.task, claim.attempt_id, total=0, passed=0),
            _record_test(self.store, claim.task, claim.attempt_id, failed=1),
        ]
        for bad in bad_records:
            with self.assertRaises(EvidenceError):
                self.store.verify_task_completion(
                    claim.task, [bad.evidence_id], claim.attempt_id, claim.lease_token
                )

        done = manager.complete_task(
            self.tasklist_id,
            "A",
            lease_token=claim.lease_token,
            attempt_id=claim.attempt_id,
            evidence_refs=[record.evidence_id],
            run_id=self.run_id,
            evidence_verifier=self.store.verify_task_completion,
        )
        self.assertEqual(done.status, TaskStatus.COMPLETED)
        self.assertEqual(done.extra["completion_evidence_run_id"], self.run_id)

    def test_dependency_requires_real_record_and_same_run(self):
        manager, claim = _claim(self.temp, self.tasklist_id, self.run_id)
        record = _record_test(self.store, claim.task, claim.attempt_id)
        manager.complete_task(
            self.tasklist_id,
            "A",
            lease_token=claim.lease_token,
            attempt_id=claim.attempt_id,
            evidence_refs=[record.evidence_id],
            run_id=self.run_id,
            evidence_verifier=self.store.verify_task_completion,
        )

        # 无 registry 时格式/run 绑定通过；伪造 ev-ID 不行。
        downstream = manager.claim_next(
            self.tasklist_id,
            run_id=self.run_id,
            agent_id="worker-b",
            evidence_registry=self.store,
        )
        self.assertIsNotNone(downstream)
        manager.release_lease(
            self.tasklist_id, "B", downstream.lease_token, reason="cleanup"
        )

        saved = manager.load_tasklist_checked(self.tasklist_id)
        upstream = next(task for task in saved.tasks if task.task_id == "A")
        upstream.evidence_refs = ["ev-999999"]
        manager.save_tasklist(saved)
        with self.assertRaises(Exception):
            manager.claim_next(
                self.tasklist_id,
                run_id=self.run_id,
                agent_id="worker-c",
                evidence_registry=self.store,
            )

    def test_empty_requirement_blocks_claim_with_explicit_error(self):
        manager = TaskListManager(self.temp)
        manager.import_items(
            self.tasklist_id,
            [
                {
                    "task_id": "NO-REQ",
                    "title": "no requirement mapping",
                    "requirement_ids": [],
                }
            ],
        )
        claim = manager.claim_task(
            self.tasklist_id, "NO-REQ", run_id=self.run_id, agent_id="worker"
        )
        self.assertIsNone(claim)
        task = self._task("NO-REQ")
        self.assertEqual(task.status, TaskStatus.BLOCKED)
        self.assertEqual(task.last_failure_kind, "requirements_missing")
        self.assertIn("requirement_ids", task.last_error)

        # 旧 get_next_task 仍可查询历史无需求任务，但严格 claim 不放行。
        self.assertIsNotNone(manager.get_next_task(self.tasklist_id))

    def test_tasklist_id_path_traversal_rejected_everywhere(self):
        outside = Path(self.temp) / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        for bad_id in ("../../outside", "..\\outside", "/tmp/outside", "a/b", ".."):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(TaskListSchemaError):
                    self.manager.load_tasklist_checked(bad_id)
                with self.assertRaises(TaskListSchemaError):
                    self.manager.transact(bad_id, lambda tasklist: None)
                with self.assertRaises(TaskListSchemaError):
                    self.manager.delete_tasklist(bad_id)
                with self.assertRaises(TaskListSchemaError):
                    self.manager.import_items(bad_id, {"task_id": "X", "title": "X"})
                with self.assertRaises(TaskListSchemaError):
                    self.manager.load_tasklist(bad_id)
        self.assertTrue(outside.exists())

    def test_flock_file_remains_after_transaction_and_process_exit(self):
        lock_path = self.manager._get_lock_path(self.tasklist_id)
        self.manager.transact(self.tasklist_id, lambda tasklist: True)
        self.assertTrue(lock_path.exists())

        context = multiprocessing.get_context("spawn")
        ready = Path(self.temp) / "lock-ready"
        process = context.Process(
            target=_hold_flock_until_killed,
            args=(self.temp, self.tasklist_id, str(ready)),
        )
        process.start()
        try:
            for _ in range(100):
                if ready.exists():
                    break
                process.join(0.05)
            self.assertTrue(ready.exists())
            with self.assertRaises(TaskListConflictError) as ctx:
                self.manager._acquire_file_lock(self.tasklist_id, timeout_sec=0.05)
            self.assertEqual(ctx.exception.error_code, "lock_timeout")

            process.kill()
            process.join(10)
            self.assertNotEqual(process.exitcode, 0)

            # 进程被 SIGKILL 后由内核释放 flock；锁文件仍保留且可直接复用。
            token = self.manager._acquire_file_lock(self.tasklist_id, timeout_sec=2)
            self.manager._release_file_lock(self.tasklist_id, token)
            self.assertTrue(lock_path.exists())
        finally:
            if process.is_alive():
                process.kill()
                process.join(5)

    def _task(self, task_id):
        return next(
            task
            for task in self.manager.load_tasklist_checked(self.tasklist_id).tasks
            if task.task_id == task_id
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
