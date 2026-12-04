"""Interrupted mutation receipts and backups, with disposable mock MO2 only."""
import json
from pathlib import Path
import queue
import subprocess
import sys
import time
import types
from unittest.mock import patch

from mo2_codex_bridge import job_store
from mo2_codex_bridge.operations import WRITE_ACTIONS
import test_client_recovery as client_fixtures
from test_operation_fixes import OperationFixture

FIXTURE_JOB = "disposable-install"
FIXTURE_NAME = "Temporary installation"


class InterruptedBackupTests(OperationFixture):
    @classmethod
    def setUpClass(cls):
        client_fixtures.PluginRecoveryTests.setUpClass.__func__(cls)
        cls.plugin_type.tick.__globals__["WRITE_ACTIONS"] = WRITE_ACTIONS

    def setUp(self):
        super().setUp()
        self.owner = self.plugin_type()
        self.owner.data = self.ops.data
        self.owner.jobs = job_store.JobStore(self.ops.data)
        self.owner.ops = self.ops
        self.owner.organizer = types.SimpleNamespace(pluginSetting=lambda *args: True)
        self.owner.name = lambda: "Disposable bridge"
        self.owner.isActive = lambda: True
        self.owner.busy = False
        self.owner.pending = queue.Queue(maxsize=64)
        self.owner.active_job = None
        self.ops.link_job_backup = lambda backup: self.owner.jobs.link_backup(self.owner.active_job, backup)

    def request(self):
        snapshot = self.ops.snapshot()
        return {"request_id": FIXTURE_JOB, "action": "install_archive", "params": {
            "archive": str(self.archive), "name": FIXTURE_NAME, "active": False,
            "expected_profile": snapshot["profile"], "expected_revision": snapshot["revision"]}}

    def run_install(self):
        self.owner.enqueue(self.request())
        self.owner.tick()
        return self.owner.get_job(FIXTURE_JOB)

    def only_backup(self):
        backup, = (self.ops.data / "backups").iterdir()
        return backup

    def check_pair(self, store, job_id):
        job = store.get(job_id)
        self.assertEqual(job["status"], "unknown")
        self.assertTrue(job["recovery_required"])
        backup = store.root.parent / "backups" / job["backup_id"]
        self.assertTrue((backup / "before.json").is_file())
        self.assertEqual(json.loads((backup / "job.json").read_bytes()), {
            "schema": 1, "action": "install_archive", "job_id": job_id, "backup_id": backup.name})
        return backup

    def test_abrupt_exit_after_native_mod_creation_preserves_both_links(self):
        worker = """
import json, os, sys, tempfile
from pathlib import Path

sys.path[:0] = [sys.argv[1], str(Path(sys.argv[1]).parent)]
parent = Path(sys.argv[2])
tempfile.tempdir = str(parent)
from test_interrupted_backup import InterruptedBackupTests, FIXTURE_JOB
case = InterruptedBackupTests()
case.setUpClass()
case.setUp()
request = case.request()
def interrupt_after_native_create(name):
    (parent / "interrupted-fixture.json").write_text(json.dumps({
        "root": str(case.root), "request": request, "created_mod": name,
    }), encoding="utf-8")
    os._exit(73)
case.install_hook = interrupt_after_native_create
case.owner.enqueue(request)
case.owner.tick()
"""
        test_dir = Path(__file__).resolve().parent
        child = subprocess.run(
            [sys.executable, "-B", "-c", worker, str(test_dir), str(self.root)],
            capture_output=True, text=True, timeout=20, executable=sys.executable)
        self.assertEqual(child.returncode, 73, child.stderr)
        fixture = json.loads((self.root / "interrupted-fixture.json").read_bytes())
        interrupted = Path(fixture["root"])
        self.assertTrue((interrupted / "mods" / fixture["created_mod"]).is_dir())
        self.owner.jobs = job_store.JobStore(interrupted / "data")
        self.assertNotIn(FIXTURE_JOB, self.owner.jobs.cache)
        backup = self.check_pair(self.owner.jobs, FIXTURE_JOB)
        self.assertFalse((backup / "result.json").exists())
        retry = self.owner.enqueue(fixture["request"])
        self.assertTrue(retry["recovery_required"])
        self.assertTrue(self.owner.pending.empty())

    def test_reverse_link_write_failure_is_pre_native(self):
        original = Path.open
        def deny_reverse(path, *args, **kwargs):
            if path.name == "job.json" and args == ("xb",):
                raise OSError("simulated reverse link write failure")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", deny_reverse):
            failure = self.run_install()["failure"]
        self.assertEqual(failure["phase"], "backup")
        self.assertFalse(failure["changes_may_have_occurred"])
        self.assertEqual(self.install_calls, [])
        self.assertTrue((self.only_backup() / "before.json").is_file())
        self.assertFalse((self.only_backup() / "job.json").exists())

    def test_forward_link_write_failure_is_pre_native(self):
        original = job_store.atomic_write
        def deny_forward(path, raw, **kwargs):
            receipt = json.loads(raw)
            if receipt["state"] == "claimed" and "backup_id" in receipt:
                raise OSError("simulated forward link write failure")
            original(path, raw, **kwargs)
        with patch.object(job_store, "atomic_write", deny_forward):
            failure = self.run_install()["failure"]
        self.assertEqual(failure["phase"], "backup")
        self.assertFalse(failure["changes_may_have_occurred"])
        self.assertEqual(self.install_calls, [])
        self.assertTrue((self.only_backup() / "job.json").is_file())
        self.assertNotIn("backup_id", self.owner.jobs._read(FIXTURE_JOB))

    def test_corrupt_reverse_readback_stops_before_native(self):
        original = job_store.atomic_write
        def replace_reverse(path, raw, **kwargs):
            if json.loads(raw)["state"] == "claimed":
                (self.only_backup() / "job.json").write_bytes(b'{"job_id":"another-job"}')
            original(path, raw, **kwargs)
        with patch.object(job_store, "atomic_write", replace_reverse):
            failure = self.run_install()["failure"]
        self.assertIn("readback failed", failure["message"])
        self.assertFalse(failure["changes_may_have_occurred"])
        self.assertEqual(self.install_calls, [])
        self.assertNotIn("backup_id", self.owner.jobs._read(FIXTURE_JOB))

    def test_terminal_failure_leaves_recovery_link_and_missing_reverse_prevents_reuse(self):
        original = job_store.atomic_write
        def deny_terminal(path, raw, **kwargs):
            if json.loads(raw)["state"] == "terminal":
                raise OSError("simulated terminal write failure")
            original(path, raw, **kwargs)
        with patch.object(job_store, "atomic_write", deny_terminal):
            completed = self.run_install()
        self.assertEqual(completed["status"], "done")
        self.assertFalse(completed["receipt_recorded"])
        store = job_store.JobStore(self.ops.data)
        backup = self.check_pair(store, FIXTURE_JOB)
        self.assertEqual(backup.name, completed["result"]["backup_id"])
        (backup / "job.json").unlink()
        uncertain = job_store.JobStore(self.ops.data).get(FIXTURE_JOB)
        self.assertTrue(uncertain["recovery_required"])
        self.assertNotIn("backup_id", uncertain)
        self.assertIn("backup link cannot be verified", uncertain["message"])

    def test_backup_link_collision_does_not_overwrite_existing_reverse(self):
        store = self.owner.jobs
        job = {"job_id": FIXTURE_JOB, "status": "running", "created": time.monotonic(),
               "action": "install_archive", "params": {"sensitive": "fixture-private-text"}}
        store.reserve(job, mutation=True)
        backup = self.ops.data / "backups" / "20000101-120000-1234abcd"
        backup.mkdir(parents=True)
        path = backup / "job.json"
        prior_link = b'{"job_id":"another-job"}'
        path.write_bytes(prior_link)
        with self.assertRaises(FileExistsError):
            store.link_backup(job, backup)
        self.assertEqual(path.read_bytes(), prior_link)
        self.assertNotIn("backup_id", store._read(FIXTURE_JOB))
        path.unlink()
        store.link_backup(job, backup)
        self.assertNotIn(b"fixture-private-text", path.read_bytes())
        self.assertNotIn("params", json.loads(path.read_bytes()))
        with self.assertRaisesRegex(ValueError, "claim changed"):
            store.link_backup(job, backup)

    def test_wrong_forward_readback_is_pre_native(self):
        original = job_store.atomic_write
        def replace_forward(path, raw, **kwargs):
            original(path, raw, **kwargs)
            receipt = json.loads(raw)
            if receipt["state"] == "claimed":
                receipt["backup_id"] = "20000101-120000-deadbeef"
                path.write_text(json.dumps(receipt), encoding="utf-8")
        with patch.object(job_store, "atomic_write", replace_forward):
            failure = self.run_install()["failure"]
        self.assertIn("receipt backup link readback failed", failure["message"])
        self.assertFalse(failure["changes_may_have_occurred"])
        self.assertEqual(self.install_calls, [])

    def test_nexus_request_remains_outside_profile_backup_linkage(self):
        def download(params, backup, before_claim=None):
            self.assertIsNone(backup)
            return {"status": "tracked"}

        self.ops.nexus_download = download
        request = self.request()
        request["action"] = "nexus_download"
        self.owner.enqueue(request)
        self.owner.tick()
        self.assertEqual(self.owner.get_job(FIXTURE_JOB)["result"], {"status": "tracked"})
        self.assertFalse((self.ops.data / "backups").exists())
        self.assertNotIn("backup_id", self.owner.jobs._read(FIXTURE_JOB))

    def test_existing_terminal_receipt_preserves_original_public_result(self):
        completed = self.run_install()
        store = job_store.JobStore(self.ops.data)
        result = job_store.public_job(store.get(FIXTURE_JOB))
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["result"], completed["result"])
        self.assertEqual(store._read(FIXTURE_JOB)["backup_id"], completed["result"]["backup_id"])
