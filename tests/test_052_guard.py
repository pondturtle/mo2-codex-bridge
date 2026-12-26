"""Disposable organizer and Qt fixtures. No game, installation or download needed."""
import json
import shutil
from contextlib import ExitStack
from unittest.mock import Mock, patch

from test_bridge import LoadOrderMechanism as Mode
import test_dialogs_safety as qt
import test_operation_fixes as fixtures
import test_planned_mod_rename as rename
import test_staged_update_resume as resume
from mo2_codex_bridge.operations import WRITE_ACTIONS
from mo2_codex_bridge.profile_usage import capture_removal_scope


class GameWrites(fixtures.OperationFixture):
    def setUp(self):
        super().setUp()
        self.game = self.organizer.managedGame()
        self.mode = self.game.loadOrderMechanism = Mock(return_value=Mode.PluginsTxt)
        self.mods, self.plugins = self.organizer.ml, self.organizer.pl
        self.ops.refresh = Mock(wraps=self.refresh)
        self.ops.profile_selector = Mock()
        self.shared = self.root / 'mods/A/Child.esp'

    def evidence(self):
        return (self.shared.stat().st_mtime_ns, self.shared.read_bytes(),
                tuple(self.mods.order), set(self.mods.active), tuple(self.plugins.order), set(self.plugins.active),
                {p.name: p.read_bytes() for p in (self.root / 'profile').iterdir()})

    def test_all_game_changes_blocked_before_work_or_backup(self):
        initial = self.evidence()
        for short, mode in [('Skyrim', Mode.PluginsTxt), ('SKyrimSE', Mode.PluginsTxt),
                            ('SkyrimSE', Mode.FileTime), ('SkyrimSE', None)]:
            self.game.gameShortName = lambda: short
            self.mode.return_value = mode
            status = self.ops.dispatch('status', {})
            self.assertTrue(status.get('game_write_blocker'))
            self.assertFalse(status['effective_permanent_removal'])
            for action in sorted(WRITE_ACTIONS - {'nexus_download', 'nexus_download_retry'}):
                with self.subTest(short=short, mode=mode, action=action):
                    with self.assertRaisesRegex(ValueError, 'Skyrim SE') as caught:
                        self.change(action)
                    failure = caught.exception.bridge_failure
                    self.assertFalse(failure['changes_may_have_occurred'])
                    self.assertEqual(failure['phase'], 'preflight')
            self.assertEqual(self.evidence(), initial)
        self.assertFalse((self.root / 'data/backups').exists())
        self.assertFalse(self.install_calls)
        self.ops.refresh.assert_not_called()
        self.ops.profile_selector.assert_not_called()

    def test_le_direct_activation_no_preview_or_missing_order_file(self):
        self.game.gameShortName = lambda: 'Skyrim'
        self.game.validShortNames = lambda: ['SkyrimSE']
        self.mode.return_value = Mode.FileTime
        (self.root / 'profile/loadorder.txt').unlink()
        initial = self.evidence()
        with patch.object(self.mods, 'setActive', wraps=self.mods.setActive) as setter:
            for active in (False, True):
                with self.subTest(active=active), self.assertRaisesRegex(ValueError, 'Skyrim SE'):
                    self.change('set_mod_active', mod='B', active=active)
            setter.assert_not_called()
        self.assertEqual(self.evidence(), initial)
        self.assertFalse((self.root / 'data/backups').exists())

    def test_filetime_snapshot_cannot_be_replayed_as_plugins_txt(self):
        self.mode.return_value = Mode.FileTime
        params = dict(mod='B', active=False)
        snapshot = self.ops.dispatch('snapshot', {'compact': True})
        self.mode.return_value = Mode.PluginsTxt
        with self.assertRaisesRegex(ValueError, 'state changed'):
            self.ops.dispatch('set_mod_active', dict(expected_profile=snapshot['profile'],
                              expected_revision=snapshot['revision'], **params))
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse((self.root / 'data/backups').exists())

    def test_filetime_cannot_issue_an_approval(self):
        self.mode.return_value = Mode.FileTime
        with self.assertRaisesRegex(ValueError, 'PluginsTxt'):
            self.ops.dispatch('preview_mod_change', dict(action='set_mod_active', mod='B', active=False))

    @staticmethod
    def request_for(case, action):
        if action == 'rename_mod':
            return case.apply_params(case.preview())
        if action == 'resume_staged_update':
            stage = case.interrupted_stage()
            return {key: stage[key] for key in ('job_id', 'resume_token')}
        if action in ('restore_config', 'restore_order'):
            written = case.change('write_config', mod='B', path='example.ini', text='new', expected_sha256=None)
            if action == 'restore_order':
                case.change('set_mod_priority', mod='B', priority=0)
            return dict(backup_id=written['backup_id'])
        if action == 'remove_mod':
            return dict(mod='B', acknowledge_shared_folder=True,
                        expected_removal_scope=capture_removal_scope(case.ops, 'B')['revision'])
        if action == 'remove_empty_separator':
            return dict(mod=case.change('create_separator', name='Empty')['name'])
        if action == 'select_profile':
            target = shutil.copytree(case.root / 'profile', case.root / 'Other')
            def select(profile):
                case.organizer.profileName = lambda: profile
                case.organizer.profilePath = lambda: str(target)
            case.ops.profile_selector = Mock(side_effect=select)
            return dict(profile='Other')
        if action in ('hide_file', 'unhide_file'):
            leaf = 'sample.txt' if action == 'hide_file' else 'sample.txt.mohidden'
            (case.root / 'mods/B' / leaf).write_bytes(b'test')
            return dict(mod='B', path='sample.txt')
        args = {
            'install_archive': dict(name='New version', archive=str(case.archive), active=True),
            'update_archive': dict(name='New version', archive=str(case.archive), mod='B', activate_update=True),
            'create_separator': dict(name='Group'),
            'set_mod_priority': dict(mod='B', priority=0),
            'set_plugin_active': dict(plugin='Child.esp', active=False),
            'set_plugin_order': dict(plugins=list(case.organizer.pl.order)),
            'write_config': dict(scope='mod', mod='B', path='example.ini', text='new', expected_sha256=None),
            'place_mod': dict(mod='B', anchor='A', position='before'),
            'set_mod_active': dict(mod='B', active=False),
        }[action]
        if action in ('place_mod', 'set_mod_active'):
            plan = case.ops.dispatch('preview_mod_change', dict(action=action, **args))
            args['plan_token'] = plan['plan_token']
        return args

    def test_mode_drift_blocks_each_approved_route_before_effects(self):
        # Isolate cases so a regression in the old build cannot invalidate
        # another route's approval by changing its profile or revision.
        specialized = {'rename_mod': rename.PlannedModRenameTests, 'resume_staged_update': resume.StagedResumeTests}
        for action in sorted(WRITE_ACTIONS - {'nexus_download', 'nexus_download_retry'}):
            with self.subTest(action=action), ExitStack() as cleanup:
                case = specialized.get(action, fixtures.OperationFixture)()
                cleanup.callback(case.doCleanups)
                case.setUp()
                cleanup.callback(case.tearDown)
                args = self.request_for(case, action)
                before = case.ops.snapshot()
                args.update(expected_profile=before['profile'], expected_revision=before['revision'])
                if action == 'rename_mod':
                    cleanup.enter_context(patch(case.native_target, case.fake_native_rename))
                if action == 'resume_staged_update':
                    job = dict(job_id='resume-first', action=action, params=args, status='running')
                    case.store.reserve(job, mutation=True)
                    case.ops.link_job_backup = lambda folder: case.store.link_backup(job, folder)

                def files():
                    return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in case.root.rglob('*') if p.is_file()}

                initial = files()
                game = case.organizer.managedGame()
                case.organizer.managedGame = lambda: game
                game.loadOrderMechanism = lambda: Mode.FileTime
                case.ops.refresh = Mock(wraps=case.ops.refresh)
                with self.assertRaisesRegex(ValueError, 'PluginsTxt') as caught:
                    case.ops.dispatch(action, args)
                self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
                self.assertEqual(files(), initial)
                case.ops.refresh.assert_not_called()
                game.loadOrderMechanism = lambda: Mode.PluginsTxt
                self.assertEqual(case.ops.snapshot(), before)

    def test_mode_changed_after_preview_or_later_policy_callback(self):
        params = dict(mod='B', active=False)
        plan = self.ops.dispatch('preview_mod_change', dict(action='set_mod_active', **params))
        self.mode.return_value = Mode.FileTime
        with patch.object(self.mods, 'setActive', wraps=self.mods.setActive) as setter:
            with self.assertRaisesRegex(ValueError, 'PluginsTxt'):
                self.ops.dispatch('set_mod_active', dict(params, **{
                    key: plan[key] for key in ('expected_profile', 'expected_revision', 'plan_token')}))
            self.assertFalse((self.root / 'data/backups').exists())
            self.mode.return_value = Mode.PluginsTxt
            self.ops.write_policy_guard = lambda: setattr(self.mode, 'return_value', Mode.FileTime)
            with self.assertRaisesRegex(ValueError, 'PluginsTxt'):
                self.change('set_mod_active', **params)
            setter.assert_not_called()
        self.ops.refresh.assert_not_called()

    def test_context_drift_during_profile_wait_stops_native_selection(self):
        shutil.copytree(self.root / 'profile', self.root / 'Other')
        self.ops.wait_for_native_idle = lambda: setattr(self.mode, 'return_value', Mode.FileTime)
        with self.assertRaisesRegex(RuntimeError, 'state changed') as caught:
            self.change('select_profile', profile='Other')
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.ops.profile_selector.assert_not_called()

    def test_drift_after_native_install_retains_partial_without_refresh_or_activation(self):
        self.install_hook = lambda name: setattr(self.mode, 'return_value', Mode.FileTime)
        original = self.shared.stat().st_mtime_ns
        with patch.object(self.mods, 'setActive', wraps=self.mods.setActive) as setter:
            with self.assertRaisesRegex(ValueError, 'PluginsTxt') as caught:
                self.install_change(active=True)
            setter.assert_not_called()
        self.assertEqual(len(self.install_calls), 1)
        self.assertFalse(self.ops.is_active('New version'))
        self.ops.refresh.assert_not_called()
        self.assertEqual(self.shared.stat().st_mtime_ns, original)
        failure = caught.exception.bridge_failure
        receipt = self.root / 'data/backups' / failure['backup_id'] / 'error.json'
        self.assertTrue(json.loads(receipt.read_bytes())['changes_may_have_occurred'])

    def test_drift_in_activation_wait_stops_refresh_after_first_effect(self):
        def wait(*, wait=True):
            if wait and not self.ops.is_active('B'):
                self.mode.return_value = Mode.FileTime
        self.ops.wait_for_native_idle = wait
        with self.assertRaisesRegex(ValueError, 'PluginsTxt') as caught:
            self.change('set_mod_active', mod='B', active=False)
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertFalse(self.ops.is_active('B'))
        self.ops.refresh.assert_not_called()

    def test_dialog_actions_recheck_the_open_installer_context(self):
        modal = qt.InstallerChoiceTests()
        modal.setUp()
        self.addCleanup(modal.tearDown)
        modal.owner.ops = self.ops
        modal.dialog._name = 'SimpleInstallDialog'
        modal.dialog.populate([])
        button = modal.dialog.findChild(qt.Button, 'okBtn')
        request = modal.request(button)
        self.mode.return_value = Mode.FileTime
        qt.dialogs.accept_quick_install(modal.owner)
        with self.assertRaisesRegex(ValueError, 'PluginsTxt') as caught:
            qt.dialogs.choose(modal.owner, request)
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(button.clicks, 0)

    def test_verified_se_direct_activation_still_works(self):
        self.assertNotIn('game_write_blocker', self.ops.dispatch('status', {}))
        self.assertNotIn('unsupported_order', self.ops.snapshot()['recovery_identity'])
        result = self.change('set_mod_active', mod='B', active=False)
        self.assertFalse(result['active'])
        self.assertFalse(self.ops.is_active('B'))
        self.ops.refresh.assert_called_once_with()
