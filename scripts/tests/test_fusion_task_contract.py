#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Engineering Fusion 任务票据合同测试。

覆盖 TC-FUSION-028~040、080、082 的核心持久化、状态机、依赖和 lease 行为。
并发测试使用真实线程/进程与真实文件锁；只有可控时钟测试替换模块内的
_utc_now，不 mock 文件锁、原子写入或业务完成证据。
"""

import json
import multiprocessing
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import task_list_manager as tlm
from engineering.evidence import EvidenceStore

# 显式导入所有合同符号，避免测试依赖通配符意外漏掉异常类型。
from task_list_manager import (  # noqa: E402
    ClaimResult,
    TaskItem,
    TaskList,
    TaskListConflictError,
    TaskListDependencyError,
    TaskListManager,
    TaskListSchemaError,
    TaskLeaseLostError,
    TaskPriority,
    TaskStatus,
    TaskTransitionError,
)


def _task_dict(task_id, title=None, **overrides):
    data = {
        "task_id": task_id,
        "title": title or task_id,
        "created_at": "2026-01-01T00:00:00",
    }
    data.update(overrides)
    return data


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _complete_legacy_direct(manager, tasklist_id, task_id, hours=None):
    """测试夹具：用旧 API 造历史 completed，不伪造新证据。"""

    manager.update_task_status(tasklist_id, task_id, TaskStatus.COMPLETED)


def _record_passed_test(storage, run_id, task, attempt_id, lease_token="", **metadata):
    """写入真实 EvidenceStore 测试记录，不伪造 evidence 对象。"""

    store = EvidenceStore(Path(storage) / "run-evidence", run_id)
    stats = {"total": 1, "passed": 1, "failed": 0, "skipped": 0}
    stats.update(metadata)
    return store.record_test(
        "passed",
        task_id=task.task_id,
        attempt_id=attempt_id,
        tasklist_id=getattr(task, "tasklist_id", ""),
        command=["python3", "-m", "unittest"],
        returncode=0,
        stdout="Ran %d tests\nOK" % stats["total"],
        summary="real temporary test execution fixture",
        metadata=stats,
        lease_token=lease_token,
    )


def _complete_claimed(
    manager,
    tasklist_id,
    claim,
    refs=None,
    reason="",
    storage=None,
    run_id="run",
    verifier=None,
):
    run_id = getattr(claim.task, "run_id", "") or run_id
    task = claim.task
    store = EvidenceStore(Path(storage or manager.storage_path) / "run-evidence", run_id)
    if refs is None:
        record = _record_passed_test(
            storage or manager.storage_path,
            run_id,
            task,
            claim.attempt_id,
            claim.lease_token,
        )
        refs = [record.evidence_id]
    return manager.complete_task(
        tasklist_id,
        task.task_id,
        lease_token=claim.lease_token,
        attempt_id=claim.attempt_id,
        evidence_refs=refs,
        completion_reason=reason,
        run_id=run_id,
        evidence_verifier=verifier or store.verify_task_completion,
    )


def _claim_worker(storage, tasklist_id, barrier, results, index):
    """真实线程 worker：独立 manager 实例，经 O_EXCL 文件锁竞争。"""

    manager = TaskListManager(storage)
    barrier.wait(timeout=10)
    try:
        claim = manager.claim_next(
            tasklist_id,
            run_id="thread-run",
            agent_id=f"worker-{index}",
            lease_seconds=60,
            timeout_sec=10,
        )
        if claim is None:
            results.append(("none", index, None))
        else:
            results.append(("ok", index, claim.lease_token))
    except Exception as exc:  # pragma: no cover - 失败时保留真实异常到断言
        results.append(("error", index, f"{type(exc).__name__}: {exc}"))


def _process_claim_worker(storage, tasklist_id, start_event, queue, index):
    """真实进程 worker：不共享 manager、RLock 或内存状态。"""

    try:
        start_event.wait(10)
        manager = TaskListManager(storage)
        claim = manager.claim_next(
            tasklist_id,
            run_id="process-run",
            agent_id=f"proc-{index}",
            lease_seconds=60,
            timeout_sec=15,
        )
        queue.put(("ok" if claim else "none", index, claim.lease_token if claim else ""))
    except Exception as exc:  # pragma: no cover
        queue.put(("error", index, f"{type(exc).__name__}: {exc}"))


def _process_complete_worker(storage, tasklist_id, task_id, start_event, queue, index):
    try:
        start_event.wait(10)
        manager = TaskListManager(storage)
        claim = manager.claim_task(
            tasklist_id,
            task_id,
            run_id="complete-run",
            agent_id=f"completer-{index}",
            lease_seconds=60,
            timeout_sec=15,
        )
        if claim is None or claim.task.task_id != task_id:
            queue.put(("error", index, f"wrong claim: {claim}"))
            return
        run_id = "complete-run"
        record = _record_passed_test(
            storage, run_id, claim.task, claim.attempt_id, claim.lease_token
        )
        store = EvidenceStore(Path(storage) / "run-evidence", run_id)
        manager.complete_task(
            tasklist_id,
            task_id,
            lease_token=claim.lease_token,
            attempt_id=claim.attempt_id,
            evidence_refs=[record.evidence_id],
            run_id=run_id,
            evidence_verifier=store.verify_task_completion,
            timeout_sec=15,
        )
        queue.put(("ok", index, task_id))
    except Exception as exc:  # pragma: no cover
        queue.put(("error", index, f"{type(exc).__name__}: {exc}"))


def _process_revision_worker(storage, tasklist_id, start_event, queue, index):
    try:
        start_event.wait(10)
        manager = TaskListManager(storage)

        def mutate(tasklist):
            tasklist.metadata[f"worker_{index}"] = {"uuid": str(uuid.uuid4())}
            # 放大并发窗口，但不修改锁或文件写入机制。
            time.sleep(0.03)

        manager.transact(tasklist_id, mutate, timeout_sec=15)
        queue.put(("ok", index))
    except Exception as exc:  # pragma: no cover
        queue.put(("error", index, f"{type(exc).__name__}: {exc}"))


class FusionTaskContractTestBase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="fusion-task-contract-")
        self.manager = TaskListManager(self.temp_dir)
        self.tasklist = self.manager.create_tasklist("合同测试")
        self.tasklist_id = self.tasklist.tasklist_id
        self.path = self.manager._get_tasklist_path(self.tasklist_id)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def add_task(self, task_id=None, **kwargs):
        task_id = task_id or f"task_{uuid.uuid4().hex[:8]}"
        kwargs.setdefault("requirement_ids", ["REQ-TEST"])
        raw = _task_dict(task_id, **kwargs)
        # 直接通过 import_items 可固定 task_id、sequence 和 created_at。
        result = self.manager.import_items(self.tasklist_id, [raw])
        return result[0]

    def reload(self):
        return self.manager.load_tasklist_checked(self.tasklist_id)

    def task(self, task_id):
        return next(task for task in self.reload().tasks if task.task_id == task_id)


class SchemaMigrationTests(FusionTaskContractTestBase):
    def test_v1_minimal_item_migrates_and_unknown_fields_survive(self):
        old = {
            "tasklist_id": self.tasklist_id,
            "name": "旧清单",
            "created_at": "2025-01-01T00:00:00",
            "custom_list_field": {"keep": True},
            "tasks": [
                {
                    "task_id": "old-A",
                    "title": "旧任务",
                    "created_at": "2025-01-01T00:00:00",
                    "custom_item_field": ["保留"],
                    "depends_on": None,
                    "tags": None,
                }
            ],
        }
        _write_json(self.path, old)

        loaded = self.manager.load_tasklist_checked(self.tasklist_id)
        item = loaded.tasks[0]
        self.assertEqual(loaded.schema_version, 2)
        self.assertEqual(loaded.revision, 0)
        self.assertEqual(item.schema_version, 2)
        self.assertEqual(item.sequence, 0)
        self.assertEqual(item.depends_on, [])
        self.assertEqual(item.blocked_by, [])
        self.assertEqual(item.attempts, 0)
        self.assertEqual(item.max_attempts, 3)
        self.assertEqual(item.evidence_refs, [])
        self.assertEqual(item.extra["unknown_fields"]["custom_item_field"], ["保留"])
        self.assertTrue(loaded.metadata["unknown_fields"]["custom_list_field"]["keep"])
        self.assertEqual(loaded.metadata["migrated_from_schema_version"], 1)

        # 首次事务写回生成 .v1.bak，未知字段回到 JSON 顶层。
        self.manager.transact(self.tasklist_id, lambda current: None)
        saved = _read_json(self.path)
        self.assertEqual(saved["schema_version"], 2)
        self.assertEqual(saved["custom_list_field"], {"keep": True})
        self.assertEqual(saved["tasks"][0]["custom_item_field"], ["保留"])
        self.assertTrue(Path(str(self.path) + ".v1.bak").exists())

        first_saved = _read_json(self.path)
        self.manager.transact(self.tasklist_id, lambda current: None)
        second_saved = _read_json(self.path)
        # 空事务只增加 list revision/updated_at，不重复累计工时或迁移来源。
        self.assertEqual(second_saved["completed_hours"], first_saved["completed_hours"])
        self.assertEqual(
            second_saved["tasks"][0]["sequence"], first_saved["tasks"][0]["sequence"]
        )
        self.assertEqual(second_saved["metadata"]["migrated_from_schema_version"], 1)

    def test_legacy_containers_and_status_priority_aliases(self):
        single = TaskList.from_dict(_task_dict("single", status="doing", priority="HIGH"))
        self.assertEqual(single.tasks[0].status, TaskStatus.IN_PROGRESS)
        self.assertEqual(single.tasks[0].priority, TaskPriority.HIGH)

        array = TaskList.from_dict(
            [
                _task_dict("a", status="todo", priority="2"),
                _task_dict("b", status="done", priority=2),
                _task_dict("c", status="in-progress", priority="critical"),
            ]
        )
        self.assertEqual([task.sequence for task in array.tasks], [0, 1, 2])
        self.assertEqual(array.tasks[0].status, TaskStatus.PENDING)
        self.assertEqual(array.tasks[1].status, TaskStatus.COMPLETED)
        self.assertEqual(array.tasks[2].status, TaskStatus.IN_PROGRESS)
        self.assertTrue(all(task.priority == TaskPriority.HIGH for task in array.tasks[:2]))

        for status in ("failed", "needs_info", "waiting_for_user"):
            parsed = TaskList.from_dict(
                {"schema_version": 2, "tasks": [_task_dict("new", status=status)]}
            )
            self.assertEqual(parsed.tasks[0].status.value, status)

        with self.assertRaises(TaskListSchemaError) as ctx:
            TaskList.from_dict([_task_dict("bad", status="mystery")])
        self.assertIn("bad", str(ctx.exception))
        with self.assertRaises(TaskListSchemaError):
            TaskList.from_dict([_task_dict("bad", priority=99)])

    def test_unknown_high_version_and_mixed_item_version_fail_closed(self):
        high = _read_json(self.path)
        high["schema_version"] = 99
        _write_json(self.path, high)
        original = self.path.read_bytes()
        with self.assertRaises(TaskListSchemaError):
            self.manager.load_tasklist_checked(self.tasklist_id)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIsNone(self.manager.load_tasklist(self.tasklist_id))

        mixed = _read_json(self.path)
        mixed["schema_version"] = 2
        mixed["tasks"] = [_task_dict("a", schema_version=1)]
        _write_json(self.path, mixed)
        with self.assertRaises(TaskListSchemaError):
            self.manager.load_tasklist_checked(self.tasklist_id)

    def test_duplicate_ids_and_bad_types_do_not_drop_tasks(self):
        duplicate = [_task_dict("same"), _task_dict("same")]
        with self.assertRaises(TaskListDependencyError) as ctx:
            TaskList.from_dict(duplicate)
        self.assertEqual(ctx.exception.duplicate_ids, ["same"])

        with self.assertRaises(TaskListSchemaError):
            TaskList.from_dict([_task_dict("a", depends_on="not-a-list")])
        with self.assertRaises(TaskListSchemaError):
            TaskList.from_dict([_task_dict("")])

    def test_corrupt_json_keeps_original_bytes(self):
        self.path.write_text("{not valid json", encoding="utf-8")
        original = self.path.read_bytes()
        with self.assertRaises(TaskListSchemaError):
            self.manager.load_tasklist_checked(self.tasklist_id)
        self.assertEqual(self.path.read_bytes(), original)


class TransactionConcurrencyTests(FusionTaskContractTestBase):
    def test_revision_cas_conflict_does_not_mutate_disk(self):
        before = self.reload()
        with self.assertRaises(TaskListConflictError) as ctx:
            self.manager.transact(
                self.tasklist_id,
                lambda current: current.metadata.update(must_not_write=True),
                expected_revision=before.revision + 100,
            )
        self.assertEqual(ctx.exception.error_code, "revision_conflict")
        after = self.reload()
        self.assertNotIn("must_not_write", after.metadata)
        self.assertEqual(after.revision, before.revision)

    def test_atomic_replace_failure_leaves_old_json_and_releases_lock(self):
        self.add_task("A")
        before_bytes = self.path.read_bytes()
        before_revision = self.reload().revision

        real_replace = os.replace
        calls = {"count": 0}

        def failing_replace(source, destination):
            calls["count"] += 1
            raise OSError("injected rename failure")

        with mock.patch.object(tlm.os, "replace", side_effect=failing_replace):
            with self.assertRaises(OSError):
                self.manager.transact(
                    self.tasklist_id,
                    lambda current: current.metadata.update(partial=True),
                )

        self.assertEqual(calls["count"], 1)
        self.assertEqual(self.path.read_bytes(), before_bytes)
        self.assertTrue(self.manager._get_lock_path(self.tasklist_id).exists())
        leftovers = list(self.path.parent.glob(f".{self.path.stem}.*.tmp"))
        self.assertEqual(leftovers, [])

        # 锁已释放且内存状态可继续事务；失败事务没有增加 revision。
        def mutate(current):
            current.metadata["recovered"] = True
            return True

        result = self.manager.transact(self.tasklist_id, mutate)
        self.assertTrue(result)
        after = self.reload()
        self.assertEqual(after.revision, before_revision + 1)
        self.assertTrue(after.metadata["recovered"])

    def test_threads_claim_same_task_exactly_once(self):
        self.add_task("A", max_attempts=3)
        worker_count = 16
        barrier = threading.Barrier(worker_count)
        results = []
        threads = [
            threading.Thread(
                target=_claim_worker,
                args=(self.temp_dir, self.tasklist_id, barrier, results, index),
            )
            for index in range(worker_count)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
            self.assertFalse(thread.is_alive())

        self.assertEqual(len(results), worker_count, results)
        successes = [item for item in results if item[0] == "ok"]
        errors = [item for item in results if item[0] == "error"]
        self.assertEqual(errors, [])
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(len({item[2] for item in successes}), 1)
        task = self.task("A")
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertEqual(task.attempts, 1)
        self.assertEqual(task.claim_token, successes[0][2])

    def test_processes_claim_same_task_exactly_once(self):
        self.add_task("A")
        context = multiprocessing.get_context("spawn")
        start_event = context.Event()
        queue = context.Queue()
        processes = [
            context.Process(
                target=_process_claim_worker,
                args=(self.temp_dir, self.tasklist_id, start_event, queue, index),
            )
            for index in range(4)
        ]
        for process in processes:
            process.start()
        start_event.set()
        for process in processes:
            process.join(30)
            self.assertEqual(process.exitcode, 0)

        results = [queue.get(timeout=2) for _ in processes]
        self.assertEqual([item for item in results if item[0] == "error"], [])
        successes = [item for item in results if item[0] == "ok"]
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(self.task("A").attempts, 1)

    def test_processes_do_not_lose_metadata_updates(self):
        context = multiprocessing.get_context("spawn")
        start_event = context.Event()
        queue = context.Queue()
        count = 4
        processes = [
            context.Process(
                target=_process_revision_worker,
                args=(self.temp_dir, self.tasklist_id, start_event, queue, index),
            )
            for index in range(count)
        ]
        for process in processes:
            process.start()
        start_event.set()
        for process in processes:
            process.join(30)
            self.assertEqual(process.exitcode, 0)
        results = [queue.get(timeout=2) for _ in processes]
        self.assertTrue(all(item[0] == "ok" for item in results), results)

        saved = _read_json(self.path)
        for index in range(count):
            self.assertIn(f"worker_{index}", saved["metadata"])
        self.assertEqual(saved["revision"], count)
        self.assertTrue(self.manager._get_lock_path(self.tasklist_id).exists())

    def test_processes_completing_different_tasks_do_not_lost_update(self):
        self.add_task("A", estimated_hours=1)
        self.add_task("B", estimated_hours=2)
        context = multiprocessing.get_context("spawn")
        start_event = context.Event()
        queue = context.Queue()
        processes = [
            context.Process(
                target=_process_complete_worker,
                args=(self.temp_dir, self.tasklist_id, task_id, start_event, queue, index),
            )
            for index, task_id in enumerate(("A", "B"))
        ]
        for process in processes:
            process.start()
        start_event.set()
        for process in processes:
            process.join(30)
            self.assertEqual(process.exitcode, 0)
        results = [queue.get(timeout=2) for _ in processes]
        self.assertTrue(all(item[0] == "ok" for item in results), results)

        saved = self.reload()
        self.assertEqual(
            {task.task_id: task.status for task in saved.tasks},
            {"A": TaskStatus.COMPLETED, "B": TaskStatus.COMPLETED},
        )
        for task in saved.tasks:
            self.assertTrue(task.evidence_refs)
            self.assertIsNotNone(task.completed_at)
            self.assertEqual(task.attempts, 1)
        self.assertAlmostEqual(saved.completed_hours, 3.0)

    def test_lock_timeout_keeps_live_owner_lock(self):
        lock_path = self.manager._get_lock_path(self.tasklist_id)
        owner_token = self.manager._acquire_file_lock(self.tasklist_id, timeout_sec=1)
        try:
            with self.assertRaises(TaskListConflictError) as ctx:
                self.manager._acquire_file_lock(self.tasklist_id, timeout_sec=0.05)
            self.assertEqual(ctx.exception.error_code, "lock_timeout")
            self.assertTrue(lock_path.exists())
            self.assertEqual(_read_json(lock_path)["token"], owner_token)
        finally:
            self.manager._release_file_lock(self.tasklist_id, owner_token)
        self.assertTrue(lock_path.exists())

    def test_release_lock_rejects_unknown_token_and_keeps_file(self):
        lock_path = self.manager._get_lock_path(self.tasklist_id)
        with self.assertRaises(TaskListConflictError):
            self.manager._release_file_lock(self.tasklist_id, "not-held-by-this-instance")
        self.assertTrue(lock_path.exists())

    def test_old_or_corrupt_lock_content_is_not_renamed_or_deleted(self):
        lock_path = self.manager._get_lock_path(self.tasklist_id)
        lock_path.write_text("{broken old lock", encoding="utf-8")
        old_timestamp = time.time() - 3600
        os.utime(lock_path, (old_timestamp, old_timestamp))

        token = self.manager._acquire_file_lock(self.tasklist_id, timeout_sec=0)
        try:
            self.assertTrue(lock_path.exists())
            self.assertFalse(
                list(lock_path.parent.glob(lock_path.name + ".quarantine.*"))
            )
            self.assertEqual(_read_json(lock_path)["token"], token)
        finally:
            self.manager._release_file_lock(self.tasklist_id, token)
        self.assertTrue(lock_path.exists())


def socket_hostname():
    import socket

    return socket.gethostname()


class LeaseTests(FusionTaskContractTestBase):
    def claim_one(self, task_id="A", lease_seconds=1800):
        self.add_task(task_id)
        claim = self.manager.claim_next(
            self.tasklist_id, "run", "worker", lease_seconds=lease_seconds
        )
        self.assertIsInstance(claim, ClaimResult)
        return claim

    def test_renew_expiry_reclaim_and_old_token_rejected(self):
        clock = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
        with mock.patch.object(tlm, "_utc_now", side_effect=lambda: clock[0]):
            claim = self.claim_one(lease_seconds=30)
            original_expiry = self.task("A").leased_until

            clock[0] += timedelta(seconds=10)
            renewed = self.manager.renew_lease(
                self.tasklist_id,
                "A",
                claim.lease_token,
                attempt_id=claim.attempt_id,
                lease_seconds=30,
            )
            self.assertGreater(renewed.leased_until, original_expiry)

            # 未过期不能被其他 worker 抢占。
            self.assertIsNone(
                self.manager.claim_next(self.tasklist_id, "run-2", "worker-b")
            )

            clock[0] += timedelta(seconds=100)
            reclaimed = self.manager.claim_next(
                self.tasklist_id, "run-2", "worker-b", lease_seconds=60
            )
            self.assertIsNotNone(reclaimed)
            self.assertNotEqual(reclaimed.lease_token, claim.lease_token)
            self.assertNotEqual(reclaimed.attempt_id, claim.attempt_id)
            self.assertEqual(reclaimed.task.attempts, 2)

            for operation in (
                lambda: self.manager.renew_lease(
                    self.tasklist_id, "A", claim.lease_token
                ),
                lambda: self.manager.complete_task(
                    self.tasklist_id,
                    "A",
                    lease_token=claim.lease_token,
                    evidence_refs=["old.json"],
                ),
                lambda: self.manager.release_lease(
                    self.tasklist_id, "A", claim.lease_token
                ),
                lambda: self.manager.update_task_status(
                    self.tasklist_id, "A", TaskStatus.FAILED
                ),
            ):
                with self.assertRaises(TaskLeaseLostError):
                    operation()

            done = _complete_claimed(self.manager, self.tasklist_id, reclaimed)
            self.assertEqual(done.status, TaskStatus.COMPLETED)
            events = done.extra["lease_events"]
            self.assertIn("lease_expired", [event["event"] for event in events])
            self.assertEqual(
                [event["event"] for event in events].count("lease_claimed"), 2
            )

    def test_release_requeue_invalidates_token_and_exhaustion_fails(self):
        claim = self.claim_one()
        pending = self.manager.release_lease(
            self.tasklist_id, "A", claim.lease_token, reason="retryable"
        )
        self.assertEqual(pending.status, TaskStatus.PENDING)
        with self.assertRaises(TaskLeaseLostError):
            self.manager.complete_task(
                self.tasklist_id, "A", claim.lease_token, evidence_refs=["x"]
            )

        second = self.manager.claim_next(
            self.tasklist_id, "run", "worker", max_attempts=1
        )
        # 第一次 claim 已使 attempts=1；更严格上限不能被第二次领取绕过。
        self.assertIsNone(second)
        failed = self.task("A")
        self.assertEqual(failed.status, TaskStatus.FAILED)
        self.assertEqual(failed.last_failure_kind, "attempts_exhausted")
        with self.assertRaises(TaskTransitionError):
            self.manager.transition_task(
                self.tasklist_id, "A", TaskStatus.CANCELLED
            )

    def test_complete_idempotent_only_with_valid_token_and_revision(self):
        claim = self.claim_one()
        first = _complete_claimed(self.manager, self.tasklist_id, claim)
        hours = self.reload().completed_hours
        second_record = _record_passed_test(
            self.temp_dir, "run", claim.task, claim.attempt_id, claim.lease_token
        )
        store = EvidenceStore(Path(self.temp_dir) / "run-evidence", "run")
        second = self.manager.complete_task(
            self.tasklist_id,
            "A",
            lease_token=claim.lease_token,
            attempt_id=claim.attempt_id,
            evidence_refs=[second_record.evidence_id],
            run_id="run",
            evidence_verifier=store.verify_task_completion,
        )
        self.assertEqual(second.status, TaskStatus.COMPLETED)
        self.assertEqual(self.reload().completed_hours, hours)
        self.assertIn(second_record.evidence_id, second.evidence_refs)

        with self.assertRaises(TaskListConflictError):
            self.manager.complete_task(
                self.tasklist_id,
                "A",
                lease_token=claim.lease_token,
                expected_revision=0,
                evidence_refs=[second_record.evidence_id],
                evidence_verifier=store.verify_task_completion,
            )


class StateMachineAndEvidenceTests(FusionTaskContractTestBase):
    def test_legal_and_illegal_transitions_leave_disk_unchanged(self):
        self.add_task("A", estimated_hours=2)
        self.manager.transition_task(self.tasklist_id, "A", TaskStatus.IN_PROGRESS)
        in_progress = self.task("A")
        started_at = in_progress.started_at

        record = _record_passed_test(
            self.temp_dir, "run", in_progress, in_progress.attempt_id
        )
        store = EvidenceStore(Path(self.temp_dir) / "run-evidence", "run")
        completed = self.manager.complete_task(
            self.tasklist_id,
            "A",
            evidence_refs=[record.evidence_id],
            run_id="run",
            evidence_verifier=store.verify_task_completion,
        )
        self.assertEqual(completed.started_at, started_at)
        completed_at = completed.completed_at
        before = self.path.read_bytes()
        with self.assertRaises(TaskTransitionError) as ctx:
            self.manager.transition_task(
                self.tasklist_id, "A", TaskStatus.IN_PROGRESS
            )
        self.assertIn("from=completed", str(ctx.exception))
        self.assertIn("to=in_progress", str(ctx.exception))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.task("A").completed_at, completed_at)

        self.add_task("B")
        with self.assertRaises(TaskTransitionError):
            self.manager.transition_task(
                self.tasklist_id, "B", TaskStatus.COMPLETED, evidence_refs=["x"]
            )
        with self.assertRaises(TaskListSchemaError):
            self.manager.transition_task(self.tasklist_id, "B", "invalid")

    def test_blocked_and_waiting_require_reasons_and_answers(self):
        self.add_task("A")
        self.manager.transition_task(self.tasklist_id, "A", TaskStatus.IN_PROGRESS)
        with self.assertRaises(TaskTransitionError):
            self.manager.transition_task(self.tasklist_id, "A", TaskStatus.BLOCKED)
        blocked = self.manager.transition_task(
            self.tasklist_id,
            "A",
            TaskStatus.BLOCKED,
            last_failure_kind="test",
            last_error="real tests failed",
        )
        self.assertEqual(blocked.last_failure_kind, "test")
        self.assertEqual(blocked.last_error, "real tests failed")

        self.add_task("B")
        self.manager.transition_task(self.tasklist_id, "B", TaskStatus.IN_PROGRESS)
        with self.assertRaises(TaskTransitionError):
            self.manager.transition_task(
                self.tasklist_id, "B", TaskStatus.NEEDS_INFO
            )
        needs_info = self.manager.transition_task(
            self.tasklist_id,
            "B",
            TaskStatus.NEEDS_INFO,
            question="缺少验收标准",
        )
        self.assertTrue(needs_info.needs_info[0]["question"])
        with self.assertRaises(TaskTransitionError):
            self.manager.transition_task(
                self.tasklist_id, "B", TaskStatus.PENDING
            )
        answered = self.manager.transition_task(
            self.tasklist_id,
            "B",
            TaskStatus.PENDING,
            answer="验收标准已补充",
        )
        self.assertTrue(answered.needs_info[0]["answer"])

        self.add_task("C")
        self.manager.transition_task(self.tasklist_id, "C", TaskStatus.IN_PROGRESS)
        self.manager.transition_task(
            self.tasklist_id,
            "C",
            TaskStatus.WAITING_FOR_USER,
            approval_request="允许执行精确路径提交",
        )
        with self.assertRaises(TaskTransitionError):
            self.manager.transition_task(
                self.tasklist_id, "C", TaskStatus.IN_PROGRESS
            )
        resumed = self.manager.transition_task(
            self.tasklist_id,
            "C",
            TaskStatus.IN_PROGRESS,
            approved=True,
            approval_ref="approval/user-1.json",
        )
        self.assertEqual(resumed.status, TaskStatus.IN_PROGRESS)
        self.assertTrue(resumed.extra["user_approvals"])

    def test_completion_requires_real_reference_or_explicit_user_approved_na(self):
        self.add_task("A")
        self.manager.transition_task(self.tasklist_id, "A", TaskStatus.IN_PROGRESS)
        with self.assertRaises(TaskTransitionError) as ctx:
            self.manager.complete_task(
                self.tasklist_id, "A", completion_reason="测试通过"
            )
        self.assertEqual(ctx.exception.error_code, "completion_evidence_required")

        with self.assertRaises(TaskTransitionError):
            self.manager.complete_task(
                self.tasklist_id,
                "A",
                completion_reason="N/A",
            )
        with self.assertRaises(TaskTransitionError):
            self.manager.complete_task(
                self.tasklist_id,
                "A",
                completion_reason="用户未批准 N/A，不能跳过测试",
            )

        store = EvidenceStore(Path(self.temp_dir) / "run-evidence", "run")
        approval = store.record_review(
            "spec",
            output="用户批准无 UI 任务的 N/A",
            status="passed",
            task_id="A",
            attempt_id="",
            summary="explicit user approved N/A",
            metadata={
                "user_approved": True,
                "approval_ref": "approval/ui-na.json",
            },
        )
        done = self.manager.complete_task(
            self.tasklist_id,
            "A",
            evidence_refs=[approval.evidence_id],
            run_id="run",
            completion_reason="文档阶段无 UI；用户已明确批准 N/A，批准记录 approvals/ui.json",
            evidence_verifier=store.verify_task_completion,
        )
        self.assertEqual(done.status, TaskStatus.COMPLETED)

    def test_legacy_direct_completion_does_not_unlock_strict_claim(self):
        self.add_task("A")
        self.add_task("B", depends_on=["A"])
        _complete_legacy_direct(self.manager, self.tasklist_id, "A")

        # 旧 get_ready 为兼容历史数据仍放行。
        self.assertEqual(
            [task.task_id for task in self.manager.get_ready_tasks(self.tasklist_id)],
            ["B"],
        )
        snapshot = self.manager.frontier_snapshot(self.tasklist_id)
        self.assertIn("B", [task.task_id for task in snapshot["blocked"]])
        self.assertIn("B", [task.task_id for task in snapshot["evidence_unverified"]])

        with self.assertRaises(TaskListDependencyError) as ctx:
            self.manager.claim_next(self.tasklist_id, "run", "worker")
        self.assertTrue(ctx.exception.requires_evidence)
        self.assertIn("B", str(ctx.exception))

        # 追加真实 ev-ID 后，还必须有严格完成绑定/registry 记录才解锁。
        retro = _record_passed_test(
            self.temp_dir, "run", self.task("A"), self.task("A").attempt_id or "retro"
        )
        with self.assertRaises(TaskTransitionError):
            self.manager.append_evidence_refs(
                self.tasklist_id, "A", ["evidence/retroactive-approval.json"]
            )
        self.manager.append_evidence_refs(self.tasklist_id, "A", [retro.evidence_id])
        with self.assertRaises(TaskListDependencyError):
            self.manager.claim_next(self.tasklist_id, "run", "worker")
        # 严格完成 API 可对历史 completed 做一次显式证据追认并写入 run 绑定。
        store = EvidenceStore(Path(self.temp_dir) / "run-evidence", "run")
        self.manager.complete_task(
            self.tasklist_id,
            "A",
            evidence_refs=[retro.evidence_id],
            run_id="run",
            evidence_verifier=store.verify_task_completion,
        )
        claim = self.manager.claim_next(self.tasklist_id, "run", "worker")
        self.assertEqual(claim.task.task_id, "B")


class DependencyFrontierImportTests(FusionTaskContractTestBase):
    def test_union_dependencies_missing_self_and_cycles(self):
        self.add_task("A")
        self.add_task("B", depends_on=["A"], blocked_by=["A"])
        _complete_legacy_direct(self.manager, self.tasklist_id, "A")
        loaded = self.reload()
        by_id = {task.task_id: task for task in loaded.tasks}
        self.assertTrue(by_id["B"].is_ready(by_id))

        before_bad_import = self.path.read_bytes()
        with self.assertRaises(TaskListDependencyError) as import_ctx:
            self.add_task("C", blocked_by=["missing"])
        self.assertIn("missing", import_ctx.exception.missing_ids)
        self.assertEqual(self.path.read_bytes(), before_bad_import)

        # 外部直接写入的坏依赖可被加载，但必须在 claim 前显式失败。
        bad_data = json.loads(before_bad_import)
        bad_data["tasks"].append(_task_dict("C", blocked_by=["missing"]))
        _write_json(self.path, bad_data)
        with self.assertRaises(TaskListDependencyError) as ctx:
            self.manager.claim_next(self.tasklist_id)
        self.assertIn("missing", ctx.exception.missing_ids)

        # 移除坏依赖后分别验证自依赖与环；使用新清单避免交叉污染。
        for edges, expected_path in (
            ({"A": ["A"]}, ["A", "A"]),
            ({"A": ["B"], "B": ["A"]}, None),
            ({"A": ["B"], "B": ["C"], "C": ["A"]}, None),
        ):
            tasks = [_task_dict(task_id, depends_on=deps) for task_id, deps in edges.items()]
            with self.assertRaises(TaskListDependencyError) as cycle_ctx:
                TaskList.from_dict(tasks).validate_dependencies()
            if expected_path:
                self.assertEqual(cycle_ctx.exception.path, expected_path)
            else:
                self.assertGreaterEqual(len(cycle_ctx.exception.path), 3)
                self.assertEqual(
                    cycle_ctx.exception.path[0], cycle_ctx.exception.path[-1]
                )
                self.assertIn(" -> ", str(cycle_ctx.exception))

    def test_frontier_order_agent_filter_and_cancelled_upstream(self):
        self.add_task(
            "critical", priority=TaskPriority.CRITICAL, sequence=2, created_at="2026-01-03"
        )
        self.add_task(
            "same-a", priority=TaskPriority.HIGH, sequence=1, created_at="2026-01-02"
        )
        self.add_task(
            "same-b", priority=TaskPriority.HIGH, sequence=1, created_at="2026-01-02"
        )
        self.add_task("dev", priority=TaskPriority.LOW, assigned_agent="dev-1")

        ready = self.manager.get_ready_tasks(self.tasklist_id)
        self.assertEqual(
            [task.task_id for task in ready],
            ["critical", "same-a", "same-b", "dev"],
        )
        self.assertEqual(
            self.manager.get_next_task(self.tasklist_id, agent_id="dev-1").task_id,
            "dev",
        )

        snapshot = self.manager.frontier_snapshot(self.tasklist_id)
        self.assertEqual(len(snapshot["ready"]), 4)
        self.assertEqual(snapshot["counts"]["ready"], 4)

        # 取消上游后，下游在 claim 事务中传播为 blocked，而不是被静默放行。
        self.add_task("upstream")
        self.add_task("downstream", depends_on=["upstream"])
        self.manager.transition_task(
            self.tasklist_id, "upstream", TaskStatus.CANCELLED
        )
        self.manager.claim_next(self.tasklist_id)
        downstream = self.task("downstream")
        self.assertEqual(downstream.status, TaskStatus.BLOCKED)
        self.assertEqual(downstream.last_failure_kind, "dependency_cancelled")
        snapshot = self.manager.frontier_snapshot(self.tasklist_id)
        self.assertIn("downstream", [task.task_id for task in snapshot["blocked"]])

    def test_frontier_separates_waiting_in_progress_and_expired(self):
        self.add_task("A")
        claim = self.manager.claim_next(self.tasklist_id, "run", "worker")
        snapshot = self.manager.frontier_snapshot(self.tasklist_id)
        self.assertEqual([task.task_id for task in snapshot["in_progress"]], ["A"])
        self.assertEqual(snapshot["expired_leases"], [])

        clock = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
        with mock.patch.object(tlm, "_utc_now", side_effect=lambda: clock[0]):
            self.manager.renew_lease(
                self.tasklist_id, "A", claim.lease_token, lease_seconds=1
            )
            clock[0] += timedelta(seconds=5)
            snapshot = self.manager.frontier_snapshot(self.tasklist_id)
            self.assertEqual([task.task_id for task in snapshot["expired_leases"]], ["A"])
            recovered = self.manager.recover_expired_leases(self.tasklist_id)
            self.assertEqual(len(recovered), 1)
            self.assertEqual(self.task("A").status, TaskStatus.PENDING)

        self.add_task("B")
        self.manager.transition_task(self.tasklist_id, "B", TaskStatus.IN_PROGRESS)
        self.manager.transition_task(
            self.tasklist_id, "B", TaskStatus.NEEDS_INFO, question="待补充"
        )
        snapshot = self.manager.frontier_snapshot(self.tasklist_id)
        self.assertIn("B", [task.task_id for task in snapshot["needs_info"]])
        self.assertEqual(snapshot["waiting"][0].task_id, "B")

    def test_import_dict_list_taskitem_and_source_file_untouched(self):
        source_dir = Path(self.temp_dir) / "source"
        source_path = source_dir / "tasks.json"
        source_data = {
            "schema_version": 1,
            "name": "来源清单",
            "tasks": [
                _task_dict("import-a", title="A"),
                _task_dict("import-b", title="B", blocked_by=["import-a"]),
            ],
        }
        _write_json(source_path, source_data)
        original_bytes = source_path.read_bytes()

        imported = self.manager.import_items(
            self.tasklist_id, source_tasklist_file=str(source_path)
        )
        self.assertEqual(len(imported), 2)
        self.assertEqual(source_path.read_bytes(), original_bytes)
        metadata = self.reload().metadata
        self.assertEqual(metadata["source_tasklist_file"], str(source_path))
        self.assertRegex(metadata["source_sha256"], r"^[0-9a-f]{64}$")

        item = TaskItem(task_id="import-c", title="C", depends_on=["import-b"])
        self.manager.import_items(self.tasklist_id, item)
        self.manager.import_items(
            self.tasklist_id,
            {"task_id": "import-d", "title": "D", "depends_on": ["import-c"]},
        )
        self.manager.import_items(
            self.tasklist_id,
            {
                "task_id": "import-failed",
                "title": "Failed",
                "status": "failed",
                "last_failure_kind": "test",
                "last_error": "failed",
            },
        )
        self.assertEqual(self.task("import-failed").status, TaskStatus.FAILED)
        self.manager.validate_dependencies(self.tasklist_id)
        self.assertEqual(
            self.task("import-c").depends_on,
            self.task("import-c").blocked_by,
        )

        before = self.path.read_bytes()
        with self.assertRaises(TaskListDependencyError):
            self.manager.import_items(
                self.tasklist_id, [_task_dict("import-a", title="重复")]
            )
        self.assertEqual(self.path.read_bytes(), before)

        # 独立来源导入自动创建目标清单，不要求调用方预先知道新 ID。
        standalone = self.manager.import_items([_task_dict("solo", title="Solo")])
        self.assertTrue(standalone.tasklist_id.startswith("tl_import_"))
        self.assertEqual(
            self.manager.load_tasklist_checked(standalone.tasklist_id).tasks[0].task_id,
            "solo",
        )


if __name__ == "__main__":
    # 多进程 spawn 需要可导入的测试主模块；unittest 正常发现时同样成立。
    unittest.main(verbosity=2)
