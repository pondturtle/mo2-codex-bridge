"""Offline lifecycle checks for MO2 launches routed through its virtualized helper."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mo2_codex_bridge.operations import Operations
from mo2_codex_bridge.running_apps import RunningApplications
from test_command_wrapper import CommandObserver
from test_direct_tool_guard import MO2, SSEEDIT
from test_skse_exit import FakeGame, OTHER


MODS = r"C:\fixture\mods"
DATA = r"C:\fixture\Skyrim Special Edition\Data"
PANDORA = MODS + r"\Pandora Test Fixture\Pandora Behaviour Engine+.exe"
VIRTUAL_PANDORA = DATA + r"\Pandora Behaviour Engine+.exe"
SECOND_TOOL = MODS + r"\Second Tool\scripts\tool.exe"
VIRTUAL_SECOND = DATA + r"\scripts\tool.exe"


class VirtualizedObserver(CommandObserver):
    def __init__(self):
        super().__init__()
        self.live[self.owner_pid].executable = MO2

    def launch_command(self, process):
        return getattr(process.instance, "command", None)


class VirtualizedToolGuardTests(unittest.TestCase):
    def setUp(self):
        self.new_guard()

    def new_guard(self):
        self.observer = VirtualizedObserver()
        self.guard = RunningApplications(observer=self.observer, mo2_version="2.5.2")
        self.guard.mods_path = lambda: MODS
        self.guard.game_data_path = lambda: DATA

    def spawn_helper(self, pid=20, *, image=MO2, target=VIRTUAL_PANDORA):
        helper = self.observer.spawn(pid, self.observer.owner_pid, image)
        helper.command = (image, "launch", DATA, target)
        return helper

    def launch(self):
        self.guard.starting(PANDORA)
        helper = self.spawn_helper()
        child = self.observer.spawn(21, helper.pid, PANDORA)
        self.assertTrue(self.guard)
        return helper, child

    def exit(self, instance, code=0):
        instance.exit_code = code
        self.observer.exit(instance)

    def record(self, path=PANDORA):
        return next(record for record in self.guard.describe()["launches"]
                    if record["executable"] == path)

    def test_verified_physical_child_path_clears_guard_for_matching_exit_codes(self):
        for code in (0, 7):
            with self.subTest(code=code):
                self.new_guard()
                helper, child = self.launch()
                active = self.record()
                self.assertEqual(active["tracking"], "virtualized_tool")
                self.assertTrue(active["observed_after_launch"])
                self.assertIn(child.pid, {item["pid"] for item in active["instances"]})
                self.exit(child, code)
                self.exit(helper, code)
                self.guard.finished(MO2, code)
                self.assertFalse(self.guard)
                self.assertEqual(self.guard.describe()["launches"], [])
                handles = [handle for handle in self.observer.handles if handle.pid in (helper.pid, child.pid)]
                self.assertEqual({handle.pid for handle in handles}, {helper.pid, child.pid})
                self.assertTrue(all(handle.close_calls == 1 for handle in handles))

    def test_status_identifies_missing_helper_child_and_finish_signals(self):
        self.guard.starting(PANDORA)
        self.assertIn("mo2_helper", self.record()["missing_launch_evidence"])
        helper = self.spawn_helper()
        state = self.record()
        self.assertNotIn("mo2_helper", state["missing_launch_evidence"])
        self.assertIn("tool_child", state["missing_launch_evidence"])
        child = self.observer.spawn(21, helper.pid, PANDORA)
        state = self.record()
        self.assertNotIn("tool_child", state["missing_launch_evidence"])
        self.assertIn("finish_callback", state["missing_launch_evidence"])
        self.exit(child)
        self.exit(helper)
        self.assertIn("finish_callback", self.record()["missing_launch_evidence"])
        self.assertEqual(self.record()["pending_attempts"], 1)
        self.assertTrue(self.guard)

    @patch("mo2_codex_bridge.running_apps.time.monotonic")
    def test_rapid_poll_pins_short_lived_child_after_helper(self, clock):
        clock.return_value = 100.0
        self.guard.starting(PANDORA)
        self.guard.poll()
        helper = self.spawn_helper()
        clock.return_value = 100.11
        self.guard.poll()

        # Only the periodic poll can capture the child before it exits.
        child = self.observer.spawn(21, helper.pid, PANDORA)
        clock.return_value = 100.22
        self.guard.poll()
        self.exit(child)
        self.exit(helper)
        self.guard.finished(MO2, 0)
        self.assertFalse(self.guard)
        self.assertEqual(self.guard.describe()["launches"], [])
        handles = [handle for handle in self.observer.handles if handle.pid in (helper.pid, child.pid)]
        self.assertEqual({handle.pid for handle in handles}, {helper.pid, child.pid})
        self.assertTrue(all(handle.close_calls == 1 for handle in handles))

    @patch("mo2_codex_bridge.running_apps.time.monotonic")
    def test_poll_returns_to_normal_interval_after_both_identities_are_pinned(self, clock):
        clock.return_value = 100.0
        self.guard.starting(PANDORA)
        self.guard.poll()
        helper = self.spawn_helper()
        self.observer.spawn(21, helper.pid, PANDORA)
        clock.return_value = 100.11
        self.guard.poll()

        with patch.object(self.observer, "identities", wraps=self.observer.identities) as identities:
            clock.return_value = 100.22
            self.guard.poll()
            identities.assert_not_called()
            clock.return_value = 100.62
            self.guard.poll()
            self.assertTrue(identities.called)

    @patch("mo2_codex_bridge.running_apps.time.monotonic")
    def test_rapid_poll_deadline_leaves_unobserved_child_guarded(self, clock):
        clock.return_value = 100.0
        self.guard.starting(PANDORA)
        self.guard.poll()
        helper = self.spawn_helper()
        clock.return_value = 101.95
        self.guard.poll()

        child = self.observer.spawn(21, helper.pid, PANDORA)
        with patch.object(self.observer, "identities", wraps=self.observer.identities) as identities:
            clock.return_value = 102.07
            self.guard.poll()
            identities.assert_not_called()

        self.exit(child)
        self.exit(helper)
        self.guard.finished(MO2, 0)
        self.assertTrue(self.guard)
        state = self.record()
        self.assertEqual(state["completion_state"], "restart_required")
        self.assertIn("tool_child", state["missing_launch_evidence"])

    def test_write_preflight_waits_for_surviving_pandora_worker(self):
        helper, child = self.launch()
        worker = self.observer.spawn(22, child.pid, OTHER)
        self.assertTrue(self.guard)
        self.exit(child)
        self.exit(helper)
        self.guard.finished(MO2, 0)
        state = self.record()
        self.assertEqual(state["completion_state"], "checking_survivors")
        self.assertIn(worker.pid, {item["pid"] for item in state["completion_survivor_details"]})
        with tempfile.TemporaryDirectory(prefix="virtualized-tool-guard-") as folder:
            data = Path(folder) / "bridge"
            operations = Operations(None, None, data, None)
            operations.running = self.guard
            operations.snapshot = Mock(return_value={"profile": "Fixture", "revision": "exact", "plugins": [], "mo2_version": "2.5.2",
                                        "recovery_identity": {"game": "SkyrimSE"}, "paths": {"downloads": folder}})
            operations._prepare_managed_profile_write = Mock(return_value=(None, Mock()))
            operations.install_archive = Mock(return_value={"simulated": True})
            operations.o = Mock()
            operations.o.managedGame.return_value = FakeGame()
            operations.o.modsPath.return_value = folder
            operations.o.modList.return_value.allMods.return_value = []
            archive = Path(folder) / "fixture.zip"
            archive.write_bytes(b"PK")
            params = {"expected_profile": "Fixture", "expected_revision": "exact",
                      "archive": str(archive), "name": "Fixture target"}
            with self.assertRaisesRegex(ValueError, "Close the game") as blocked:
                operations.dispatch("install_archive", params)
            self.assertEqual(blocked.exception.bridge_failure["phase"], "preflight")
            self.assertFalse(blocked.exception.bridge_failure["changes_may_have_occurred"])
            self.assertFalse(data.exists())
            operations._prepare_managed_profile_write.assert_not_called()
            operations.install_archive.assert_not_called()
            operations.o.modsPath.assert_not_called()

            self.exit(worker)
            self.assertTrue(operations.dispatch("install_archive", params)["simulated"])
            operations._prepare_managed_profile_write.assert_called_once()
            operations.install_archive.assert_called_once()

    def test_callback_before_exits_cannot_verify_later_completion(self):
        helper, child = self.launch()
        self.guard.finished(MO2, 0)
        self.assertTrue(self.guard)
        self.exit(child)
        self.exit(helper)
        state = self.record()
        self.assertEqual(state["completion_state"], "restart_required")
        self.assertFalse(state["callback_exit_evidence"])
        self.assertTrue(self.guard)

    def test_exit_code_mismatch_between_helper_child_or_callback_keeps_guard(self):
        for helper_code, child_code, reported in ((0, 7, 0), (7, 7, 0), (0, 0, 259)):
            with self.subTest(helper_code=helper_code, child_code=child_code, reported=reported):
                self.new_guard()
                helper, child = self.launch()
                self.exit(child, child_code)
                self.exit(helper, helper_code)
                self.guard.finished(MO2, reported)
                state = self.record()
                self.assertEqual(state["completion_state"], "restart_required")
                self.assertFalse(state["callback_exit_evidence"])
                if reported == 259:
                    self.assertNotIn("rejected_exit_evidence", state)
                else:
                    self.assertEqual(state["missing_launch_evidence"], [])
                    rejected = state["rejected_exit_evidence"]
                    self.assertEqual(rejected["reason"], "exit_code_mismatch")
                    self.assertEqual(rejected["callback_exit_code"], reported)
                    for process, code, role in ((helper, helper_code, "helper"), (child, child_code, "tool")):
                        self.assertEqual(rejected[role]["pid"], process.pid)
                        self.assertEqual(rejected[role]["sequence"], process.sequence)
                        self.assertEqual(rejected[role]["created"], process.created)
                        self.assertEqual(rejected[role]["exited"], process.ended)
                        self.assertEqual(rejected[role]["exit_code"], code)
                self.assertTrue(self.guard)

    def test_wrong_path_or_target_helper_cannot_verify_child(self):
        for image, target in (
            (r"C:\unrelated-fixture\ModOrganizer.exe", VIRTUAL_PANDORA),
            (MO2, r"C:\unrelated-fixture\Pandora Behaviour Engine+.exe"),
        ):
            with self.subTest(image=image, target=target):
                self.new_guard()
                self.guard.starting(PANDORA)
                helper = self.spawn_helper(image=image, target=target)
                child = self.observer.spawn(21, helper.pid, PANDORA)
                self.assertIn("mo2_helper", self.record()["missing_launch_evidence"])
                self.exit(child)
                self.exit(helper)
                self.guard.finished(MO2, 0)
                self.assertTrue(self.guard)
                self.assertFalse(self.record()["callback_exit_evidence"])

    def test_virtual_alias_wrong_physical_path_or_parent_cannot_verify_child(self):
        for child_path, use_helper in (
            (VIRTUAL_PANDORA, True),
            (MODS + r"\Wrong Provider\Pandora Behaviour Engine+.exe", True),
            (PANDORA, False),
        ):
            with self.subTest(child_path=child_path, use_helper=use_helper):
                self.new_guard()
                self.guard.starting(PANDORA)
                helper = self.spawn_helper()
                parent = helper.pid if use_helper else self.observer.owner_pid
                child = self.observer.spawn(21, parent, child_path)
                self.assertIn("tool_child", self.record()["missing_launch_evidence"])
                self.exit(child)
                self.exit(helper)
                self.guard.finished(MO2, 0)
                self.assertTrue(self.guard)
                self.assertFalse(self.record()["callback_exit_evidence"])

    def test_wrong_finish_path_does_not_release_confirmed_wrapper(self):
        helper, child = self.launch()
        self.exit(child)
        self.exit(helper)
        self.guard.finished(r"C:\unrelated-fixture\ModOrganizer.exe", 0)
        self.assertEqual(self.record()["pending_attempts"], 1)
        self.assertIn("finish_callback", self.record()["missing_launch_evidence"])
        self.assertTrue(self.guard)
        self.guard.finished(MO2, 0)
        self.assertFalse(self.guard)

    def test_exact_preexisting_helper_is_excluded_and_new_direct_tool_is_separate(self):
        preexisting = self.spawn_helper(90)
        preexisting_child = self.observer.spawn(91, preexisting.pid, PANDORA)
        helper, child = self.launch()
        self.guard.starting(SSEEDIT)
        direct = self.observer.spawn(45, self.observer.owner_pid, SSEEDIT)
        self.assertTrue(self.guard)
        self.exit(child)
        self.exit(helper)
        self.guard.finished(MO2, 0)
        self.assertEqual([record["executable"] for record in self.guard.describe()["launches"]], [SSEEDIT])
        self.exit(direct)
        self.guard.finished(SSEEDIT, 0)
        self.assertFalse(self.guard)
        self.assertIsNone(preexisting.ended)
        self.assertIsNone(preexisting_child.ended)

    def test_missing_game_data_path_only_holds_the_under_mods_launch(self):
        data_path = Mock(side_effect=LookupError("Fictional Data path is unavailable"))
        self.guard.game_data_path = data_path
        self.guard.starting(SSEEDIT)
        direct = self.observer.spawn(45, self.observer.owner_pid, SSEEDIT)
        self.assertEqual(self.record(SSEEDIT)["tracking"], "direct_tool")
        self.exit(direct)
        self.guard.finished(SSEEDIT, 0)
        self.assertFalse(self.guard)
        data_path.assert_not_called()

        self.guard.starting(PANDORA)
        state = self.record()
        self.assertEqual(state["completion_state"], "restart_required")
        self.assertIn("Fictional Data path is unavailable", state["observation_error"])
        self.assertTrue(self.guard)

    def test_overlapping_wrapped_launches_keep_ambiguous_finish_guarded(self):
        first_helper, first_child = self.launch()
        self.guard.starting(SECOND_TOOL)
        second_helper = self.spawn_helper(30, target=VIRTUAL_SECOND)
        second_child = self.observer.spawn(31, second_helper.pid, SECOND_TOOL)
        self.assertTrue(self.guard)

        self.exit(first_child)
        self.exit(first_helper)
        self.guard.finished(MO2, 0)
        self.assertTrue(self.guard)
        self.assertFalse(self.record()["callback_exit_evidence"])
        self.assertFalse(self.record(SECOND_TOOL)["callback_exit_evidence"])
        self.exit(second_child)
        self.exit(second_helper)
        self.guard.finished(MO2, 0)
        self.assertTrue(self.guard)

    def test_reused_helper_pid_cannot_pin_a_child_from_another_generation(self):
        self.guard.starting(PANDORA)
        helper = self.spawn_helper()
        self.assertTrue(self.guard)
        self.exit(helper)
        replacement = self.observer.spawn(helper.pid, self.observer.owner_pid, MO2)
        replacement.command = (MO2, "launch", DATA, r"C:\unrelated-fixture\tool.exe")
        child = self.observer.spawn(21, replacement.pid, PANDORA)
        self.assertTrue(self.guard)
        self.exit(child)
        self.exit(replacement)
        self.guard.finished(MO2, 0)
        self.assertTrue(self.guard)
        self.assertFalse(self.record()["callback_exit_evidence"])


if __name__ == "__main__":
    unittest.main()
