"""Provider indexing must not cache filesystem facts or skip a transition."""
import os
from pathlib import Path
from unittest.mock import patch

from test_operation_fixes import OperationFixture, plugin_bytes
from mo2_codex_bridge import managed_operations as managed, prospective_plugins as proof, replacement_preview


class ProviderLookupTests(OperationFixture):
    def test_one_name_index_per_observation_preserves_every_path_check(self):
        mods = [{'name': f'Mod{i}', 'path': str(self.root / f'Mod{i}')} for i in range(48)]
        plugins = [{'name': f'Child{i}.esp', 'origin': f'mOd{2*i}', 'priority': i} for i in range(24)]
        expected = [{'name': item['name'], 'origin': f'mod{2*i}',
                     'origin_path': os.path.normcase(mods[2*i]['path'])} for i, item in enumerate(plugins)]
        with patch.object(proof, 'windows_name_key', wraps=proof.windows_name_key) as normalize, \
                patch.object(Path, 'resolve', autospec=True, side_effect=lambda path: path) as resolve:
            self.assertEqual(managed._facts(plugins, provider_mods=mods), expected)
        self.assertLessEqual(normalize.call_count, len(mods) + 2 * len(plugins))
        self.assertEqual([call.args[0] for call in resolve.call_args_list],
                         [Path(item['path']) for item in mods[::2]])
        mods[-1]['name'] = 'MOD0'
        with self.assertRaisesRegex(ValueError, 'ambiguous: Child0.esp'):
            managed._facts(plugins, provider_mods=mods)

    def test_windows_names_do_not_collapse_or_hide_collisions(self):
        mods = [{'name': name, 'path': str(self.root / 'mods' / path)}
                for name, path in [('Straße', 'A'), ('Strasse', 'B'), ('Řada', 'C'), ('řADA', 'D')]]
        plugins = [{'name': name + '.esp', 'origin': name, 'priority': i}
                   for i, name in enumerate(('STRAßE', 'strasse', 'Řada'))]
        rows = managed._facts(plugins[:2], provider_mods=mods)
        self.assertEqual([Path(row['origin_path']).name.lower() for row in rows], ['a', 'b'])
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            managed._facts(plugins, provider_mods=mods)

    def test_cached_spelling_still_needs_exact_name_and_live_proof_for_each_plugin(self):
        canonical = 'Café'
        alias = canonical.encode('utf-8').decode('cp1252')
        folder = self.root / 'mods' / canonical
        folder.mkdir()
        mods = [{'name': canonical, 'path': str(folder)}]
        plugins = [{'name': f'{i}.esp', 'origin': alias, 'priority': i} for i in range(2)]
        paths = [folder / row['name'] for row in plugins]
        for path in paths:
            path.write_bytes(plugin_bytes())
        with patch.object(self.organizer, 'resolvePath', side_effect=paths) as resolver:
            rows = managed._facts(plugins, provider_mods=mods, resolver=resolver)
        self.assertEqual([call.args[0] for call in resolver.call_args_list], ['0.esp', '1.esp'])
        self.assertEqual([Path(row['origin_path']) for row in rows], [folder.resolve()] * 2)
        with self.assertRaisesRegex(ValueError, 'differs from current VFS winner: 1.esp'):
            managed._facts(plugins, provider_mods=mods, resolver=lambda _: paths[0])
        with self.assertRaisesRegex(ValueError, 'requires current VFS'):
            managed._facts(plugins, provider_mods=mods)
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            managed._facts(plugins, provider_mods=mods * 2)
        mods[0]['name'] = canonical.lower()
        self.assertIsNone(managed._facts(plugins, provider_mods=mods)[0]['origin_path'])
        mods.append({'name': alias, 'path': str(self.root / 'mods' / 'B')})
        self.assertEqual(Path(managed._facts(plugins, provider_mods=mods)[0]['origin_path']).name.lower(), 'b')

    def test_forecast_rechecks_winner_even_if_only_the_both_enabled_stage_changes(self):
        folder = Path(self.organizer.createMod('Staged').absolutePath())
        (folder / 'Child.esp').write_bytes(plugin_bytes())
        planner = replacement_preview.plan_activation
        seen = []

        def intervene(*args, **kwargs):
            seen.append(kwargs['preview_index'])
            if kwargs['disabling'] is not None:
                return planner(*args, **kwargs)
            with patch.object(self.organizer, 'resolvePath', return_value=str(folder / 'Child.esp')):
                return planner(*args, **kwargs)

        with patch.object(replacement_preview, 'plan_activation', side_effect=intervene):
            report = self.ops.dispatch('preview_mod_replacement', {'mod': 'A', 'replacement': 'Staged'})
        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0], seen[1])
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual([row['stage'] for row in report['blockers']], ['both_enabled'])
        self.assertIn('winning file', report['blockers'][0]['reason'])
        self.assertIsNone(report['plugins'][0]['after'])

    def test_forecast_index_cannot_be_passed_between_snapshots(self):
        before = self.ops.snapshot()
        for current, mods in ((before, list(before['mods'])), (self.ops.snapshot(), before['mods'])):
            with self.assertRaisesRegex(ValueError, 'different preview snapshot'):
                proof.plan_activation(self.ops, before, current, 'B', {}, preview_index=proof.ProviderIndex(mods))
