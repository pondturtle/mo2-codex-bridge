"""Saved decisions at archive setters and the final post-worker receipt."""
import json
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import managed_operations as managed, staged_recovery
from mo2_codex_bridge.job_store import JobStore
from test_rc8_stage_identity import fixture
import test_staged_update_resume as resume


def run(f, kind, preview):
    if kind == 'resume':
        return f.request(preview)
    if kind == 'direct':
        return f.install_change(active=True, priority=0)
    args = {'activate_update': True} if kind == 'update' else {'priority': 0} if kind == 'move' else {}
    return f.change('update_archive', archive=str(f.archive), name='Replacement', mod='B', **args)


class ArchiveChoices(TestCase):
    def edit(self, f, *, equivalent=False):
        path = f.root / 'profile/plugins.txt'
        data = path.read_bytes()
        self.assertIn(b'*Child.esp', data)
        edited = b'# harmless\r\n' + data if equivalent else data.replace(b'*Child.esp', b'Child.esp')
        path.write_bytes(edited)
        return edited

    def assert_refused(self, f, error, evidence, *, active=False, original=True, resume_job=False):
        failure = error.bridge_failure
        self.assertEqual(len(f.install_calls), 1)
        self.assertEqual(evidence, [(f.root / 'profile/plugins.txt').read_bytes()])
        self.assertIn('Child.esp', f.organizer.pl.active)
        self.assertIn('Child.esp', (f.root / 'profile/loadorder.txt').read_text())
        rows = (f.root / 'profile/modlist.txt').read_text().splitlines()
        name = f.install_calls[0][1]
        for mod, state in ((name, active), ('B', original)):
            self.assertIs(f.ops.is_active(mod), state)
            self.assertIn(('+' if state else '-') + mod, rows)
        folder = f.ops.data / 'backups' / failure['backup_id']
        self.assertFalse((folder / 'result.json').exists())
        self.assertEqual(json.loads((folder / 'error.json').read_bytes())['recovery_details'],
                         failure['recovery_details'])
        if resume_job:
            reopened = JobStore(f.ops.data)['resume-first']
            self.assertEqual(reopened['status'], 'failed')
            self.assertEqual(reopened['failure']['backup_id'], failure['backup_id'])
            self.assertTrue((f.original_backup / staged_recovery.RESUME_CLAIM).exists())

    def test_edit_before_payload_cannot_become_approved_by_a_stable_worker(self):
        capture = managed._capture_payload
        for kind in ('direct', 'update', 'move', 'disabled'):
            for equivalent in (False, True):
                with self.subTest(kind=kind, equivalent=equivalent), fixture(resume.StagedResumeTests) as f:
                    edits = []

                    def intervene(*args, **kw):
                        edits.append(self.edit(f, equivalent=equivalent))
                        return capture(*args, **kw)

                    with patch.object(managed, '_capture_payload', intervene):
                        if equivalent:
                            self.assertTrue(run(f, kind, None)['persisted'])
                            self.assertEqual(len(edits), 1)
                            continue
                        before = list(f.organizer.ml.order)
                        with self.assertRaises((ValueError, RuntimeError)) as refusal:
                            run(f, kind, None)
                    self.assert_refused(f, refusal.exception, edits)
                    self.assertFalse(f.organizer.pl.commit_calls)
                    if kind != 'direct':
                        record, = (f.ops.data / 'backups').glob('*/staged-update.json')
                        self.assertEqual(json.loads(record.read_bytes())['phase'], 'staged')
                    if kind != 'move':  # This case had an authorized move before capture.
                        self.assertEqual(f.organizer.ml.order[:2], before)

    def test_last_handoff_refuses_before_each_next_setter(self):
        original_step = managed._Change.step
        move = 'set-new-mod-priority'
        enable = 'activate-updated-version-beside-previous'
        disable = 'disable-previous-version'
        for kind, targets in (('direct', [move, 'set-new-mod-active']), ('move', [move]),
                              ('update', [move, enable, disable]), ('resume', [move, enable, disable])):
            for target in targets:
                with self.subTest(kind=kind, target=target), fixture(resume.StagedResumeTests) as f:
                    preview = f.interrupted_stage() if kind == 'resume' else None
                    edits, commits = [], []
                    ml = f.organizer.ml

                    def intervene(change, stage, **kw):
                        original_step(change, stage, **kw)
                        if stage == target:
                            edits.append(self.edit(f))
                            commits.append(list(f.organizer.pl.commit_calls))

                    with (patch.object(managed._Change, 'step', intervene),
                          patch.object(ml, 'setPriority', wraps=ml.setPriority) as priority,
                          patch.object(ml, 'setActive', wraps=ml.setActive) as toggle,
                          self.assertRaisesRegex(RuntimeError, 'Saved plugin choices changed') as refusal):
                        run(f, kind, preview)
                    self.assertEqual(priority.call_count, int(target != move))
                    self.assertEqual(toggle.call_count, int(target == disable))
                    self.assertEqual(commits, [f.organizer.pl.commit_calls])
                    self.assert_refused(f, refusal.exception, edits, active=target == disable,
                                        resume_job=kind == 'resume')
                    self.assertIs(refusal.exception.bridge_failure['changes_may_have_occurred'],
                                  kind != 'resume' or target != move)

    def test_last_check_after_native_effects_prevents_false_success(self):
        for kind in ('direct', 'update', 'resume'):
            with self.subTest(kind=kind), fixture(resume.StagedResumeTests) as f:
                preview = f.interrupted_stage() if kind == 'resume' else None
                owner = staged_recovery if preview else managed
                check = owner.confirm_staged_payload_current
                edits = []

                def intervene(*args, **kw):
                    result = check(*args, **kw)
                    if (f.ops.is_active('New version') if kind == 'direct' else not f.ops.is_active('B')):
                        edits.append(self.edit(f))
                    return result

                with (patch.object(owner, 'confirm_staged_payload_current', intervene),
                      self.assertRaisesRegex(ValueError, 'Saved plugin state differs') as refusal):
                    run(f, kind, preview)
                self.assert_refused(f, refusal.exception, edits, active=True, original=kind == 'direct',
                                    resume_job=kind == 'resume')

    def test_worker_permission_tool_and_late_lock_stop_all_setters(self):
        for threat in ('permission', 'running', 'lock', 'choice'):
            with self.subTest(threat=threat), fixture(resume.StagedResumeTests) as f:
                execute = f.ops.archive_verifier.run
                seen = []

                def after_worker(task, *args, **kwargs):
                    result = execute(task, *args, **kwargs)
                    if getattr(task, 'func', task) is managed.capture_staged_payload_with_evidence:
                        seen.append(threat)
                        if threat == 'permission':
                            f.ops.write_policy_guard = self.fail_policy
                        elif threat == 'running':
                            f.ops.running.add('Fixture')
                        elif threat == 'lock':
                            (f.root / 'profile/lockedorder.txt').write_bytes(b'Child.esp|1\n')
                        else:
                            self.edit(f)
                    return result

                ml = f.organizer.ml
                with (patch.object(f.ops.archive_verifier, 'run', after_worker),
                      patch.object(ml, 'setActive', wraps=ml.setActive) as toggle,
                      patch.object(ml, 'setPriority', wraps=ml.setPriority) as move,
                      self.assertRaises((RuntimeError, ValueError)) as refused):
                    run(f, 'direct', None)
                self.assertEqual(seen, [threat])
                self.assertTrue(refused.exception.bridge_failure['changes_may_have_occurred'])
                toggle.assert_not_called()
                move.assert_not_called()
                self.assertFalse(f.organizer.pl.commit_calls)

    def fail_policy(self):
        raise RuntimeError('Fixture revoked write access')
