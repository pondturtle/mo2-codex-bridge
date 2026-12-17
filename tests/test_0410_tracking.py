"""Synthetic SKSE worker and registered launch callback controls. No live tools."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_bridge
import test_048_tracking as fixture
from mo2_codex_bridge.running_apps import RunningApplications, WindowsProcessObserver
from test_guard_pid_reuse import GenerationObserver
from test_skse_exit import FakeGame, GAME_DIR, LOADER, GAME, OTHER


LOCAL = GAME_DIR + r"\Data\SKSE\Plugins\worker.exe"


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.table = GenerationObserver()
        self.guard = RunningApplications(observer=self.table, mo2_version="2.5.2")
        self.guard.managed_game = FakeGame

    def start(self):
        self.guard.starting(LOADER)
        self.root = self.table.spawn(10, 1, LOADER)
        self.game = self.table.spawn(20, self.root.pid, GAME)
        self.assertTrue(self.guard)

    def finish(self, early=False):
        self.table.exit(self.root)
        if early:
            self.guard.finished(LOADER, 0)
            self.assertTrue(self.guard)
        self.table.exit(self.game)
        if not early:
            self.guard.finished(LOADER, 0)

    def pending(self, worker, detail):
        self.assertTrue(self.guard)
        record, = self.guard.describe()["launches"]
        self.assertTrue(record["tree_uncertainty"])
        self.assertEqual(record["completion_state"], "checking_survivors")
        self.assertEqual(record["completion_survivor_pids"], [worker.pid])
        self.assertIn(detail, record["completion_survivor_details"][0]["reason"])
        self.assertTrue(self.guard.describe(include_launch_details=False)["launches"][0]["tree_uncertainty"])

    def clear(self):
        self.assertFalse(self.guard)
        self.assertTrue(all(h.close_calls == 1 for h in self.table.handles))

    def test_retained_parent_blocks_write_until_worker_exit_after_both_callback_orders(self):
        f = test_bridge.BridgeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        f.ops.running = self.guard
        path = f.root / "mods/A/options.ini"
        original = b"[Fixture]\r\nstate=old\r\n"
        path.write_bytes(original)
        params = dict(mod="A", path="options.ini", expected_sha256=test_bridge.digest(original),
                      text="[Fixture]\r\nstate=new\r\n")
        for early in (False, True):
            with self.subTest(early=early):
                self.start()
                middle = self.table.spawn(30, self.game.pid, OTHER)
                worker = self.table.spawn(40, middle.pid, OTHER)
                self.table.exit(middle)
                self.table.retained[middle.pid] = middle
                self.finish(early)
                try:
                    receipt = f.change("write_config", **params)
                except ValueError as error:
                    self.assertIn("Close the game", str(error))
                    self.assertFalse(error.bridge_failure["changes_may_have_occurred"])
                else:
                    # Negative control on the extracted 0.4.9 package.
                    self.assertEqual(path.read_bytes(), params["text"].encode())
                    f.change("restore_config", backup_id=receipt["backup_id"])
                    self.assertEqual(path.read_bytes(), original)
                    self.table.exit(worker)
                    self.fail("Write took effect with a retained SKSE intermediary and a live worker")
                self.pending(worker, "retained SKSE intermediary")
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse((f.ops.data / "backups").exists())
                self.table.exit(worker)
                self.clear()
        receipt = f.change("write_config", **params)
        self.assertEqual(path.read_bytes(), params["text"].encode())
        f.change("restore_config", backup_id=receipt["backup_id"])
        self.assertEqual(path.read_bytes(), original)

    def test_game_folder_orphan_and_its_later_descendant_are_uncertain(self):
        self.start()
        middle = self.table.spawn(30, self.game.pid, OTHER)
        worker = self.table.spawn(40, middle.pid, LOCAL.upper())
        self.table.exit(middle)
        self.assertTrue(self.guard)
        self.finish()
        self.pending(worker, "game-folder")
        child = self.table.spawn(41, worker.pid, OTHER)
        self.table.exit(worker)
        self.assertTrue(self.guard)
        self.assertEqual(self.guard.describe()["launches"][0]["completion_survivor_pids"], [41])
        self.table.exit(child)
        self.clear()
        self.assertEqual(self.table.calls.count(("pin", 40)), 1)

    def test_toolhelp_only_intermediate_edge_survives_until_worker_exit(self):
        self.start()
        middle = self.table.spawn(30, self.game.pid, OTHER)
        worker = self.table.spawn(40, middle.pid, OTHER)
        names = self.table.snapshot()
        self.table.exit(middle)
        with patch.object(self.table, "snapshot", return_value=names):
            self.assertTrue(self.guard)
        self.finish(True)
        self.pending(worker, "between Windows snapshots")
        self.table.exit(worker)
        self.clear()

    def test_stale_name_row_for_a_different_worker_is_not_parent_evidence(self):
        self.start()
        self.table.spawn(40, 30, OTHER)
        names = {**self.table.snapshot(), 40: (999, "former.exe"), 30: (self.game.pid, "middle.exe")}
        with patch.object(self.table, "snapshot", return_value=names):
            self.assertTrue(self.guard)
        self.finish()
        self.clear()

    def test_retained_intermediary_does_not_depend_on_an_image_lookup(self):
        native = object.__new__(WindowsProcessObserver)
        native.kernel = Mock()
        native.kernel.OpenProcess.return_value = 97
        self.assertTrue(hasattr(native, "pin_lifetime"))
        held = native.pin_lifetime(30)
        try:
            self.assertEqual((held.pid, held.handle), (30, 97))
            native.kernel.OpenProcess.assert_called_once_with(0x101000, False, 30)
            native.kernel.QueryFullProcessImageNameW.assert_not_called()
        finally:
            held.close()
        native.kernel.CloseHandle.assert_called_once_with(97)

    def test_worker_pid_reuse_does_not_retain_external_replacement(self):
        desktop = self.table.spawn(2, 0, OTHER)
        self.start()
        worker = self.table.spawn(40, 30, LOCAL)
        self.finish()
        self.pending(worker, "game-folder")
        self.table.exit(worker)
        other = self.table.spawn(40, desktop.pid, OTHER)
        self.clear()
        self.assertIsNone(other.ended)

    def test_intermediary_reuse_too_young_for_worker_cannot_supply_a_link(self):
        self.start()
        self.table.spawn(40, 30, OTHER)
        replacement = self.table.spawn(30, self.game.pid, OTHER)
        self.table.exit(replacement)
        self.table.retained[30] = replacement
        self.finish()
        self.clear()

    def test_game_image_from_a_different_generation_cannot_supply_a_link(self):
        self.start()
        worker = self.table.spawn(40, 30, LOCAL)
        sequence = self.table.pinned_sequence
        with patch.object(self.table, "pinned_sequence",
                          side_effect=lambda h: sequence(h) + int(h.pid == worker.pid)):
            self.finish()
            self.clear()

    def test_preexisting_orphan_sibling_and_external_workers_are_excluded(self):
        self.table.spawn(2, 0, OTHER)
        self.table.spawn(3, 99, LOCAL)
        self.start()
        self.table.spawn(40, 888, GAME_DIR + r"-Other\worker.exe")
        self.table.spawn(41, 2, LOCAL)
        for i in range(50, 100):
            self.table.spawn(i, 2, OTHER)
        self.finish()
        self.clear()
        probes = [x for x in self.table.calls if isinstance(x, tuple) and x[0] == "pin"]
        self.assertEqual(probes, [("pin", 10), ("pin", 20), ("pin", 40), ("pin", 888)])

    def test_inconclusive_unobserved_unretained_external_orphan_keeps_existing_policy(self):
        self.start()
        middle = self.table.spawn(30, self.game.pid, OTHER)
        worker = self.table.spawn(40, middle.pid, OTHER)
        self.table.exit(middle)
        # With no surviving launch evidence the two snapshots are identical
        # to an external orphan. This is a known limit, not proof it is safe.
        self.finish()
        self.clear()
        self.assertIsNone(worker.ended)

    def test_bounded_observation_keeps_pending_workers_until_classified(self):
        self.start()
        for pid in range(50, 67):
            self.table.spawn(pid, pid + 100, OTHER if pid < 66 else LOCAL)
        self.assertTrue(self.guard)
        self.assertNotIn(("pin", 66), self.table.calls)
        self.assertTrue(self.guard)
        self.finish()
        self.pending(self.table.live[66], "game-folder")
        self.table.exit(self.table.live[66])
        self.clear()
        self.assertEqual(self.table.calls.count(("pin", 50)), 1)


class RegisteredCallbacks(fixture.TrackingFixture):
    def test_real_registration_with_four_synthetic_executable_and_cwd_combinations(self):
        self.plugin()
        for inside_binary in (False, True):
            for inside_work in (False, True):
                with self.subTest(binary=inside_binary, cwd=inside_work):
                    image = fixture.SECOND_TOOL if inside_binary else fixture.SSEEDIT
                    virtual = fixture.VIRTUAL_SECOND if inside_binary else image
                    directory = fixture.WORK if inside_work else GAME_DIR
                    self.assertTrue(self.before(image, SimpleNamespace(absolutePath=lambda: directory),
                                                fixture.PRIVATE))
                    if inside_binary or inside_work:
                        helper, tool = self.helper(image, virtual, fixture.VIRTUAL_WORK if inside_work else GAME_DIR)
                        self.assertEqual(self.state()["tracking"], "virtualized_tool")
                        self.terminate(helper, tool)
                        self.finished(fixture.MO2, 0)
                    else:
                        tool = self.observer.spawn(20, self.observer.owner_pid, image)
                        self.assertEqual(self.state()["tracking"], "direct_tool")
                        self.observer.exit(tool)
                        self.finished(image, 0)
                    self.assertFalse(self.guard)
                    self.assertNotIn(fixture.PRIVATE, repr(self.guard.__dict__))
