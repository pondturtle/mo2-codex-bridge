"""Offline process-generation regressions for direct-tool and SKSE guards."""

import unittest

from mo2_codex_bridge.running_apps import RunningApplications
from test_command_wrapper import CommandObserver
from test_direct_tool_guard import DYNDOLOD, LODGEN
from test_skse_exit import FakeGame, GAME, LOADER, OTHER, TICKS


class GenerationObserver(CommandObserver):
    """Expose fictional boot-relative births for the expected process generation."""

    def __init__(self):
        super().__init__()
        self.birth_denied = set()
        self.boot_ids = {}
        self.birth_probes = []

    def _birth(self, process):
        if process.sequence in self.birth_denied:
            raise PermissionError("Fictional process birth unavailable")
        return self.boot_ids.get(process.sequence, 7), process.created - TICKS + 100000

    def birth_stamp(self, pid, sequence):
        self.birth_probes.append((pid, sequence))
        process = self.live.get(pid)
        if process is None or process.sequence != sequence:
            return None
        return self._birth(process)

    def pinned_birth(self, handle):
        return self._birth(handle.instance)

    def interrupt_clock(self):
        return self.now - TICKS + 100000

    def steam_executable(self):
        return None


class GuardPidReuseTests(unittest.TestCase):
    def setUp(self):
        self.observer = GenerationObserver()
        self.guard = RunningApplications(observer=self.observer, mo2_version="2.5.2")
        self.guard.managed_game = FakeGame
        self.desktop = self.observer.spawn(5, 0, OTHER)

    def start_tool(self):
        self.guard.starting(DYNDOLOD)
        root = self.observer.spawn(20, self.observer.owner_pid, DYNDOLOD)
        self.assertTrue(bool(self.guard))
        return root

    def start_skse(self):
        self.guard.starting(LOADER)
        loader = self.observer.spawn(20, self.observer.owner_pid, LOADER)
        self.assertTrue(bool(self.guard))
        game = self.observer.spawn(21, loader.pid, GAME)
        self.assertTrue(bool(self.guard))
        launch, = self.guard.describe()["launches"]
        self.assertEqual({item["pid"] for item in launch["instances"]}, {loader.pid, game.pid})
        return loader, game

    def assert_held_by(self, worker):
        self.assertTrue(bool(self.guard), "The surviving worker must hold the write guard")
        launch, = self.guard.describe()["launches"]
        self.assertEqual(launch["pending_attempts"], 0)
        self.assertEqual(launch["instances"], [])
        self.assertEqual(launch["completion_state"], "checking_survivors")
        self.assertIn(worker.pid, [item["pid"] for item in launch["completion_survivor_details"]])

    def assert_cleared_with_background_open(self, *background):
        self.assertFalse(bool(self.guard))
        self.assertEqual(self.guard.describe()["launches"], [])
        for process in background:
            self.assertIsNone(process.ended)
        self.assertTrue(all(handle.closed and handle.close_calls == 1 for handle in self.observer.handles))

    def finish_skse(self, loader, game):
        self.observer.exit(loader)
        self.observer.exit(game)
        self.guard.finished(LOADER, 0)

    def finish_tool_with_unseen_reused_parent(self, *, delay_worker_visibility):
        root = self.start_tool()
        intermediary = self.observer.spawn(30, root.pid, OTHER)
        worker = self.observer.spawn(31, intermediary.pid, LODGEN)
        self.observer.exit(intermediary)
        replacement = self.observer.spawn(intermediary.pid, self.desktop.pid, OTHER)
        self.assertGreater(replacement.created, worker.created)
        # These exact generations were created between guard samples. One
        # trace additionally delays the older worker's first visible row.
        if delay_worker_visibility:
            del self.observer.live[worker.pid]
            self.assertTrue(bool(self.guard))
            self.observer.live[worker.pid] = worker
        self.observer.exit(root)
        self.guard.finished(DYNDOLOD, 0)
        return worker, replacement

    def test_unseen_tool_intermediary_pid_reused_before_first_worker_sample(self):
        worker, replacement = self.finish_tool_with_unseen_reused_parent(delay_worker_visibility=False)
        self.assert_held_by(worker)
        self.observer.exit(worker)
        self.assert_cleared_with_background_open(replacement)

    def test_younger_replacement_seen_before_older_worker_cannot_be_its_parent(self):
        worker, replacement = self.finish_tool_with_unseen_reused_parent(delay_worker_visibility=True)
        self.assert_held_by(worker)
        self.observer.exit(worker)
        self.assert_cleared_with_background_open(replacement)

    def test_younger_replacement_does_not_hide_workers_next_descendant(self):
        worker, replacement = self.finish_tool_with_unseen_reused_parent(delay_worker_visibility=False)
        self.assert_held_by(worker)
        descendant = self.observer.spawn(32, worker.pid, OTHER)
        self.observer.exit(worker)
        self.assert_held_by(descendant)
        self.observer.exit(descendant)
        self.assert_cleared_with_background_open(replacement)

    def test_true_new_desktop_child_clears_after_identical_reuse_pattern(self):
        root = self.start_tool()
        intermediary = self.observer.spawn(30, root.pid, OTHER)
        self.observer.exit(intermediary)
        replacement = self.observer.spawn(intermediary.pid, self.desktop.pid, OTHER)
        desktop_child = self.observer.spawn(31, replacement.pid, LODGEN)
        self.assertLess(replacement.created, desktop_child.created)
        self.observer.exit(root)
        self.guard.finished(DYNDOLOD, 0)
        self.assert_cleared_with_background_open(replacement, desktop_child)

    def new_desktop_branch_during_tool(self, *, same_tick=False):
        root = self.start_tool()
        parent = self.observer.spawn(30, self.desktop.pid, OTHER)
        child = self.observer.spawn(31, parent.pid, LODGEN,
                                    created=parent.created if same_tick else None)
        return root, parent, child

    def test_direct_birth_denial_blocks_until_parent_order_is_verified(self):
        root, parent, child = self.new_desktop_branch_during_tool()
        self.observer.birth_denied.add(parent.sequence)
        self.observer.exit(root)
        self.guard.finished(DYNDOLOD, 0)
        self.assert_held_by(child)
        self.assertIn((parent.pid, parent.sequence), self.observer.birth_probes)
        self.observer.birth_denied.remove(parent.sequence)
        self.assert_cleared_with_background_open(parent, child)

    def test_direct_equal_birth_ticks_hold_until_child_exits(self):
        root, parent, child = self.new_desktop_branch_during_tool(same_tick=True)
        self.observer.exit(root)
        self.guard.finished(DYNDOLOD, 0)
        self.assert_held_by(child)
        self.observer.exit(child)
        self.assert_cleared_with_background_open(parent)

    def test_direct_births_from_different_boots_cannot_clear_the_child(self):
        root, parent, child = self.new_desktop_branch_during_tool()
        self.observer.boot_ids[parent.sequence] = 8
        self.observer.exit(root)
        self.guard.finished(DYNDOLOD, 0)
        self.assert_held_by(child)
        self.observer.exit(child)
        self.assert_cleared_with_background_open(parent)

    def test_direct_stable_baseline_desktop_activity_needs_no_birth_probes(self):
        parent = self.observer.spawn(8, self.desktop.pid, OTHER)
        root = self.start_tool()
        background = [self.observer.spawn(pid, parent.pid, OTHER) for pid in range(50, 82)]
        self.observer.exit(root)
        self.guard.finished(DYNDOLOD, 0)
        self.assert_cleared_with_background_open(*background)
        self.assertEqual(self.observer.birth_probes, [])

    def test_prelaunch_stale_parent_pid_does_not_link_to_recycled_mo2(self):
        old_owner = self.observer.live[self.observer.owner_pid]
        old_child = self.observer.spawn(8, old_owner.pid, OTHER)
        self.observer.exit(old_owner)
        owner = self.observer.spawn(old_owner.pid, self.desktop.pid, old_owner.executable)
        self.assertLess(old_child.created, owner.created)
        baseline_descendant = self.observer.spawn(9, old_child.pid, OTHER)
        loader, game = self.start_skse()
        unrelated = self.observer.spawn(31, baseline_descendant.pid, OTHER)
        self.finish_skse(loader, game)
        self.assert_cleared_with_background_open(old_child, baseline_descendant, unrelated)

    def test_departed_prelaunch_branch_keeps_proof_it_predated_recycled_mo2(self):
        events = []
        self.guard._on_skse_event = events.append
        old_owner = self.observer.live[self.observer.owner_pid]
        old_child = self.observer.spawn(8, old_owner.pid, OTHER)
        self.observer.exit(old_owner)
        owner = self.observer.spawn(old_owner.pid, self.desktop.pid, old_owner.executable)
        loader, game = self.start_skse()
        unrelated = self.observer.spawn(31, old_child.pid, OTHER)
        # The whole spawn/exit happens between samples. Birth evidence for
        # the former parent is no longer obtainable when the guard finishes.
        self.observer.exit(old_child)
        self.finish_skse(loader, game)
        self.assert_cleared_with_background_open(unrelated)
        self.assertEqual(events[-1]["baseline_owner_exclusions"], [{
            "pid": old_child.pid, "sequence": old_child.sequence,
            "parent_pid": owner.pid, "parent_sequence": owner.sequence,
            "boot_id": 7, "birth_interrupt_time": self.observer._birth(old_child)[1],
            "parent_birth_interrupt_time": self.observer._birth(owner)[1],
        }])

    def test_verified_prelaunch_mo2_child_still_links_new_survivor(self):
        owner_child = self.observer.spawn(8, self.observer.owner_pid, OTHER)
        loader, game = self.start_skse()
        worker = self.observer.spawn(31, owner_child.pid, OTHER)
        self.finish_skse(loader, game)
        self.assert_held_by(worker)
        self.observer.exit(worker)
        self.assert_cleared_with_background_open(owner_child)

    def test_unavailable_prelaunch_parent_evidence_preserves_uncertainty(self):
        old_owner = self.observer.live[self.observer.owner_pid]
        child = self.observer.spawn(8, old_owner.pid, OTHER)
        self.observer.exit(old_owner)
        self.observer.spawn(old_owner.pid, self.desktop.pid, old_owner.executable)
        self.observer.birth_denied.add(child.sequence)
        loader, game = self.start_skse()
        worker = self.observer.spawn(31, child.pid, OTHER)
        self.finish_skse(loader, game)
        self.assert_held_by(worker)
        self.observer.exit(worker)
        self.assert_cleared_with_background_open(child)

    def test_skse_collects_owner_baseline_proof_without_probing_other_branches(self):
        old_owner = self.observer.live[self.observer.owner_pid]
        active_branch = self.observer.spawn(8, old_owner.pid, OTHER)
        idle_branch = self.observer.spawn(9, old_owner.pid, OTHER)
        self.observer.exit(old_owner)
        owner = self.observer.spawn(old_owner.pid, self.desktop.pid, old_owner.executable)
        loader, game = self.start_skse()
        self.assertEqual(self.observer.birth_probes, [(owner.pid, owner.sequence),
                                                     (active_branch.pid, active_branch.sequence),
                                                     (idle_branch.pid, idle_branch.sequence)])
        orphan_branch_child = self.observer.spawn(31, active_branch.pid, OTHER)
        desktop_parent = self.observer.spawn(40, self.desktop.pid, OTHER)
        desktop_child = self.observer.spawn(41, desktop_parent.pid, OTHER)
        self.finish_skse(loader, game)
        self.assert_cleared_with_background_open(active_branch, idle_branch, orphan_branch_child,
                                                desktop_parent, desktop_child)
        self.assertEqual(len(self.observer.birth_probes), 3)

    def test_departed_prelaunch_branch_with_unknown_birth_stays_guarded(self):
        old_owner = self.observer.live[self.observer.owner_pid]
        old_child = self.observer.spawn(8, old_owner.pid, OTHER)
        self.observer.exit(old_owner)
        self.observer.spawn(old_owner.pid, self.desktop.pid, old_owner.executable)
        self.observer.birth_denied.add(old_child.sequence)
        loader, game = self.start_skse()
        worker = self.observer.spawn(31, old_child.pid, OTHER)
        self.observer.exit(old_child)
        self.finish_skse(loader, game)
        self.assert_held_by(worker)
        self.observer.exit(worker)
        self.assert_cleared_with_background_open()
