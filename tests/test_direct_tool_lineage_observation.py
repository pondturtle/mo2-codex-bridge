"""Exercise lineage evidence that is available only while a tool runs."""

import unittest

from mo2_codex_bridge.running_apps import RunningApplications
from test_command_wrapper import CMD
from test_direct_tool_guard import DYNDOLOD, LODGEN
from test_guard_pid_reuse import GenerationObserver
from test_skse_exit import OTHER


class DirectToolLineageObservationTests(unittest.TestCase):
    def setUp(self):
        self.observer = GenerationObserver()
        self.guard = RunningApplications(observer=self.observer, mo2_version="2.5.2")
        self.desktop = self.observer.spawn(5, 0, OTHER)

    def launch(self, executable):
        self.guard.starting(executable)
        root = self.observer.spawn(20, self.observer.owner_pid, executable)
        self.assertTrue(self.guard)
        return root

    def finish(self, root):
        self.observer.exit(root)
        self.guard.finished(root.executable, 0)

    def assert_held_by(self, worker, *, reason):
        launch, = self.guard.describe()["launches"]
        self.assertEqual(launch["pending_attempts"], 0)
        self.assertEqual(launch["instances"], [])
        self.assertEqual(launch["completion_state"], "checking_survivors")
        survivors = launch["completion_survivor_details"]
        self.assertEqual([item["pid"] for item in survivors], [worker.pid])
        self.assertTrue(launch["tree_uncertainty"])
        self.assertEqual(survivors[0]["reason"], reason)
        self.assertTrue(self.guard)

    def test_direct_and_wrapper_release_after_a_proven_external_parent_exits(self):
        for executable in (DYNDOLOD, CMD):
            with self.subTest(executable=executable):
                root = self.launch(executable)
                parent = self.observer.spawn(30, self.desktop.pid, OTHER)
                external = self.observer.spawn(31, parent.pid, LODGEN)
                self.assertTrue(self.guard)
                probes_while_running = set(self.observer.birth_probes)
                self.observer.exit(parent)
                self.finish(root)

                self.assertFalse(self.guard, "A verified external orphan cannot hold the guard")
                self.assertEqual(self.guard.describe()["launches"], [])
                self.assertIsNone(external.ended)
                self.assertIn((parent.pid, parent.sequence), probes_while_running)
                self.assertIn((external.pid, external.sequence), probes_while_running)
                self.observer.exit(external)

    def test_proven_tool_worker_still_blocks_after_its_intermediary_exits(self):
        root = self.launch(DYNDOLOD)
        intermediary = self.observer.spawn(30, root.pid, OTHER)
        worker = self.observer.spawn(31, intermediary.pid, LODGEN)
        self.assertTrue(self.guard)
        self.observer.exit(intermediary)
        self.finish(root)

        self.assert_held_by(worker, reason="Ancestry leads to a tracked launch process")
        self.observer.exit(worker)
        self.assertFalse(self.guard)

    def test_parent_birth_denied_while_tool_runs_preserves_uncertainty(self):
        root = self.launch(DYNDOLOD)
        parent = self.observer.spawn(30, self.desktop.pid, OTHER)
        worker = self.observer.spawn(31, parent.pid, LODGEN)
        self.observer.birth_denied.add(parent.sequence)
        self.assertTrue(self.guard)
        probes_while_running = set(self.observer.birth_probes)
        self.observer.exit(parent)
        self.finish(root)

        self.assert_held_by(worker, reason="A launch-linked parent generation is no longer observable")
        self.assertIn((parent.pid, parent.sequence), probes_while_running)
        self.observer.exit(worker)
        self.assertFalse(self.guard)

    def test_early_recovery_uses_the_existing_per_observation_budget(self):
        root = self.launch(DYNDOLOD)
        background = []
        for pid in range(50, 130, 2):
            parent = self.observer.spawn(pid, self.desktop.pid, OTHER)
            background.append(parent)
            background.append(self.observer.spawn(pid + 1, parent.pid, OTHER))

        self.assertTrue(self.guard)
        self.assertGreater(len(self.observer.birth_probes), 0)
        self.assertLessEqual(len(self.observer.birth_probes), 32)
        for process in background:
            self.observer.exit(process)
        self.finish(root)
        self.assertFalse(self.guard)
