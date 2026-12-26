"""Cross-surface contracts, including the first MO2 callback before a request."""
from unittest.mock import Mock
import unittest

import mcp_server
import test_04rc4_panel as panel
import test_051_le as modes


class Startup(unittest.TestCase):
    def test_registration_precedes_listener_and_optional_game_queries(self):
        fixture = panel.PanelTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        organizer = fixture.organizer
        organizer.onAboutToRun.assert_called_once()
        organizer.onFinishedRun.assert_called_once()
        self.assertFalse(fixture.session.exists())
        self.assertTrue(fixture.run('Fixture.exe'))
        fixture.owner.ops.running.starting.assert_called_once_with('Fixture.exe', None)
        fixture.start(fixture.window)
        organizer.managedGame.assert_not_called()
        organizer.gameFeatures.assert_not_called()
        self.assertTrue(fixture.session.exists())


class Transitions(unittest.TestCase):
    setUp = modes.SkyrimModes.setUp
    tearDown = modes.SkyrimModes.tearDown
    select = modes.SkyrimModes.select
    saved = modes.SkyrimModes.saved

    def test_status_permissions_survive_compaction_and_never_grant_game_support(self):
        self.ops.permission_probe = lambda: (True, False, False)
        self.ops.removal_policy_guard = lambda: True
        self.organizer.gameFeatures = Mock(side_effect=AssertionError)
        for le, mode, supported in ((False, 'PluginsTxt', True), (True, 'PluginsTxt', False),
                                    (False, 'FileTime', False), (False, None, False),
                                    (False, 'PluginsTxt', True)):
            self.select(le=le, mode=mode)
            status = self.ops.dispatch('status', {})
            compact = mcp_server._read_reply('status', status, True)
            self.assertNotIn('game_details', compact)
            self.assertTrue(compact['allow_changes'])
            self.assertTrue(compact['allow_permanent_removal'])
            self.assertIs(compact['effective_permanent_removal'], supported)
            self.assertEqual('game_write_blocker' in compact, not supported)
            self.assertEqual('game_write_blocked' in compact['removal_blockers'], not supported)
            self.assertEqual(self.game.loadOrderMechanism.call_count, int(not le))
            self.game.binaryName.assert_not_called()
            self.game.iniFiles.assert_not_called()
            self.ops.running.script_extender.assert_not_called()
            self.assertEqual(self.saved(), self.initial)
        self.organizer.gameFeatures.assert_not_called()
