#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""EvidenceStore HMAC 与测试输出原文复核的对抗性回归测试。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from engineering.contracts import EvidenceRecord  # noqa: E402
from engineering.evidence import (  # noqa: E402
    EvidenceCorruptionError,
    EvidenceError,
    EvidenceStore,
)


class _Task:
    def __init__(self, task_id="task-1", attempt_id="att-1"):
        self.task_id = task_id
        self.attempt_id = attempt_id
        self.completion_reason = ""


class EvidenceIntegrityTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="fusion-evidence-integrity-"))
        self.run_dir = self.temp / "run"
        self.store = EvidenceStore(self.run_dir, "run-integrity")
        self.task = _Task()

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def _record(self, stdout="Ran 1 test in 0.01s\nOK", stats=None, **kwargs):
        metadata = {"total": 1, "passed": 1, "failed": 0, "skipped": 0}
        metadata.update(stats or {})
        return self.store.record_test(
            "passed",
            task_id=self.task.task_id,
            attempt_id=self.task.attempt_id,
            returncode=0,
            stdout=stdout,
            metadata=metadata,
            **kwargs,
        )

    def _assert_rejected(self, record=None):
        record = record or self.record
        with self.assertRaises((EvidenceError, EvidenceCorruptionError)):
            self.store.verify_task_completion(
                self.task, [record.evidence_id], self.task.attempt_id
            )

    def test_new_records_signed_and_key_permissions(self):
        record = self._record()
        self.assertTrue(record.integrity.startswith("hmac-sha256:"))
        self.assertEqual(len(record.integrity), len("hmac-sha256:") + 64)
        key_path = self.run_dir / ".evidence-key"
        self.assertTrue(key_path.is_file())
        self.assertEqual(len(key_path.read_bytes()), 32)
        self.assertEqual(os.stat(key_path).st_mode & 0o777, 0o600)
        self.assertFalse((self.run_dir / "evidence" / ".evidence-key").exists())

        events = [json.loads(line) for line in self.store.events_path.read_text().splitlines()]
        self.assertEqual(events[0]["integrity"], record.integrity)
        json_path = next(self.store.evidence_dir.glob("*/*/*.json"))
        self.assertEqual(json.loads(json_path.read_text())["integrity"], record.integrity)
        self.assertEqual(self.store.list_records()[0].integrity, record.integrity)

    def test_empty_output_and_only_pass_rejected(self):
        for output in ("", "PASS", "  \n"):
            with self.subTest(output=output):
                record = self._record(stdout=output)
                self._assert_rejected(record)

    def test_tampered_events_statistics_and_identity_rejected(self):
        for index, (field, value) in enumerate((
            ("metadata", {"total": 99, "passed": 99, "failed": 0, "skipped": 0}),
            ("status", "failed"),
            ("returncode", 1),
            ("task_id", "other-task"),
            ("attempt_id", "other-attempt"),
            ("run_id", "other-run"),
            ("output_sha256", "0" * 64),
        )):
            with self.subTest(field=field):
                run_dir = self.temp / ("tamper-%d" % index)
                store = EvidenceStore(run_dir, "run-integrity")
                store.record_test(
                    "passed",
                    task_id=self.task.task_id,
                    attempt_id=self.task.attempt_id,
                    returncode=0,
                    stdout="Ran 1 test in 0.01s\nOK",
                    metadata={"total": 1, "passed": 1, "failed": 0, "skipped": 0},
                )
                lines = store.events_path.read_text(encoding="utf-8").splitlines()
                data = json.loads(lines[0])
                data[field] = value
                store.events_path.write_text(
                    json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                with self.assertRaises(EvidenceCorruptionError):
                    store.list_records()

    def test_tampered_single_json_rejected_even_if_events_intact(self):
        record = self._record()
        json_path = next(self.store.evidence_dir.glob("*/*/*.json"))
        data = json.loads(json_path.read_text(encoding="utf-8"))
        data["metadata"]["passed"] = 999
        json_path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(EvidenceCorruptionError):
            self.store.list_records()

    def test_output_text_and_output_sha_tampering_rejected(self):
        record = self._record(stdout="Ran 2 tests in 0.01s\nOK")
        output = self.store.resolve_record_output(record)
        original = output.read_bytes()
        # 同长度改写，排除仅靠 size 检查的情况。
        output.write_bytes(original.replace(b"Ran 2 tests", b"Ran 9 tests"))
        self._assert_rejected(record)

        output.write_bytes(original)
        data = json.loads(
            next(self.store.evidence_dir.glob("*/*/*.json")).read_text(encoding="utf-8")
        )
        # 同时篡改 events 与单条 JSON 的 output_sha 会造成 HMAC 失败；
        # 这里只改索引摘要，优先证明签名覆盖 output_sha。
        data["output_sha256"] = "0" * 64
        path = next(self.store.evidence_dir.glob("*/*/*.json"))
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(EvidenceCorruptionError):
            self.store.list_records()

    def test_metadata_output_disagreement_and_all_skipped_rejected(self):
        mismatch = self._record(
            stdout="Ran 2 tests in 0.01s\nOK",
            stats={"total": 1, "passed": 1, "failed": 0, "skipped": 0},
        )
        self._assert_rejected(mismatch)

        skipped = self._record(
            stdout="Ran 2 tests in 0.01s\nOK (skipped=2)",
            stats={"total": 2, "passed": 0, "failed": 0, "skipped": 2},
        )
        self._assert_rejected(skipped)

    def test_missing_key_fails_closed_without_rebuild(self):
        record = self._record()
        key_path = self.run_dir / ".evidence-key"
        key_path.unlink()
        fresh = EvidenceStore(self.run_dir, "run-integrity")
        with self.assertRaises(EvidenceCorruptionError):
            fresh.list_records()
        self.assertFalse(key_path.exists())

        # 即使绕过 list_records 直接使用已有记录对象，严格验证也必须读密钥。
        fresh._integrity_key = None
        with self.assertRaises(EvidenceCorruptionError):
            fresh.verify_task_completion(
                self.task, [record.evidence_id], self.task.attempt_id
            )
        self.assertFalse(key_path.exists())

    def test_legacy_unsigned_records_readable_but_not_completion_evidence(self):
        record = self._record()
        data = record.to_dict()
        data["integrity"] = ""
        events_path = self.store.events_path
        events_path.write_text(json.dumps(data) + "\n", encoding="utf-8")
        json_path = next(self.store.evidence_dir.glob("*/*/*.json"))
        json_path.write_text(json.dumps(data), encoding="utf-8")

        fresh = EvidenceStore(self.run_dir, "run-integrity")
        records = fresh.list_records()
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0].integrity)
        # verify_run_id 保留 legacy 可读/可审计语义。
        self.assertTrue(fresh.verify_run_id("run-integrity"))
        with self.assertRaises(EvidenceCorruptionError):
            fresh.verify_task_completion(
                self.task, [record.evidence_id], self.task.attempt_id
            )

    def test_cross_run_task_attempt_still_rejected(self):
        record = self._record()
        for task in (_Task("other-task", self.task.attempt_id), _Task(self.task.task_id, "other")):
            with self.subTest(task=task.__dict__):
                with self.assertRaises(EvidenceError):
                    self.store.verify_task_completion(
                        task, [record.evidence_id], task.attempt_id
                    )

        other_run = EvidenceStore(self.temp / "other-run", "other-run")
        with self.assertRaises(EvidenceError):
            other_run.verify_task_completion(
                self.task, [record.evidence_id], self.task.attempt_id
            )

    def test_real_unittest_subprocess_output_passes(self):
        project = self.temp / "unittest-project"
        project.mkdir()
        (project / "test_sample.py").write_text(
            "import unittest\n"
            "class Sample(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(1 + 1, 2)\n",
            encoding="utf-8",
        )
        executed = subprocess.run(
            [sys.executable, "-m", "unittest", "-v"],
            cwd=str(project),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(executed.returncode, 0, executed.stderr)
        metadata = {"total": 1, "passed": 1, "failed": 0, "skipped": 0}
        record = self.store.record_test(
            "passed",
            task_id=self.task.task_id,
            attempt_id=self.task.attempt_id,
            returncode=executed.returncode,
            stdout=executed.stdout,
            stderr=executed.stderr,
            metadata=metadata,
        )
        self.store.verify_task_completion(
            self.task, [record.evidence_id], self.task.attempt_id
        )

    @unittest.skipUnless(shutil.which("pytest"), "本机未安装 pytest，不冒充通过")
    def test_real_pytest_subprocess_output_passes(self):
        project = self.temp / "pytest-project"
        project.mkdir()
        (project / "test_sample.py").write_text(
            "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8"
        )
        executed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=str(project),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(executed.returncode, 0, executed.stdout + executed.stderr)
        record = self.store.record_test(
            "passed",
            task_id=self.task.task_id,
            attempt_id=self.task.attempt_id,
            returncode=executed.returncode,
            stdout=executed.stdout,
            stderr=executed.stderr,
            metadata={"total": 1, "passed": 1, "failed": 0, "skipped": 0},
        )
        self.store.verify_task_completion(
            self.task, [record.evidence_id], self.task.attempt_id
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
