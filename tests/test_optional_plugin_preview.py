"""Offline optional-plugin impact and connector tests."""
import json
import os
import tempfile
import unittest
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import mcp_server
from mo2_codex_bridge.operations import Operations


class PluginState(Enum):
    ACTIVE = 1
    INACTIVE = 0
    MISSING = 3


class OptionalPluginTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.data = self.root / "bridge"
        self.plugin = "Extra.esp"
        self.master = "Base.esm"
        self.live_child = "Live Child.esp"
        self.disabled_child = "Disabled Child.esp"
        self.names = [self.plugin, self.master, self.live_child, self.disabled_child]
        self.states = {name: PluginState.ACTIVE for name in self.names}
        self.states[self.master] = self.states[self.disabled_child] = PluginState.INACTIVE
        self.masters = {self.plugin: ["base.ESM", "Missing.esl"], self.master: [],
                        self.live_child: ["EXTRA.ESP"], self.disabled_child: [self.plugin]}
        self.plugins = Mock(spec=["pluginNames", "origin", "state", "masters", "priority", "loadOrder"])
        self.plugins.pluginNames.side_effect = lambda: list(self.names)
        self.plugins.origin.return_value = "Main Mod"
        self.plugins.state.side_effect = self.states.__getitem__
        self.plugins.masters.side_effect = self.masters.__getitem__
        self.game = Mock(spec=["primaryPlugins", "enabledPlugins", "dataDirectory"])
        self.game.enabledPlugins.return_value = []
        self.game.primaryPlugins.return_value = ["Game.esm"]
        self.game.dataDirectory.return_value.absolutePath.return_value = str(self.root / "Game/Data")
        self.organizer = Mock(spec=["appVersion", "profileName", "profilePath", "pluginList", "managedGame",
                                    "resolvePath", "getFileOrigins", "modList", "modsPath", "overwritePath"])
        self.organizer.appVersion.return_value.displayString.return_value = "2.5.2"
        self.live_locks = self.enterContext(patch("mo2_codex_bridge.plugin_order_locks.live_locked_names", return_value=()))
        (self.root / "profiles/Fixture").mkdir(parents=True)
        self.plugins.priority.side_effect = lambda name: self.names.index(name)
        self.plugins.loadOrder.side_effect = lambda name: ([n for n in self.names if self.states[n] == PluginState.ACTIVE].index(name)
                                                            if self.states[name] == PluginState.ACTIVE else -1)
        self.organizer.profileName.return_value = "Fixture"
        self.organizer.profilePath.return_value = str(self.root / "profiles/Fixture")
        self.organizer.pluginList.return_value = self.plugins
        self.organizer.managedGame.return_value = self.game
        self.organizer.modsPath.return_value = str(self.root / "mods")
        self.organizer.overwritePath.return_value = str(self.root / "overwrite")
        self.mod_list = self.organizer.modList.return_value
        self.mod_list.allMods.return_value = ["Main Mod", "Older Variant", "Overwrite"]
        self.mod_list.state.return_value = 1
        self.mod = self.mod_list.getMod.return_value
        self.mod.name.return_value = "Main Mod"
        self.mod.absolutePath.return_value = str(self.root / "mods/Main Mod")
        for flag in ("isForeign", "isOverwrite", "isBackup", "isSeparator"):
            getattr(self.mod, flag).return_value = False
        self.organizer.resolvePath.return_value = str(self.put("mods/Main Mod"))
        self.organizer.getFileOrigins.return_value = ["Main Mod", "Older Variant"]
        self.ops = Operations(self.organizer, SimpleNamespace(PluginState=PluginState,
                                                              ModState=SimpleNamespace(ACTIVE=1)),
                              self.data, Mock(side_effect=AssertionError("Read invoked a refresh")))

    def put(self, relative_folder):
        path = self.root / relative_folder / self.plugin
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"disposable witness for physical provider")
        return path

    def preview(self):
        return self.ops.dispatch("preview_optional_plugin", {"plugin": self.plugin})

    def test_exact_provider_alternatives_and_blocking_dependents_through_mcp(self):
        client = Mock()
        client.call.side_effect = lambda action, params, timeout: self.ops.dispatch(action, params)
        self.ops.running = {"SkyrimSE.exe"}
        request = {"method": "tools/call", "params": {"name": "mo2_inspect", "arguments": {
            "action": "preview_optional_plugin", "params": {"plugin": self.plugin}}}}
        response = mcp_server.dispatch(request, client)
        self.assertFalse(response["isError"])
        row = json.loads(response["content"][0]["text"])
        self.assertEqual(row["provider"]["status"], "observed")
        self.assertEqual(row["provider"]["reported_winner"], "Main Mod")
        self.assertEqual(row["provider"]["same_name_alternatives"], ["Older Variant"])
        self.assertEqual(row["active_dependents"], [self.live_child])
        self.assertEqual([master["state"] for master in row["masters"]], ["inactive", "absent"])
        self.assertTrue(row["active_dependent_evidence_complete"])
        self.assertEqual(row["deactivation"], {"status": "blocked", "blockers": ["active_dependents"]})
        self.assertFalse(self.data.exists())
        self.ops.refresh.assert_not_called()
        request["params"]["name"] = "mo2_change"
        with self.assertRaises(mcp_server.RPCError):
            mcp_server.dispatch(request, client)

    def test_primary_plugin_retains_block_even_with_no_active_dependents(self):
        self.states[self.live_child] = PluginState.INACTIVE
        self.game.primaryPlugins.return_value = [self.plugin.upper()]
        self.assertEqual(self.preview()["deactivation"]["blockers"], ["primary_game_plugin"])

    def test_nonprimary_game_enabled_plugin_is_blocked(self):
        self.states[self.live_child] = PluginState.INACTIVE
        self.game.enabledPlugins.return_value = [self.plugin.upper()]
        row = self.preview()
        self.assertTrue(row["force_enabled_by_game"])
        self.assertFalse(row["primary_game_plugin"])
        self.assertEqual(row["deactivation"]["blockers"], ["force_enabled_by_game"])

    def test_missing_game_enabled_evidence_is_unknown(self):
        self.states[self.live_child] = PluginState.INACTIVE
        self.game.enabledPlugins.side_effect = OSError()
        self.assertEqual(self.preview()["deactivation"]["status"], "unknown")

    def test_current_inactive_and_no_known_blocker_are_distinct(self):
        self.states[self.live_child] = PluginState.INACTIVE
        self.assertEqual(self.preview()["deactivation"]["status"], "no_known_plugin_list_blocker")
        self.states[self.plugin] = PluginState.INACTIVE
        self.assertEqual(self.preview()["deactivation"]["status"], "already_inactive")

    def test_existing_long_filename_is_accepted_by_exact_visible_spelling(self):
        long_name = "long" * 38 + ".esp"
        self.names = [long_name]
        self.plugin = long_name
        self.states[long_name] = PluginState.ACTIVE
        self.masters[long_name] = []
        self.organizer.resolvePath.return_value = str(self.put("mods/Main Mod"))
        row = self.preview()
        self.assertEqual(row["plugin"], long_name)
        self.assertEqual(row["provider"]["status"], "observed")

    def test_disabled_native_winner_is_not_verified_by_matching_disk_path(self):
        self.mod_list.state.return_value = 2
        row = self.preview()
        self.assertTrue(row["active"])
        self.assertEqual(row["provider"]["status"], "unknown")
        self.assertEqual(row["provider"]["reported_winner"], "Main Mod")
        self.assertIsNone(row["provider"]["same_name_alternatives"])
        self.assertIn("active provider", row["provider"]["reason"])
        self.mod_list.state.assert_called_once_with("Main Mod")

    def test_unicode_expansion_does_not_supply_an_absent_required_master(self):
        self.names.append("Strasse.esm")
        self.states["Strasse.esm"] = PluginState.ACTIVE
        self.masters["Strasse.esm"] = []
        self.masters[self.plugin] = ["Stra\u00dfe.esm"]
        self.assertEqual(self.preview()["masters"],
                         [{"name": "Stra\u00dfe.esm", "state": "absent"}])
        self.names.append("Stra\u00dfe.ESM")
        self.states["Stra\u00dfe.ESM"] = PluginState.INACTIVE
        self.masters["Stra\u00dfe.ESM"] = []
        self.assertEqual(self.preview()["masters"],
                         [{"name": "Stra\u00dfe.esm", "state": "inactive"}])

    def test_unknown_active_dependent_prevents_clear_assessment(self):
        self.states[self.live_child] = PluginState.MISSING
        row = self.preview()
        self.assertFalse(row["active_dependent_evidence_complete"])
        self.assertEqual(row["active_dependents"], [])
        self.assertEqual(row["deactivation"]["status"], "unknown")

    def test_unknown_master_result_does_not_guess_about_dependents(self):
        del self.masters[self.live_child]
        row = self.preview()
        self.assertFalse(row["active_dependent_evidence_complete"])
        self.assertEqual(row["deactivation"]["status"], "unknown")

    def test_ambiguous_origin_is_reported_as_unknown(self):
        self.organizer.getFileOrigins.return_value = ["Older Variant", "Main Mod"]
        row = self.preview()["provider"]
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["reported_winner"], "Older Variant")
        self.assertIsNone(row["same_name_alternatives"])

    def test_same_filename_from_another_folder_leaves_provider_unknown(self):
        wrong = self.put("mods/Older Variant")
        self.organizer.resolvePath.return_value = str(wrong)
        row = self.preview()
        self.assertEqual(row["provider"]["status"], "unknown")
        self.assertEqual(row["provider"]["reported_winner"], "Main Mod")
        self.assertEqual(row["provider"]["resolved_path"], str(wrong))
        self.assertIsNone(row["provider"]["same_name_alternatives"])
        self.assertEqual(row["active_dependents"], [self.live_child])
        self.assertEqual(row["deactivation"]["blockers"], ["active_dependents"])
        self.assertFalse(self.data.exists())

    def test_unique_case_alias_uses_exact_internal_name_and_physical_file(self):
        self.plugins.origin.return_value = "MAIN MOD"
        self.organizer.getFileOrigins.return_value = ["main mod", "Older Variant"]
        if os.name == "nt":
            alias = self.root / "mods/MAIN MOD"
            self.mod.absolutePath.return_value = alias.as_posix()
            self.organizer.resolvePath.return_value = (alias / self.plugin).as_posix()
        row = self.preview()["provider"]
        self.assertEqual(row["status"], "observed")
        self.mod_list.getMod.assert_called_once_with("Main Mod")
        if os.name == "nt":
            distinct_dirs = [SimpleNamespace(st_dev=1, st_ino=n) for n in (2, 3)]
            with patch("mo2_codex_bridge.optional_plugin_preview._safe_stat", side_effect=distinct_dirs):
                self.assertEqual(self.preview()["provider"]["status"], "unknown")

    def test_duplicate_inventory_spellings_cannot_verify_provider(self):
        self.mod_list.allMods.return_value = ["Main Mod", "main mod"]
        self.assertEqual(self.preview()["provider"]["status"], "unknown")
        self.mod_list.getMod.assert_not_called()

    def test_native_overwrite_must_match_configured_folder(self):
        self.plugins.origin.return_value = "Overwrite"
        self.organizer.getFileOrigins.return_value = ["overwrite", "Main Mod"]
        self.mod.name.return_value = "Overwrite"
        self.mod.isOverwrite.return_value = True
        self.mod.absolutePath.return_value = self.organizer.overwritePath.return_value
        self.organizer.resolvePath.return_value = str(self.put("overwrite"))
        self.assertEqual(self.preview()["provider"]["status"], "observed")
        self.organizer.resolvePath.return_value = str(self.root / "mods/Main Mod" / self.plugin)
        self.assertEqual(self.preview()["provider"]["status"], "unknown")
        self.organizer.resolvePath.return_value = str(self.root / "overwrite" / self.plugin)
        self.mod.isOverwrite.return_value = False
        self.assertEqual(self.preview()["provider"]["status"], "unknown")

    def test_game_data_origin_requires_actual_game_data_folder(self):
        self.plugins.origin.return_value = "data"
        self.organizer.getFileOrigins.return_value = ["data", "Main Mod"]
        self.organizer.resolvePath.return_value = str(self.put("Game/Data"))
        self.assertEqual(self.preview()["provider"]["status"], "observed")
        self.mod_list.getMod.assert_not_called()
        self.organizer.resolvePath.return_value = str(self.root / "mods/Main Mod" / self.plugin)
        self.assertEqual(self.preview()["provider"]["status"], "unknown")
        self.organizer.resolvePath.return_value = str(self.root / "Game/Data" / self.plugin)
        self.mod_list.allMods.return_value = ["Main Mod", "Data"]
        self.assertEqual(self.preview()["provider"]["status"], "unknown")

    def test_missing_or_linked_file_cannot_certify_a_matching_path(self):
        file = self.root / "mods/Main Mod" / self.plugin
        with patch("mo2_codex_bridge.optional_plugin_preview._safe_stat",
                   side_effect=ValueError("Fixture rejects a linked path")):
            self.assertEqual(self.preview()["provider"]["status"], "unknown")
        file.unlink()
        self.assertEqual(self.preview()["provider"]["status"], "unknown")

    def test_untrusted_or_missing_mod_record_keeps_provider_unknown(self):
        for name, folder in (("Another Mod", "mods/Main Mod"), ("Main Mod", "elsewhere/Main Mod")):
            with self.subTest(name=name, folder=folder):
                self.mod.name.return_value = name
                self.mod.absolutePath.return_value = str((self.root / folder))
                self.organizer.resolvePath.return_value = str(self.put(folder))
                self.assertEqual(self.preview()["provider"]["status"], "unknown")
        self.mod_list.getMod.return_value = None
        self.assertEqual(self.preview()["provider"]["status"], "unknown")

    def test_duplicate_origin_names_do_not_establish_a_winner(self):
        self.organizer.getFileOrigins.return_value = ["Main Mod", "main mod"]
        self.assertEqual(self.preview()["provider"]["status"], "unknown")

    def test_absent_resolved_path_does_not_call_native_origins(self):
        self.organizer.resolvePath.return_value = ""
        self.assertEqual(self.preview()["provider"]["status"], "unknown")
        self.organizer.getFileOrigins.assert_not_called()

    def test_invalid_hidden_unknown_or_wrong_case_target_refused(self):
        for name in ("../Extra.esp", "Extra.esp.mohidden", "extra.esp", "Absent.esp", "CON.esp",
                     "LPT\u00b2.esp", "x" * 252 + ".esp", "\U0001f600" * 126 + ".esm", None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.ops.dispatch("preview_optional_plugin", {"plugin": name})
        self.organizer.resolvePath.assert_not_called()

    def test_case_alias_inventory_rejected(self):
        self.names.append(self.plugin.upper())
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.preview()

    def test_profile_switch_discards_evidence(self):
        self.organizer.profileName.side_effect = ["Fixture", "Changed", "Changed"]
        with self.assertRaisesRegex(ValueError, "profile changed"):
            self.preview()


if __name__ == "__main__":
    unittest.main()

