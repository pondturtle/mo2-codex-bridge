"""Offline MO2 callback and generation controls. No game, tool or listener."""

import ctypes
import ntpath
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_bridge
from mo2_codex_bridge import launch_command
from mo2_codex_bridge.running_apps import RunningApplications, WindowsProcessObserver
from test_04rc4_panel import load_plugin
from test_direct_tool_guard import DYNDOLOD, MO2, SSEEDIT, TEXGEN
from test_skse_exit import FakeGame, GAME, GAME_DIR, LOADER, OTHER
from test_virtualized_tool_guard import (
    DATA, MODS, PANDORA, SECOND_TOOL, VIRTUAL_PANDORA, VIRTUAL_SECOND, VirtualizedObserver,
)


WORK = MODS + r"\Work Mod\tools\resources"
VIRTUAL_WORK = DATA + r"\tools\resources"
PRIVATE = "--fixture-arguments-never-retained"


class TrackingFixture(unittest.TestCase):
    def setUp(self):
        self.reset()

    def reset(self):
        self.observer = VirtualizedObserver()
        self.observer.steam_executable = Mock(side_effect=OSError("No fixture Steam client"))
        self.guard = RunningApplications(observer=self.observer, mo2_version="2.5.2")
        self.guard.mods_path = lambda: MODS
        self.guard.game_data_path = lambda: DATA

    def plugin(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        plugin = load_plugin(root)
        plugin.RunningApplications.return_value = self.guard
        self.extender_type = plugin.mobase.ScriptExtender = object()
        self.native = Mock()
        self.native.modsPath.return_value = MODS.replace("\\", "/") + "/"
        self.game = FakeGame()
        self.game.binaryName = Mock(return_value="SkyrimSE.exe")
        self.game.dataDirectory = Mock(return_value=SimpleNamespace(absolutePath=lambda: DATA))
        self.native.managedGame.return_value = self.game
        self.extender = SimpleNamespace(loaderName=Mock(return_value="skse64_loader.exe"),
                                        loaderPath=Mock(return_value=Path(LOADER)))
        self.feature = self.native.gameFeatures.return_value.gameFeature
        self.feature.return_value = self.extender
        self.owner = plugin.BridgePlugin()
        self.assertTrue(self.owner.init(self.native))
        self.before = self.native.onAboutToRun.call_args.args[0]
        self.finished = self.native.onFinishedRun.call_args.args[0]

    def helper(self, path=SSEEDIT, virtual=SSEEDIT, cwd=VIRTUAL_WORK):
        helper = self.observer.spawn(20, self.observer.owner_pid, MO2)
        helper.command = (MO2, "launch", cwd, virtual)
        return helper, self.observer.spawn(21, helper.pid, path)

    def terminate(self, helper, tool, code=0):
        for process in (tool, helper):
            process.exit_code = code
            self.observer.exit(process)

    def state(self):
        row, = self.guard.describe()["launches"]
        return row

    def blocked(self):
        self.assertTrue(self.guard)
        self.assertEqual(self.state()["completion_state"], "restart_required")


class WorkingDirectoryTests(TrackingFixture):
    def test_external_binary_with_virtual_directory_allows_a_real_fixture_write_only_after_worker_exit(self):
        fixture = test_bridge.BridgeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        fixture.ops.running = self.guard
        path = fixture.root / "mods/A/options.ini"
        original = b"[Fixture]\r\nstate=old\r\n"
        changed = b"[Fixture]\r\nstate=new\r\n"
        path.write_bytes(original)
        params = dict(mod="A", path="options.ini", expected_sha256=test_bridge.digest(original),
                      text=changed.decode("ascii"))
        self.plugin()
        self.assertTrue(self.before(SSEEDIT, SimpleNamespace(absolutePath=lambda: WORK), PRIVATE))
        helper, child = self.helper()
        worker = self.observer.spawn(22, child.pid, OTHER)
        self.assertTrue(self.guard)
        self.terminate(helper, child)
        self.finished(MO2, 0)
        with self.assertRaisesRegex(ValueError, "Close the game") as blocked:
            fixture.change("write_config", **params)
        self.assertEqual(blocked.exception.bridge_failure["phase"], "preflight")
        self.assertFalse(blocked.exception.bridge_failure["changes_may_have_occurred"])
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((fixture.ops.data / "backups").exists())
        self.observer.exit(worker)
        self.assertFalse(self.guard)
        receipt = fixture.change("write_config", **params)
        self.assertEqual(path.read_bytes(), changed)
        fixture.change("restore_config", backup_id=receipt["backup_id"])
        self.assertEqual(path.read_bytes(), original)

    def test_registered_callback_maps_each_path_independently_and_checks_the_physical_child(self):
        self.plugin()
        for path, target, wd, expected in (
            (SSEEDIT, SSEEDIT, WORK, VIRTUAL_WORK),
            (SSEEDIT, SSEEDIT, MODS + r"\Only Mod", DATA),
            (SECOND_TOOL, VIRTUAL_SECOND, GAME_DIR, GAME_DIR),
            (SECOND_TOOL, VIRTUAL_SECOND, WORK, VIRTUAL_WORK),
            (PANDORA, VIRTUAL_PANDORA, MODS + r"\Pandora Test Fixture", DATA),
        ):
            with self.subTest(path=path, directory=wd):
                qdir = SimpleNamespace(absolutePath=Mock(return_value=wd.replace("\\", "/")))
                self.assertTrue(self.before(path, qdir, PRIVATE))
                qdir.absolutePath.assert_called_once_with()
                helper, child = self.helper(path, target, expected.upper())
                record = self.state()
                self.assertEqual(record["tracking"], "virtualized_tool")
                self.assertEqual([x["pid"] for x in record["instances"]], [helper.pid, child.pid])
                self.assertNotIn(PRIVATE, repr((record, self.guard.__dict__)))
                self.terminate(helper, child, 7)
                self.finished(MO2, 7)
                self.assertFalse(self.guard)
        self.assertTrue(all(h.close_calls == 1 for h in self.observer.handles))

    def test_registered_callback_keeps_sibling_directory_direct_without_reading_data(self):
        self.plugin()
        qdir = SimpleNamespace(absolutePath=lambda: MODS + r"-Other\A")
        self.assertTrue(self.before(SSEEDIT, qdir, PRIVATE))
        tool = self.observer.spawn(20, self.observer.owner_pid, SSEEDIT)
        self.assertEqual(self.state()["tracking"], "direct_tool")
        self.game.dataDirectory.assert_not_called()
        self.observer.exit(tool)
        self.finished(SSEEDIT, 0)
        self.assertFalse(self.guard)

    def test_wrong_directory_never_confirms_an_otherwise_exact_helper(self):
        self.plugin()
        self.before(PANDORA, SimpleNamespace(absolutePath=lambda: WORK), PRIVATE)
        helper, child = self.helper(PANDORA, VIRTUAL_PANDORA, DATA)
        self.assertEqual(self.state()["missing_launch_evidence"], ["mo2_helper"])
        self.terminate(helper, child)
        self.finished(MO2, 0)
        self.blocked()

    def test_legacy_callback_cannot_infer_a_wrapped_working_directory(self):
        self.plugin()
        self.assertTrue(self.before(PANDORA))
        helper, child = self.helper(PANDORA, VIRTUAL_PANDORA, DATA)
        self.assertTrue(self.guard)
        self.terminate(helper, child)
        self.finished(MO2, 0)
        self.assertTrue(self.guard)
        self.assertFalse(self.state()["callback_exit_evidence"])

    def test_ambiguous_or_unavailable_directory_never_becomes_a_direct_launch(self):
        for wd in ("relative", r"C:\fixture\mods\A\..\B", r"\fixture\mods\A", "C:\\A\\bad.",
                   SimpleNamespace(absolutePath=Mock(side_effect=RuntimeError(PRIVATE)))):
            with self.subTest(path=type(wd)):
                self.reset()
                self.plugin()
                self.before(SSEEDIT, wd, PRIVATE)
                tool = self.observer.spawn(20, self.observer.owner_pid, SSEEDIT)
                self.assertTrue(self.guard)
                self.observer.exit(tool)
                self.finished(SSEEDIT, 0)
                self.blocked()
                self.assertNotIn(PRIVATE, repr(self.guard.describe()))

    def test_only_the_exact_native_prefix_is_accepted(self):
        prefix = f'"{MO2}" launch "{VIRTUAL_WORK}" "{SSEEDIT}"'
        self.assertEqual(launch_command._launch_arguments(prefix + " " + PRIVATE),
                         (MO2, "launch", VIRTUAL_WORK, SSEEDIT))
        for command in (prefix.replace(" launch ", "  launch "), prefix.replace(" launch ", "\tlaunch "),
                        prefix.replace(VIRTUAL_WORK, VIRTUAL_WORK + "\\"), prefix + "other.exe",
                        prefix.replace("launch", '"launch"'), prefix.replace(VIRTUAL_WORK, "")):
            with self.subTest(command=command):
                self.assertIsNone(launch_command._launch_arguments(command))


class CompletionTests(TrackingFixture):
    def waiting(self):
        self.guard.starting(PANDORA)
        helper, child = self.helper(PANDORA, VIRTUAL_PANDORA, DATA)
        worker = self.observer.spawn(22, child.pid, OTHER)
        self.assertTrue(self.guard)
        self.terminate(helper, child)
        self.guard.finished(MO2, 0)
        self.assertEqual(self.state()["completion_state"], "checking_survivors")
        return helper, child, worker

    def test_duplicate_helper_finish_after_both_exits_cannot_be_recovered_by_worker_exit(self):
        _, _, worker = self.waiting()
        self.guard.finished(MO2, 0)
        self.observer.exit(worker)
        self.blocked()
        self.assertEqual(len(self.state()["callback_exit_evidence"]), 2)

    def test_overlapping_helper_with_a_previous_survivor_has_no_unique_finish(self):
        _, _, worker = self.waiting()
        self.guard.starting(SECOND_TOOL)
        helper, child = self.helper(SECOND_TOOL, VIRTUAL_SECOND, ntpath.dirname(VIRTUAL_SECOND))
        self.assertTrue(self.guard)
        self.terminate(helper, child)
        self.guard.finished(MO2, 0)
        self.observer.exit(worker)
        rows = self.guard.describe()["launches"]
        self.assertEqual([r["completion_state"] for r in rows], ["restart_required"] * 2)

    def test_helper_and_direct_mo2_callback_collision_rejects_both_identities(self):
        self.guard.starting(MO2)
        self.guard.starting(PANDORA)
        helper, child = self.helper(PANDORA, VIRTUAL_PANDORA, DATA)
        self.assertTrue(self.guard)
        self.terminate(helper, child)
        self.guard.finished(MO2, 0)
        self.guard.finished(MO2, 0)
        rows = self.guard.describe()["launches"]
        self.assertEqual([r["completion_state"] for r in rows], ["restart_required"] * 2)
        self.assertTrue(all(h.close_calls == 1 for h in self.observer.handles))

    def test_helper_and_tool_exit_proofs_are_checked_after_callback(self):
        for role, field in ((0, "exit_code"), (1, "exit_code"), (1, "ended")):
            with self.subTest(role=role, field=field):
                self.reset()
                helper, child, worker = self.waiting()
                setattr((helper, child)[role], field, 7)
                self.observer.exit(worker)
                self.blocked()
                self.assertTrue(all(h.close_calls == 1 for h in self.observer.handles))

    def test_missing_live_child_cannot_be_rehabilitated_at_finish(self):
        self.guard.starting(PANDORA)
        helper, child = self.helper(PANDORA, VIRTUAL_PANDORA, DATA)
        self.assertTrue(self.guard)
        self.observer.live.pop(child.pid)
        self.assertTrue(self.guard)
        self.terminate(helper, child)
        self.guard.finished(MO2, 0)
        self.blocked()

    def test_nested_callback_during_a_final_observation_cannot_lose_the_new_guard(self):
        self.guard.starting(SSEEDIT)
        root = self.observer.spawn(20, self.observer.owner_pid, SSEEDIT)
        self.assertTrue(self.guard)
        self.observer.exit(root)
        original = self.observer.identities

        def reenter():
            rows = original()
            self.observer.identities = original
            self.guard.starting(SSEEDIT)
            return rows

        self.observer.identities = reenter
        self.guard.finished(SSEEDIT, 0)
        self.assertTrue(self.guard)
        self.assertIn("callback", self.guard.describe()["uncertainty"] or "")
        self.assertTrue(all(h.close_calls == 1 for h in self.observer.handles))

    def test_foreign_thread_cannot_observe_handles_or_call_the_organizer(self):
        self.plugin()
        self.before(SSEEDIT, GAME_DIR, PRIVATE)
        root = self.observer.spawn(20, self.observer.owner_pid, SSEEDIT)
        self.assertTrue(self.guard)
        self.observer.exit(root)
        self.observer.calls.clear()
        with ThreadPoolExecutor(1) as pool:
            self.assertFalse(pool.submit(self.before, LOADER, GAME_DIR, PRIVATE).result(timeout=5))
            self.assertTrue(pool.submit(bool, self.guard).result(timeout=5))
            pool.submit(self.guard.poll).result(timeout=5)
            pool.submit(self.finished, SSEEDIT, 0).result(timeout=5)
        self.native.managedGame.assert_not_called()
        self.assertFalse(self.observer.calls)
        self.assertTrue(self.guard)
        self.assertIn("callback", self.guard.describe()["uncertainty"] or "")


class NativeDeclarationTests(TrackingFixture):
    def run_pair(self, parent=1):
        self.assertTrue(self.before(LOADER, GAME_DIR, PRIVATE))
        root = self.observer.spawn(20, parent, LOADER)
        child = self.observer.spawn(21, root.pid, GAME)
        self.assertTrue(self.guard)
        self.terminate(root, child)
        self.finished(LOADER, 0)

    def test_registered_callback_uses_native_pair_and_independent_process_proof(self):
        self.plugin()
        self.run_pair()
        self.game.binaryName.assert_called_once_with()
        self.feature.assert_called_once_with(self.extender_type)
        self.extender.loaderName.assert_called_once_with()
        self.extender.loaderPath.assert_called_once_with()
        self.assertFalse(self.guard, self.guard.describe())

    def test_conflicting_native_data_cannot_grant_the_skse_exception(self):
        for field, value in (("binaryName", "OtherGame.exe"), ("binaryName", r"..\SkyrimSE.exe"),
                             ("loaderName", "other.exe"), ("loaderName", None),
                             ("loaderPath", r"C:\Other\skse64_loader.exe"),
                             ("loaderPath", GAME_DIR + r"\A\..\skse64_loader.exe"),
                             ("feature", None), ("feature", object())):
            with self.subTest(field=field, value=value):
                self.reset()
                self.plugin()
                if field == "feature":
                    self.feature.return_value = value
                else:
                    getattr(self.game if field == "binaryName" else self.extender, field).return_value = value
                self.run_pair()
                self.assertTrue(self.guard)
                self.assertEqual(self.state()["tracking"], "path_only")

    def test_native_lookup_failure_retains_the_guard_without_leaking_arguments(self):
        self.plugin()
        self.feature.side_effect = RuntimeError(PRIVATE)
        self.run_pair()
        self.assertTrue(self.guard)
        self.assertNotIn(PRIVATE, repr(self.guard.describe()))

    def test_exact_native_paths_do_not_prove_a_loader_spawned_by_another_parent(self):
        self.plugin()
        parent = self.observer.spawn(19, 0, OTHER)
        self.run_pair(parent.pid)
        self.blocked()

    def fast_pair(self, parent=1):
        self.assertTrue(self.before(LOADER, GAME_DIR, PRIVATE))
        root = self.observer.spawn(20, parent, LOADER)
        game = self.observer.spawn(21, root.pid, GAME)
        self.observer.retained[root.pid] = root
        self.observer.exit(root)
        return root, game

    def finish_fast_pair(self, game):
        self.assertTrue(self.guard)
        self.observer.exit(game)
        self.finished(LOADER, 0)
        self.assertTrue(all(h.close_calls == 1 for h in self.observer.handles))

    def test_retained_fast_loader_needs_the_actual_mo2_parent(self):
        for owner in (1, 19, None, True):
            with self.subTest(owner=owner):
                self.reset()
                self.plugin()
                self.observer.spawn(19, 0, OTHER)
                _, game = self.fast_pair(owner)
                self.finish_fast_pair(game)
                if type(owner) is int and owner == self.observer.owner_pid:
                    self.assertFalse(self.guard)
                else:
                    self.blocked()
                    self.assertIn("parent", self.state()["observation_error"])

    def test_unavailable_retained_parent_fails_closed_even_after_both_exits(self):
        self.plugin()
        _, game = self.fast_pair()
        self.observer.pinned_parent = Mock(side_effect=PermissionError("parent unavailable"))
        self.finish_fast_pair(game)
        self.blocked()
        self.assertIn("parent unavailable", self.state()["observation_error"])

    def test_generation_parent_contradiction_blocks_current_and_earlier_loader_evidence(self):
        for earlier in (False, True):
            with self.subTest(earlier=earlier):
                self.reset()
                self.plugin()
                before = self.observer.snapshot()
                root, game = self.fast_pair()
                rows = self.observer.identities()
                rows[root.pid] = (19, root.sequence)
                with patch.object(self.observer, "identities", return_value=rows):
                    if earlier:
                        self.observer.snapshot_override = before
                    self.assertTrue(self.guard)
                self.observer.snapshot_override = None
                self.finish_fast_pair(game)
                self.blocked()
                self.assertIn("ancestry", self.state()["observation_error"])

    def test_retained_parent_query_validates_status_length_pid_and_same_handle(self):
        process = SimpleNamespace(pid=20, handle=123)
        observer = object.__new__(WindowsProcessObserver)
        self.assertTrue(hasattr(observer, "pinned_parent"))
        for status, length, pid, parent in ((0, 0, 20, 1), (-1, 0, 20, 1), (0, -1, 20, 1),
                                            (0, 1, 20, 1), (0, 0, 21, 1), (0, 0, 20, 0)):
            with self.subTest(status=status, length=length, pid=pid, parent=parent):
                def query(handle, kind, output, size, used):
                    self.assertEqual((handle, kind), (123, 0))
                    words = (ctypes.c_size_t * 6)(0, 0, 0, 0, pid, parent)
                    self.assertEqual(size, ctypes.sizeof(words))
                    ctypes.memmove(output, words, size)
                    ctypes.cast(used, ctypes.POINTER(ctypes.c_ulong))[0] = size + length
                    return status

                observer._query_process = query
                if not status and not length and pid == process.pid and parent:
                    self.assertEqual(observer.pinned_parent(process), 1)
                else:
                    with self.assertRaisesRegex(ValueError, "parent"):
                        observer.pinned_parent(process)


class InventoryTests(TrackingFixture):
    def concurrent(self):
        self.tools = []
        for index, path in enumerate((SSEEDIT, DYNDOLOD, TEXGEN)):
            self.guard.starting(path)
            self.tools.append(self.observer.spawn(20 + index, self.observer.owner_pid, path))
        self.assertEqual(self.observer.calls.count("identities"), 3)
        self.observer.calls.clear()

    def test_a_poll_shares_only_the_two_inventories_and_keeps_each_pin(self):
        self.concurrent()
        self.guard.poll()
        self.assertEqual(self.observer.calls.count("identities"), 1)
        self.assertEqual(self.observer.calls.count("snapshot"), 1)
        self.assertEqual([h.pid for h in self.observer.handles], [20, 21, 22])
        self.observer.calls.clear()
        self.assertTrue(self.guard)
        self.assertEqual(self.observer.calls.count("identities"), 3)
        self.observer.calls.clear()
        self.guard.describe()
        self.assertEqual(self.observer.calls.count("identities"), 3)
        self.observer.calls.clear()
        for tool in self.tools:
            self.observer.exit(tool)
            self.guard.finished(tool.executable, 0)
        self.assertEqual(self.observer.calls.count("identities"), 3)
        self.assertFalse(self.guard)
        self.assertTrue(all(h.close_calls == 1 for h in self.observer.handles))

    def test_next_poll_detects_a_replaced_pid_and_does_not_clear_other_guards(self):
        self.concurrent()
        with patch("mo2_codex_bridge.running_apps.time.monotonic", side_effect=[1000, 1001]):
            self.guard.poll()
            old = self.tools.pop()
            self.observer.exit(old)
            self.observer.spawn(old.pid, self.observer.owner_pid, old.executable)
            self.guard.poll()
        self.assertEqual(self.observer.calls.count("identities"), 2)
        self.assertTrue(self.guard)
        self.assertEqual([r["completion_state"] for r in self.guard.describe()["launches"]],
                         ["tracking", "tracking", "restart_required"])

    def test_shared_scan_failure_never_turns_into_absence_or_a_retry_with_different_rows(self):
        for field in ("identities", "snapshot"):
            with self.subTest(field=field):
                self.reset()
                self.concurrent()
                setattr(self.observer, field + "_error", PermissionError("fixture refusal"))
                self.guard.poll()
                setattr(self.observer, field + "_error", None)
                self.assertEqual(self.observer.calls.count(field), 1)
                self.assertTrue(self.guard)
                self.assertEqual([r["completion_state"] for r in self.guard.describe()["launches"]],
                                 ["restart_required"] * 3)

    def test_completion_poll_does_not_reuse_an_active_tool_inventory(self):
        self.concurrent()
        self.guard.poll()
        worker = self.observer.spawn(50, self.tools[-1].pid, OTHER)
        self.observer.exit(self.tools[-1])
        self.guard.finished(TEXGEN, 0)
        self.observer.calls.clear()
        with patch("mo2_codex_bridge.running_apps.time.monotonic", return_value=self.guard._last_poll + 1):
            self.guard.poll()
        self.assertEqual(self.observer.calls.count("identities"), 2)
        row = self.guard.describe()["launches"][-1]
        self.assertEqual(row["completion_state"], "checking_survivors")
        self.assertEqual(row["completion_survivor_details"][0]["pid"], worker.pid)


class RetainedChild(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows process observation')
    def test_retained_parent_on_real_exited_disposable_child(self):
        import subprocess
        import sys
        observer = WindowsProcessObserver()
        # Pin the child before releasing it. The retained handle still has
        # only query and synchronization rights. No machine enumeration.
        with subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import sys; sys.stdin.read(1)'],
                              stdin=subprocess.PIPE, executable=sys.executable) as child:
            pinned = observer.pin(child.pid)
            try:
                self.assertEqual(observer.pinned_parent(pinned), os.getpid())
                child.communicate(input=b'x', timeout=30)
                self.assertEqual(child.returncode, 0)
                self.assertIsNotNone(pinned.exit_time())
                self.assertEqual(observer.pinned_parent(pinned), os.getpid())
            finally:
                pinned.close()
