"""Independent changed-branch checks for the exact sealed package."""
from unittest.mock import patch
import unittest

import test_051_le as modes
from test_bridge import LoadOrderMechanism as Mode
from mo2_codex_bridge import job_store, operations, persistence, profile_state_diff, staged_resume


class Edges(unittest.TestCase):
    setUp = modes.SkyrimModes.setUp
    tearDown = modes.SkyrimModes.tearDown
    select = modes.SkyrimModes.select
    saved = modes.SkyrimModes.saved

    def test_missing_native_handle_is_unknown_without_path_leak(self):
        self.select(le=False)
        for obj,key in [(self.organizer,'managedGame'),(self.game,'gameShortName')]:
            with patch.object(obj,key,side_effect=RuntimeError('PRIVATE')):
                result = self.ops.dispatch('status', {'include_game_details':True})
                self.assertTrue(result['game_write_blocker'])
                self.assertNotIn('PRIVATE',str(result))
                with self.assertRaisesRegex(ValueError,'Skyrim SE'):
                    self.ops.check_game()
        self.assertEqual(self.saved(),self.initial)

    def test_changed_game_or_unsupported_approval_not_usable_after_return(self):
        self.select(le=False)
        for identity in ({'game':'Skyrim'},{'game':'SkyrimSE','unsupported_order':None}):
            with self.assertRaisesRegex(ValueError,'changed'):
                self.ops.check_game({'recovery_identity':identity})
        self.assertEqual(self.saved(),self.initial)

    def test_late_mode_drift_cannot_issue_staged_token_or_commit(self):
        self.select(le=False)
        self.ops.resume_token_key=b'0'*32
        writer=persistence.PluginPersistence(self.organizer,self.ops.m,self.ops.wait_until)
        def switch():
            self.game.loadOrderMechanism.return_value=Mode.FileTime
        active={name:name in self.pl.active for name in self.pl.order}
        with self.assertRaisesRegex(RuntimeError,'before the save signal'):
            writer.commit(self.pl.order,active,before_write=switch)
        self.pl.setPriority.assert_not_called()
        result=staged_resume.prepare_resume(self.ops,{'eligible_for_resume_review':True},object())
        self.assertEqual(result,{'eligible_for_resume_review':False,'blockers':['game_write_blocked']})
        self.assertEqual(self.saved(),self.initial)

    def test_drift_at_last_observation_discards_rows(self):
        self.select(le=False)
        read=profile_state_diff._final_observations
        def switch(*a):
            r=read(*a)
            self.game.loadOrderMechanism.return_value=Mode.FileTime
            return r
        with patch.object(profile_state_diff,'_final_observations',switch):
            diff=self.ops.dispatch('profile_state_diff', {})
        self.assertEqual(diff['status'],'inconclusive')
        self.assertIn('mechanism changed',diff['reason'])
        self.assertFalse(diff['files'])
        self.assertEqual(self.saved(),self.initial)

    def test_light_to_full_limit_boundary(self):
        count=operations.SKYRIM_SE_FULL_PLUGIN_LIMIT
        current=[dict(load_order=i,priority=i,name=f'Example{i}.esp',masters=[],active=True,master=False,light=False)
                 for i in range(count+1)]
        old=current[:-1]+[dict(current[-1],light=True)]
        with self.assertRaisesRegex(RuntimeError,'full plugin limit'):
            operations._verify_priority_plugin_refresh(old,current)
        operations._verify_priority_plugin_refresh(current,old)

    def test_bad_optional_fields_do_not_invent_proof_or_truncate_identity(self):
        result={'plugin_lists_verified':False,'residual_inactive_plugins':{'count':1},
                'mod':'x'*257,'verified_mod_files':[], 'next_read_only_check':{'params':{'expected_profile':'y'*257}}}
        compact=job_store._compact_result('set_mod_active',result)
        self.assertNotIn('mod',compact)
        self.assertNotIn('next_read_only_check',compact)
        self.assertNotIn('verified_mod_files',compact)
        self.assertEqual(compact['verified_plugin_files'],[])
        self.assertEqual(compact['residual_inactive_plugins']['omitted'],1)
