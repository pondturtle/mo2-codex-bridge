"""Path-only callbacks cannot prove a launch tree exited. No native processes."""
import hashlib
import unittest

import test_bridge
from mo2_codex_bridge.running_apps import (
    RunningApplications, WindowsProcessObserver, _ProcessSequencesUnsupported,
)
from test_command_wrapper import CommandObserver


TOOL = r"C:\fixture\parent.exe"
HELPER = r"C:\fixture\helper.exe"
WORKER = r"C:\fixture\worker.exe"


class ProcessTable(CommandObserver):
    # Use the production path filter with a synthetic snapshot and handles.
    __call__ = WindowsProcessObserver.__call__

    def _open(self, pid, *args, **kwargs):
        return self.pin(pid)


class LegacyLaunchTests(unittest.TestCase):
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.file = self.root / "mods/A/options.ini"
        self.old = b"[Fixture]\r\nstate=old\r\n"
        self.file.write_bytes(self.old)
        self.table = ProcessTable()

    def launch(self, *, sequences=False, version="2.5.2"):
        if not sequences:
            self.table.identities_error = _ProcessSequencesUnsupported("Synthetic legacy system")
        self.guard = self.ops.running = RunningApplications(observer=self.table, mo2_version=version)
        self.guard.starting(TOOL)
        root = self.table.spawn(20, self.table.owner_pid, TOOL)
        self.assertTrue(self.guard)
        self.assertTrue(self.guard.describe()["launches"][0]["observed_after_launch"])
        return root

    def late_worker(self, root, nested):
        # No observation between the last root sample and the finished callback.
        if nested:
            intermediary = self.table.spawn(21, root.pid, HELPER)
            worker = self.table.spawn(22, intermediary.pid, WORKER)
            self.table.exit(intermediary)
        else:
            worker = self.table.spawn(22, root.pid, WORKER)
        self.table.exit(root)
        self.guard.finished(TOOL, 0)
        self.assertIn(worker.pid, self.table.snapshot())
        return worker

    def write(self):
        self.change("write_config", mod="A", path="options.ini",
                    expected_sha256=hashlib.sha256(self.old).hexdigest(),
                    text="[Fixture]\r\nstate=new\r\n")

    def assert_blocked(self):
        with self.assertRaisesRegex(ValueError, "Close the game") as error:
            self.write()
        self.assertEqual(error.exception.bridge_failure["phase"], "preflight")
        self.assertFalse(error.exception.bridge_failure["changes_may_have_occurred"])
        self.assertEqual(self.file.read_bytes(), self.old)
        self.assertFalse((self.ops.data / "backups").exists())

    def assert_restart(self):
        self.assert_blocked()
        status = self.ops.dispatch("status", {})
        self.assertTrue(status["running_applications"])
        row, = status["running_application_tracking"]["launches"]
        self.assertEqual(row["tracking"], "path_only")
        self.assertEqual(row["completion_state"], "restart_required")
        self.assertEqual(row["pending_attempts"], 0)
        self.assertTrue(row["tree_uncertainty"])
        self.assertIn("restart", row["finish_uncertainty"])

    def test_legacy_exit_does_not_authorize_write_with_late_child(self):
        worker = self.late_worker(self.launch(), nested=False)
        self.assert_restart()
        self.table.exit(worker)
        self.guard.poll()
        self.assert_restart()

    def test_legacy_exit_does_not_authorize_write_with_unseen_intermediary(self):
        self.late_worker(self.launch(), nested=True)
        self.assert_restart()

    def test_legacy_reused_parent_pid_is_not_exit_proof(self):
        root = self.launch()
        worker = self.table.spawn(22, root.pid, WORKER)
        self.table.exit(root)
        replacement = self.table.spawn(root.pid, 0, HELPER)
        self.guard.finished(TOOL, 0)
        self.assertIn(worker.pid, self.table.snapshot())
        self.assert_restart()
        self.table.exit(replacement)
        self.assert_restart()

    def test_completed_path_only_launch_needs_no_background_scans(self):
        root = self.launch()
        self.table.calls.clear()
        self.guard.poll()
        self.assertIn("snapshot", self.table.calls)
        self.table.exit(root)
        self.guard.finished(TOOL, 0)
        self.table.calls.clear()
        self.guard._last_poll = 0
        self.guard.poll()
        self.assertEqual(self.table.calls, [])
        self.assert_restart()
        self.assertIn("snapshot", self.table.calls)

    def test_other_mo2_version_has_no_generation_proof_even_on_modern_system(self):
        self.late_worker(self.launch(sequences=True, version="2.5.1"), nested=False)
        self.assert_restart()

    def test_verified_direct_exit_still_allows_write(self):
        root = self.launch(sequences=True)
        self.table.exit(root)
        self.guard.finished(TOOL, 0)
        self.assertFalse(self.guard)
        self.write()
        self.assertIn(b"state=new", self.file.read_bytes())

    def test_modern_late_descendant_releases_only_after_exit(self):
        for nested in (False, True):
            with self.subTest(nested=nested):
                worker = self.late_worker(self.launch(sequences=True), nested)
                self.assert_blocked()
                row, = self.guard.describe()["launches"]
                self.assertEqual(row["completion_state"], "checking_survivors")
                self.assertEqual(row["completion_survivor_details"][0]["pid"], worker.pid)
                self.table.exit(worker)
                self.assertFalse(self.guard)
        self.write()
        self.assertIn(b"state=new", self.file.read_bytes())
