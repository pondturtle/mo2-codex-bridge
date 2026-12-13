"""Validated native mod operations with verified saved state and recovery evidence."""
from contextlib import contextmanager, ExitStack, nullcontext
from functools import partial
import json
import re
from pathlib import Path

from .archive_worker import (
    ArchiveEvidenceChanged, ArchiveVerificationError, archive_identity, archive_path,
    pin_install_archive, require_matching_archive_identity, validate_archive, verify_archive_identity,
)
from .common import contained_path, digest, safe_name, write_json
from .mod_persistence import ModListPersistence
from .persistence import PluginPersistence, plugin_file_lines
from .planned_profile_state import check_saved_plugins
from .order_recovery import recovery_context, validate_plugin_state
from .plugin_identity import plugin_filename_key, windows_name_key
from .plugin_order_locks import check_lock_plan, verify_retained_locks
from .profile_usage import capture_removal_scope, observe_removal_scope, pin_saved_lists
from .prospective_plugins import (
    ProviderIndex, comparison_mods, native_relationship_order, plan_activation, provider_identity, read_headers,
    verify_activation, verify_activation_providers,
)
from .removal_target import observe_empty_separator, observe_removal_target, validate_removal_target
from .staged_payload import (
    StagedPayloadEvidenceChanged, StagedPayloadMismatch, StagedPayloadUnsupportedLayout,
    capture_staged_payload_with_evidence,
    confirm_staged_payload_current, staged_directory_identity,
)
from .staged_recovery import STAGED_STATE_PROOF_VERSION, stage_payload_warnings, stage_state_digest, staged_profile_hashes

_GENERIC = {'expected_profile', 'expected_revision'}
_ARCHIVE_OPTIONS = {'name', 'archive', 'priority', 'expected_sha256'}


class _Change:
    def __init__(self, ops, backup, action, *, comparison_snapshot=None):
        self.ops, self.backup = ops, Path(backup)
        self.before = ops.snapshot()
        self.context = recovery_context(self.before)
        self.progress = {'stage':'preflight', 'action':action,
                         'changes_may_have_occurred':False, 'completed_steps':[]}
        self.plugin_locks = {}
        self.activation_providers = None
        self.saved_plugins = self.before['plugins']
        self.initial_files = None
        self.metadata_aliases = []
        baseline = self.before if comparison_snapshot is None else comparison_snapshot
        self.comparison_before = {**baseline,'mods':comparison_mods(ops,baseline['mods'],self.metadata_aliases)}
        if self.metadata_aliases:
            write_json(self.backup/'metadata-identity-proof.json',{'mod_aliases':self.metadata_aliases})

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        if error is not None:
            if self.activation_providers is not None:
                self._observe_activation()
            nested = getattr(error, 'recovery_details', None)
            if isinstance(nested, dict):
                self.progress['nested_failure'] = nested
                if nested.get('changes_may_have_occurred') is True:
                    self.progress['changes_may_have_occurred'] = True
            error.recovery_details = {**self.progress, 'backup_id':self.backup.name,
                'automatic_rollback_attempted':False}
        return False

    def _observe_activation(self):
        # A setter can take effect even if it or a later postcheck fails.
        # Record live observations only. Never infer them from completed steps.
        observed = {}
        for role, name in self.activation_providers.items():
            active = None
            try:
                self.guard_context()
                if self.ops.mod(name).name() == name:
                    active = self.ops.is_active(name)
            except Exception:
                pass  # Keep the original error and explicitly report unknown.
            observed[role] = {'name': name, 'active': active}
        self.progress['observed_activation'] = observed
        self.progress['rollback_skipped_reason'] = (
            'Rollback after native activation could overwrite plugin choices or order. '
            'Inspect both providers and saved lists before retrying.')

    def guard_context(self):
        """Read only stable organizer identity during native cache transitions.

        removeMod invalidates native mod indexes until the full refresh. Do
        not enumerate either model inside that window, including for guards.
        """
        ops = self.ops
        current = {'profile':ops.o.profileName(),'profile_path':ops.o.profilePath(),
                   'paths':{'mods':ops.o.modsPath(),'downloads':ops.o.downloadsPath(),
                            'overwrite':ops.o.overwritePath()},
                   'recovery_identity':{'bridge_data_path':str(ops.data.resolve()),
                                        'game':ops.o.managedGame().gameShortName()}}
        if recovery_context(current) != self.context:
            raise RuntimeError('Profile or instance changed; no further native setters applied')
        if ops.running:
            raise RuntimeError('A game or MO2 tool is running; no further native setters applied')
        return current

    def refresh_archive(self):
        # A setter has just run. Check the context and policy before refreshing,
        # then read the complete models once MO2 has rebuilt them.
        self.guard_context()
        self.ops.check_write_policy()
        self.ops.refresh()
        return self.guard()

    def guard(self, *, unchanged=False):
        current = self.ops.snapshot()
        if recovery_context(current) != self.context:
            raise RuntimeError('Profile or instance changed; no further native setters applied')
        if self.ops.running:
            raise RuntimeError('A game or MO2 tool is running; no further native setters applied')
        if unchanged and current['revision'] != self.before['revision']:
            raise ValueError('MO2 state changed during preflight; inspect before retrying')
        if self.progress['action'] in {'install_archive', 'update_archive', 'resume_staged_update'}:
            self.ops.check_write_policy()
        return current

    def confirm_profile(self, check_saved_profile):
        self.initial_files = check_saved_profile()

    def require_plugin_save(self, plugins, before_reorder=None):
        # A refresh or a Qt wait may have let another writer change the
        # saved choices. Accept a complete native generation only. The disk
        # can still reflect the last verified list, the refresh order before
        # a planned insertion, or the intended result.
        names = ('plugins.txt', 'loadorder.txt')
        with pin_saved_lists(Path(self.before['profile_path']) / name for name in names):
            files = self.ops._read_routine_profile_files(self.before, names)
            # Reuse preflight proof only for the first signal. It may
            # include inactive, unavailable rows from an earlier native save.
            if self.initial_files and all(files[name] == self.initial_files[name] for name in names):
                return
            expected = [plugins]
            if before_reorder is not None:
                expected.append(before_reorder['plugins'])
            if self.saved_plugins != plugins:
                expected.append(self.saved_plugins)
            for rows in expected:
                try:
                    check_saved_plugins(self.ops.o, files, rows)
                except ValueError as error:
                    reason = str(error)
                else:
                    return
            # MO2 may save an old provider's removed plugins as explicitly
            # inactive before dropping them. Never use this exception for
            # an unknown row or an introduced plugin with a newer choice.
            current = {plugin_filename_key(row['name']) for row in plugins}
            removed = {plugin_filename_key(row['name']) for row in self.saved_plugins} - current
            if removed:
                extra = set(map(plugin_filename_key, plugin_file_lines(files['loadorder.txt']))) - current
                if extra and extra <= removed:
                    try:
                        check_saved_plugins(self.ops.o, files, plugins, allow_inactive_unavailable=True)
                    except ValueError as error:
                        reason = str(error)
                    else:
                        return
            raise RuntimeError('Saved plugin choices changed before the save signal: ' + reason)

    def step(self, stage, *, mutating=False):
        self.progress['stage'] = stage
        if mutating:
            self.ops.check_write_policy()
            self.progress['changes_may_have_occurred'] = True

    def completed(self, **value):
        self.progress['completed_steps'].append(value)

    def retain_locks(self, locks):
        verify_retained_locks(self.ops, self.plugin_locks, now=locks)
        self.plugin_locks = locks

    def check_activation(self, current, *plans):
        self.retain_locks(check_activation_locks(self.ops, current, *plans))


def _fields(params, allowed):
    unexpected = set(params) - (set(allowed) | _GENERIC)
    if unexpected:
        raise ValueError('Unsupported operation parameters: ' + ', '.join(sorted(unexpected)))


def _boolean(params, key):
    if key in params and type(params[key]) is not bool:
        raise ValueError(key + ' must be a boolean')


def _priority(ops, value, *, creating=False):
    maximum = len(ops.o.modList().allModsByProfilePriority()) - (0 if creating else 1)
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError('Priority must be an integer within the prospective movable list')
    return value


def _new_name(ops, value, *, separator=False):
    name = safe_name(value)
    if separator and not name.endswith('_separator'):
        name += '_separator'
    name = safe_name(name)
    known = set(map(windows_name_key, ops.o.modList().allMods()))
    if windows_name_key(name) in known or (Path(ops.o.modsPath()) / name).exists():
        raise ValueError('A mod or separator with this name already exists')
    return name


def _archive_hash(ops, path, *, retry_interrupted=False):
    verifier = getattr(ops, 'archive_verifier', None)
    if verifier is None:
        return archive_identity(path)
    if retry_interrupted:
        return verifier.hash(path, retry_interrupted=True)
    return verifier.hash(path)


def _same_archive(ops, path, expected):
    if _archive_hash(ops, path) != expected:
        raise ValueError('Archive changed since preflight; inspect before retrying')


def _verify_source_after_install(change, archive, expected, revision, *, stage_source_pin=None):
    """Recheck the original source before moving or enabling the staged mod."""
    ops = change.ops
    change.step('verify-installed-archive')
    pinned = None
    try:
        if stage_source_pin is not None:
            # The installer has returned. Keep the approved source pinned
            # from before this full hash until staged comparison is complete.
            pinned = stage_source_pin.enter_context(pin_install_archive(archive))
            if pinned is not None:
                require_matching_archive_identity(pinned, expected)
        actual = _archive_hash(ops, archive, retry_interrupted=True)
    except ArchiveVerificationError as error:
        error.bridge_failure = {'reason': error.reason}
        raise
    except ArchiveEvidenceChanged as error:
        error.bridge_failure = {'reason': 'source_archive_changed'}
        raise
    except Exception as error:
        error.bridge_failure = {'reason': 'archive_verification_worker_failed'}
        raise
    if actual != expected:
        error = ValueError('Archive changed since preflight; inspect before retrying')
        error.bridge_failure = {'reason': 'source_archive_changed'}
        raise error
    if change.guard()['revision'] != revision:
        raise RuntimeError('MO2 state changed during archive verification; inspect installed outcome')
    try:
        verify_archive_identity(archive, expected)
    except ArchiveEvidenceChanged as error:
        error.bridge_failure = {'reason': 'source_archive_changed'}
        raise
    except (OSError, ValueError) as error:
        error.bridge_failure = {'reason': 'source_archive_identity_unverified'}
        raise
    return pinned is not None


def _approved_archive_state(change, params):
    if any(key in params and params[key] != change.before[field]
           for key, field in (('expected_profile', 'profile'), ('expected_revision', 'revision'))):
        raise ValueError('Profile or state changed; read snapshot again before installing an archive')
    change.ops.check_write_policy()


@contextmanager
def _install_plan(ops, params):
    _fields(params, _ARCHIVE_OPTIONS | {'active'})
    _boolean(params, 'active')
    expected_hash = params.get('expected_sha256')
    if 'expected_sha256' in params:
        if not isinstance(expected_hash, str) or re.fullmatch(r'[0-9a-fA-F]{64}', expected_hash) is None:
            raise ValueError('expected_sha256 must contain exactly 64 hexadecimal characters')
        expected_hash = expected_hash.lower()
    name = _new_name(ops, params['name'])
    priority = _priority(ops, params['priority'], creating=True) if 'priority' in params else None
    archive = archive_path(params['archive'])
    with ExitStack() as source_pin:
        pinned = source_pin.enter_context(pin_install_archive(archive))
        identity = _archive_hash(ops, archive)
        if pinned is not None:
            require_matching_archive_identity(pinned, identity)
        plan = {'name': name, 'archive': archive, 'archive_identity': identity,
                'active': params.get('active'), 'priority': priority}
        if expected_hash is not None:
            if identity['sha256'] != expected_hash:
                raise ValueError('Source archive does not match expected_sha256. Review its current checksum before retrying.')
            plan['expected_sha256'] = expected_hash
        yield plan, source_pin.close if pinned is not None else None


def _facts(items, *, skip=(), permit_active=(), provider_mods=None, resolver=None):
    skip, permit = set(map(windows_name_key, skip)), set(map(windows_name_key, permit_active))
    providers = ProviderIndex(provider_mods) if provider_mods is not None else None
    result = []
    for item in sorted(items, key=lambda value:value['priority']):
        key = windows_name_key(item['name'])
        if key in skip:
            continue
        row = {key:value for key,value in item.items() if key not in {'priority','display_name','version','latest_known_version','nexus_id','load_order'}}
        if key in permit:
            row.pop('active', None)
        if providers is not None:
            row.update(provider_identity(item, providers, resolver))
        result.append(row)
    return result


def _existing_preserved(change, current, new_name, *, permit_active=()):
    before_mods = change.comparison_before['mods']
    current_mods = comparison_mods(change.ops,current['mods'])
    old_names = {windows_name_key(item['name']) for item in before_mods}
    observed = [item for item in current_mods if windows_name_key(item['name']) in old_names]
    if _facts(observed, permit_active=permit_active) != _facts(before_mods, permit_active=permit_active):
        raise RuntimeError('Existing mod identity, activation or relative order changed during the operation')
    if {windows_name_key(item['name']) for item in current_mods} != old_names | {windows_name_key(new_name)}:
        raise RuntimeError('Unexpected mod inventory change during the operation')


def _mod_snapshot(current, name):
    key = windows_name_key(name)
    found = [item for item in current['mods'] if windows_name_key(item['name']) == key]
    if len(found) != 1:
        raise RuntimeError('New mod identity is missing or ambiguous: ' + name)
    return found[0]


def _save_plugins(change, *, before_reorder=None):
    current = change.guard()
    order = [item['name'] for item in sorted(current['plugins'], key=lambda value:value['priority'])]
    states = {item['name']:item['active'] for item in current['plugins']}
    primary = list(change.ops.o.managedGame().primaryPlugins())
    validate_plugin_state(current['plugins'], order, states, primary, order)
    commit = PluginPersistence(change.ops.o, change.ops.m, change.ops.wait_until)
    change.step('verify-plugin-save')

    def before_write():
        if change.guard()['plugins'] != current['plugins']:
            raise RuntimeError('Live plugins changed before the save signal')
        if before_reorder is not None:
            # setLoadOrder changes priorities but the save signal refreshes
            # active indexes. Late locks still refer to the pre-setter view.
            change.retain_locks(check_lock_plan(change.ops, before_reorder, order, states))
        change.require_plugin_save(current['plugins'], before_reorder)

    # Advance only after both files and the live indexes have been verified.
    result = commit.commit(order, states, before_write=before_write)
    change.saved_plugins = current['plugins']
    change.initial_files = None
    return result


def _move(change, name, priority):
    current = change.guard()
    if change.progress['action'] != 'create_separator' and _mod_snapshot(current, name)['active']:
        raise RuntimeError('Staged mod unexpectedly active before priority change')
    change.step('set-new-mod-priority', mutating=True)
    actual = change.ops.move_mod(name, priority)
    if actual != priority:
        raise RuntimeError('MO2 did not apply the requested new mod priority')
    change.completed(mod=name, priority=priority)


def create_separator(ops, params, backup):
    with _Change(ops, backup, 'create_separator') as change:
        _fields(params, {'name','priority'})
        name = _new_name(ops, params['name'], separator=True)
        priority = _priority(ops, params['priority'], creating=True) if 'priority' in params else None
        saved = ModListPersistence(ops.o, ops.wait_until)
        change.guard(unchanged=True)
        change.step('create-separator', mutating=True)
        created = ops.o.createMod(ops.m.GuessedString(name))
        if created is None:
            raise RuntimeError('MO2 did not create the separator')
        change.completed(created=name)
        change.guard()
        ops.refresh()
        current = change.guard()
        if not ops.mod(name).isSeparator():
            raise RuntimeError('MO2 did not recognize the new separator')
        if priority is not None:
            _move(change, name, priority)
        def check():
            current = change.guard()
            _existing_preserved(change, current, name)
            if not _mod_snapshot(current, name)['separator']:
                raise RuntimeError('Separator identity changed')
            if _facts(current['plugins'],provider_mods=comparison_mods(ops,current['mods']),resolver=ops.o.resolvePath) != _facts(change.before['plugins'],provider_mods=change.comparison_before['mods'],resolver=ops.o.resolvePath):
                raise RuntimeError('Plugin state changed during separator creation')
        current = change.guard()
        change.step('verify-mod-save')
        persistence = saved.verify(current['mods'], check)
        check()
        observed = _mod_snapshot(change.guard(), name)
        return {'name':name, 'priority':observed['priority'], 'separator':True, **persistence}


def remove_empty_separator(ops, params, backup):
    with _Change(ops, backup, 'remove_empty_separator') as change:
        _fields(params, {'mod'})
        if params.get('expected_revision') != change.before['revision']:
            raise ValueError('MO2 state changed before separator removal')
        name = params['mod']
        mod = ops.mod(name, writable=True)
        root = Path(mod.absolutePath())
        if (not mod.isSeparator() or mod.name() != name or root.name != name
                or root.parent != Path(ops.o.modsPath())):
            raise ValueError('Only exact empty separators can be removed through this tool')
        saved = ModListPersistence(ops.o, ops.wait_until)
        before = change.before
        files, _ = ops._prepare_routine_profile_files(
            before, backup, ('modlist.txt',),
            lambda files: ops._verify_saved_mod_baseline(before, before['mods'], files))
        mods = ops.o.modList()
        with observe_empty_separator(root):
            ops._require_routine_profile_files(before, files)
            mod = ops.mod(name, writable=True)
            if not mod.isSeparator() or mod.name() != name or Path(mod.absolutePath()) != root:
                raise ValueError('Separator identity changed before removal')
            ops.check_write_policy()
            change.guard_context()
        change.step('native-remove')
        change.progress['changes_may_have_occurred'] = True
        removed = mods.removeMod(mod)
        change.completed(native_remove_returned=bool(removed), mod=name)
        change.guard_context()
        change.step('refresh-after-native-remove')
        ops.refresh()
        if not removed:
            raise RuntimeError('MO2 did not confirm separator removal; inspect the folder and saved state')
        change.step('verify-removed-mod-save')
        planned = _facts(change.comparison_before['mods'], skip=(name,))

        def check():
            current = change.guard()
            _require_absent(root)
            if _facts(comparison_mods(ops, current['mods'])) != planned:
                raise RuntimeError('Separator removal or surviving mod state was not confirmed')
            return current

        persistence = saved.verify(check()['mods'], check)
        return {'removed': True, 'name': name, **persistence}


def _unchanged_plugins(change, current):
    if _facts(current['plugins'],provider_mods=comparison_mods(change.ops,current['mods']),resolver=change.ops.o.resolvePath) != _facts(change.comparison_before['plugins'],provider_mods=change.comparison_before['mods'],resolver=change.ops.o.resolvePath):
        raise RuntimeError('Existing plugin identity, state or relative order changed during archive staging')


def check_activation_locks(ops, current, *plans):
    """Prove every proposed active order, including both providers together.

    Newly visible plugins have no guaranteed enabled default. Keep None until
    MO2 has exposed their actual state. Plans use Windows filename keys.
    """
    observed = {plugin_filename_key(row['name']): row['active'] for row in current['plugins']}
    projections = []
    for plan in plans:
        if plan is None:
            continue
        states = {key: item['active'] if item['active'] is not None else observed.get(key)
                  for key, item in plan['expected'].items()}
        projection = plan['order'], states
        # A provider change often has identical intermediate and final orders.
        if projection not in projections:
            projections.append(projection)
    if not projections:
        return {}
    return check_lock_plan(ops, current, *projections[0], *projections[1:])


def _commit_activation_order(change, activation, current, *, permit_active=()):
    """Complete a preplanned insertion after MO2's native master repair.

    Verify all non-order facts first, then bind the corrective setter to that
    exact observed revision. Later user/callback work is never rolled back.
    """
    ops = change.ops
    _existing_preserved(change,current,activation['new_mod'],permit_active=permit_active)
    if not activation['introduced']:
        verify_activation(ops,activation,current)
        return
    verify_activation(ops,activation,current,before_order_commit=True)
    names = {plugin_filename_key(item['name']):item['name'] for item in current['plugins']}
    order = [names[name] for name in activation['order']]
    actual = [item['name'] for item in sorted(current['plugins'],key=lambda item:item['priority'])]
    if actual == order:
        verify_activation(ops,activation,current)
        return
    if ops.o.appVersion().displayString() != '2.5.2':
        raise RuntimeError('Unrecognized native plugin ordering version; no order setter applied')
    fingerprint = native_relationship_order(activation,ops.o.pluginList().pluginNames(),
        list(ops.o.managedGame().primaryPlugins()),current['plugins'])
    if list(map(plugin_filename_key, actual)) != fingerprint:
        raise RuntimeError('Unrecognized plugin order change during refresh; no order setter applied')
    revision = current['revision']
    write_json(change.backup/'activation-order-plan.json',{
        'observed_revision':revision,'order':order,
        'existing_order':activation['existing_order'],
        'introduced':activation['introduced'],'native_relationship_fingerprint':fingerprint})
    if change.guard()['revision'] != revision:
        raise RuntimeError('MO2 state changed before planned insertion commit; no order setter applied')
    # Header files are outside snapshot revision; verify them independently.
    if read_headers(ops,activation['new_mod']) != activation['headers']:
        raise RuntimeError('New plugin headers changed before planned insertion commit')
    current = change.guard()
    if current['revision'] != revision:
        raise RuntimeError('MO2 state changed before planned insertion commit; no order setter applied')
    change.check_activation(current, activation)
    change.step('commit-planned-plugin-insertion',mutating=True)
    ops.o.pluginList().setLoadOrder(order)
    change.completed(plugin_order=order)
    verify_activation(ops,activation,change.guard())
    _save_plugins(change, before_reorder=current)
    verify_activation(ops,activation,change.guard())


def _after_plugin_save(saved, check):
    # The plugin commit can pump events after modlist.txt first matched.
    # Compare against the same snapshot that passed the operation checks.
    current = check()
    matches, reason = saved.saved_matches(saved.read_saved_bytes(), current['mods'])
    if not matches:
        raise RuntimeError('Saved mod order changed after plugin verification: ' + reason)
    return current


def _install(change, plan, *, check_saved_profile, release_source_pin, checkpoint=None, stage_source_pin=None):
    ops = change.ops
    saved = ModListPersistence(ops.o, ops.wait_until)
    PluginPersistence(ops.o, ops.m, ops.wait_until)
    archive, proof = plan['archive'], plan['archive_identity']
    if release_source_pin is None:
        change.guard(unchanged=True)
        _same_archive(ops, archive, proof)
    change.guard(unchanged=True)
    _new_name(ops, plan['name'])
    write_json(change.backup / 'archive-install-plan.json', {
        **{key:value for key,value in plan.items() if key!='archive'}, 'archive':str(archive)})
    change.guard(unchanged=True)
    installer = getattr(ops, 'archive_installer', nullcontext)
    with installer():
        change.confirm_profile(check_saved_profile)
        verify_archive_identity(archive, proof)
        if release_source_pin is not None:
            # Native MO2 receives the path with its original sharing behavior.
            release_source_pin()
        change.step('native-install', mutating=True)
        created = ops.o.installMod(str(archive), plan['name'])
    if created is None:
        current = change.guard()
        if current['revision'] != change.before['revision']:
            raise RuntimeError('Installer returned no mod after changing state; inspect before retrying')
        return {'installed':False,'changes_may_have_occurred':True,
                'reason':'Installer returned no mod; no visible model change, but partial files cannot be ruled out'}, False
    installed_name = created.name()
    change.progress['staged_mod'] = {'name': installed_name}
    change.completed(installed=installed_name)
    if installed_name != plan['name']:
        raise RuntimeError('Installer returned an unexpected mod name; inspect partial installation')
    if checkpoint is not None:
        _write_update_checkpoint(change, checkpoint, 'staged', replacement={
            'name': installed_name, 'path': str(created.absolutePath()), 'active': None, 'priority': None})
    current = change.refresh_archive()
    _existing_preserved(change,current,installed_name)
    # MO2 core creates regular mods disabled. Third-party installed callbacks may
    # enable one: report that partial outcome, never pretend proof preceded it.
    staged_active = _mod_snapshot(current,installed_name)['active']
    change.progress['staged_mod']['active_when_staged'] = staged_active
    if staged_active:
        raise RuntimeError('Native installer unexpectedly enabled the new mod before activation preflight')
    _unchanged_plugins(change,current)
    source_pinned = _verify_source_after_install(change, archive, proof, current['revision'],
                                                stage_source_pin=stage_source_pin)
    activation = None
    if plan['active'] is True:
        headers = read_headers(ops,installed_name)
        staged = change.guard()
        staged = {**staged,'mods':comparison_mods(ops,staged['mods'])}
        activation = plan_activation(ops,change.comparison_before,staged,installed_name,headers,target_priority=plan['priority'])
    if plan['priority'] is not None:
        if activation is not None:
            change.check_activation(staged, activation)
        _move(change,installed_name,plan['priority'])
        _unchanged_plugins(change,change.guard())
    if activation is not None:
        current = change.guard()
        _unchanged_plugins(change,current)
        if read_headers(ops,installed_name)!=headers:
            raise ValueError('New plugin headers changed before activation')
        verify_activation_providers(ops,current,activation['provider_keys'])
        change.check_activation(current, activation)
        change.step('set-new-mod-active',mutating=True)
        ops.o.modList().setActive(installed_name,True)
        change.completed(mod=installed_name,active=True)
        _commit_activation_order(change, activation, change.refresh_archive())
    def check():
        current = change.guard()
        _existing_preserved(change,current,installed_name)
        new = _mod_snapshot(current,installed_name)
        if new['active']!=(plan['active'] is True):
            raise RuntimeError('MO2 did not apply the requested new mod activation')
        if plan['priority'] is not None and new['priority']!=plan['priority']:
            raise RuntimeError('MO2 did not apply the requested new mod priority')
        if activation is None:
            _unchanged_plugins(change,current)
        else:
            verify_activation(ops,activation,current)
        return current
    current = check()
    change.step('verify-mod-save')
    persistence = saved.verify(current['mods'],check)
    plugin_save = _save_plugins(change)
    current = _after_plugin_save(saved, check)
    observed = _mod_snapshot(current,installed_name)
    verify_retained_locks(ops, change.plugin_locks)
    return {'installed':True,'name':observed['name'],'active':observed['active'],
            'priority':observed['priority'],'archive_sha256':plan['archive_identity']['sha256'],
            **persistence,**plugin_save,'verified_files':plugin_save['verified_files']+['modlist.txt']}, source_pinned


def install_archive(ops, params, backup, *, check_saved_profile):
    with _Change(ops, backup, 'install_archive') as change:
        _approved_archive_state(change, params)
        with _install_plan(ops, params) as (plan, release_source_pin):
            result, _ = _install(change, plan, check_saved_profile=check_saved_profile,
                                 release_source_pin=release_source_pin)
            return result


def _update_mod_record(row):
    return {key: row[key] for key in ('name', 'path', 'active', 'priority')}


def _write_update_checkpoint(change, checkpoint, phase, **fields):
    data = {**checkpoint, **fields, 'phase': phase}
    write_json(contained_path(change.backup, 'staged-update.json'), data)
    checkpoint.update(data)


def _capture_update_checkpoint(change, checkpoint, plan, current, *, stage_resources, source_pinned=False):
    replacement = _update_mod_record(_mod_snapshot(current, plan['name']))
    original = _mod_snapshot(current, checkpoint['original']['name'])
    reason = None
    proof = None
    verification_failure = None
    original_path = Path(checkpoint['original']['path'])
    intended_path = Path(change.before['paths']['mods']) / plan['name']
    change.step('verify-staged-payload')
    if original['active'] != checkpoint['original']['active'] or Path(original['path']) != original_path:
        verification_failure = ValueError('The original mod no longer matches its recorded path or activation')
    elif replacement['active'] or Path(replacement['path']) != intended_path:
        verification_failure = ValueError('The staged replacement is not disabled at its expected path')
    elif plan['archive'].suffix.casefold() != '.zip':
        reason = 'Automatic stage verification requires a simple ZIP'
    else:
        try:
            if staged_directory_identity(original_path) != checkpoint['original_identity']:
                raise ValueError('The original mod directory changed since preflight')
            profile_hashes = staged_profile_hashes(current)
            capture = capture_staged_payload_with_evidence
            if source_pinned:
                capture = partial(capture, source_pinned=True)
            proof, evidence = change.ops.archive_verifier.run(
                capture, plan['archive'], plan['archive_identity'], intended_path, retry_interrupted=True)
            stage_resources.callback(evidence.close)
        except StagedPayloadUnsupportedLayout as error:
            reason = str(error)
        except (OSError, ValueError, RuntimeError) as error:
            verification_failure = error
    if change.guard()['revision'] != current['revision']:
        raise RuntimeError('MO2 state changed during staged payload verification; inspect the original job')
    if proof is not None:
        if staged_profile_hashes(current) != profile_hashes:
            raise RuntimeError('Saved profile files changed during staged payload verification; inspect the original job')

        def recheck_payload(*, held=None):
            confirm_staged_payload_current(intended_path, evidence, held=held)

        change.step('recheck-staged-payload-after-verification')
        recheck_payload()
        state_hash = stage_state_digest(current, protected_mods=(original['name'], replacement['name']))
        _write_update_checkpoint(change, checkpoint, 'verified', replacement=replacement, proof=proof,
                                 verified_revision=current['revision'], state_sha256=state_hash,
                                 state_proof_version=STAGED_STATE_PROOF_VERSION,
                                 saved_profile_hashes=profile_hashes)
        return recheck_payload
    if verification_failure is None:
        _write_update_checkpoint(change, checkpoint, 'staged', replacement=replacement, proof_reason=reason)
        return None

    error_code = 'staged_payload_verification_failed'
    reason = str(verification_failure)[:240] or 'The archive and staged files could not be matched'
    if isinstance(verification_failure, OSError):
        error_code = 'staged_payload_read_failed'
        reason = 'A source, staged file, or saved profile list could not be read'
    elif isinstance(verification_failure, ArchiveVerificationError):
        error_code = verification_failure.reason
    elif isinstance(verification_failure, StagedPayloadMismatch):
        error_code = 'staged_payload_mismatch'
    elif isinstance(verification_failure, StagedPayloadEvidenceChanged):
        error_code = 'staged_payload_evidence_changed'
    _write_update_checkpoint(change, checkpoint, 'staged', replacement=replacement,
                             proof_reason=reason, proof_failure=error_code)
    if checkpoint['activate_update']:
        verification_failure.bridge_failure = {'reason': error_code, 'message': reason}
        raise verification_failure
    return None


def _plan_update_activation(change, name, original):
    if not original['active']:
        return None, None, None
    change.step('verify-staged-plugin-activation')
    ops = change.ops
    headers = read_headers(ops, name)
    staged = change.guard()
    _unchanged_plugins(change, staged)
    _existing_preserved(change, staged, name)
    staged = {**staged, 'mods': comparison_mods(ops, staged['mods'])}
    activation = plan_activation(ops, change.comparison_before, staged, name, headers,
                                 disabling=original['name'], target_priority=original['priority'])
    intermediate = plan_activation(ops, change.comparison_before, staged, name, headers,
                                   target_priority=original['priority'])
    activation['native_seed'] = intermediate['order']
    return activation, intermediate, headers


def _apply_update_activation(change, name, original, activation, intermediate, headers, *, recheck_payload=None):
    old_name = original['name']
    ops = change.ops
    if recheck_payload is not None:
        change.step('recheck-staged-payload-before-activation')
        recheck_payload()
    _move(change, name, original['priority'])
    _unchanged_plugins(change, change.guard())
    if activation is None:
        return
    if read_headers(ops, name) != headers:
        raise ValueError('Updated plugin headers changed before activation')
    current = change.guard()
    _unchanged_plugins(change, current)
    _existing_preserved(change, current, name)
    staged = _mod_snapshot(current, name)
    if staged['active'] or staged['priority'] != original['priority']:
        raise RuntimeError('Staged replacement activation or priority changed before enabling it')
    verify_activation_providers(ops, current, activation['provider_keys'])
    change.activation_providers = {'original': old_name, 'replacement': name}
    # Keep an original provider visible until the replacement is enabled.
    # A no-provider gap makes MO2 forget disabled optional states.
    # Keep verified leaves protected through the final lock and policy
    # checks. Release them before handing control to MO2.
    with ExitStack() as pins:
        if recheck_payload is not None:
            change.step('recheck-staged-payload-before-enabling-replacement')
            recheck_payload(held=pins)
        change.check_activation(current, intermediate, activation)
        change.step('activate-updated-version-beside-previous', mutating=True)
    ops.o.modList().setActive(name, True)
    change.completed(mod=name, active=True, previous_still_active=True)
    current = change.refresh_archive()
    if not _mod_snapshot(current, name)['active']:
        raise RuntimeError('MO2 did not enable the replacement; previous version remains enabled')
    _commit_activation_order(change, intermediate, current)
    _save_plugins(change)
    current = change.guard()
    _existing_preserved(change, current, name)
    verify_activation(ops, intermediate, current)
    if read_headers(ops, name) != headers:
        raise ValueError('Updated plugin headers changed before disabling the previous version')
    current = change.guard()
    _existing_preserved(change, current, name)
    verify_activation(ops, intermediate, current)
    staged = _mod_snapshot(current, name)
    if not staged['active'] or staged['priority'] != original['priority']:
        raise RuntimeError('Replacement activation or priority changed before previous version deactivation')
    extra_provider_keys = sorted(set(activation['provider_keys']) - set(intermediate['provider_keys']))
    verify_activation_providers(ops, current, extra_provider_keys)
    with ExitStack() as pins:
        if recheck_payload is not None:
            change.step('recheck-staged-payload-before-disabling-original')
            recheck_payload(held=pins)
        change.check_activation(current, activation)
        change.step('disable-previous-version', mutating=True)
    ops.o.modList().setActive(old_name, False)
    change.completed(mod=old_name, active=False)
    _commit_activation_order(change, activation, change.refresh_archive(), permit_active=(old_name,))


def _verify_update_result(change, name, original, activate, activation, saved):
    old_name = original['name']

    def check():
        current = change.guard()
        _existing_preserved(change, current, name, permit_active=(old_name,) if activate else ())
        previous = _mod_snapshot(current, old_name)
        updated = _mod_snapshot(current, name)
        if previous['active'] != (False if activate else original['active']):
            raise RuntimeError('Previous version activation differs from update plan')
        if updated['active'] != (original['active'] if activate else False):
            raise RuntimeError('Updated version activation differs from update plan')
        if activate and updated['priority'] != original['priority']:
            raise RuntimeError('Updated version priority differs from update plan')
        if not Path(previous['path']).is_dir():
            raise RuntimeError('Previous version folder is missing')
        if activation is None:
            _unchanged_plugins(change, current)
        else:
            verify_activation(change.ops, activation, current)
        return current

    current = check()
    change.step('verify-update-mod-save')
    mod_save = saved.verify(current['mods'], check)
    plugin_save = _save_plugins(change)
    current = _after_plugin_save(saved, check)
    previous = _mod_snapshot(current, old_name)
    updated = _mod_snapshot(current, name)
    verify_retained_locks(change.ops, change.plugin_locks)
    return {'active': updated['active'], 'priority': updated['priority'],
            'previous_mod': old_name, 'previous_mod_preserved': True,
            'previous_mod_active': previous['active'], 'previous_mod_priority': previous['priority'],
            'previous_mod_priority_before_update': original['priority'],
            'update_activated': activate, **mod_save, **plugin_save,
            'verified_files': plugin_save['verified_files'] + ['modlist.txt'],
            'scope': 'New version preserved separately; enabled-state changes affect only the current profile'}


def update_archive(ops, params, backup, *, check_saved_profile, backup_revision):
    with (_Change(ops, backup, 'update_archive') as change,
          ExitStack() as stage_source_pin, ExitStack() as stage_resources):
        _approved_archive_state(change, params)
        _fields(params, _ARCHIVE_OPTIONS | {'mod', 'activate_update'})
        _boolean(params,'activate_update')
        old = ops.mod(params['mod'],writable=True)
        if old.isSeparator():
            raise ValueError('Separators cannot be updated from an archive')
        activate = params.get('activate_update',False)
        if activate and 'priority' in params:
            raise ValueError('An activated update retains the previous mod priority; omit priority')
        old_name=old.name()
        old_record=_mod_snapshot(change.before,old_name)
        try:
            original_identity = staged_directory_identity(Path(old_record['path']))
        except (OSError, ValueError):
            original_identity = None
        change.progress['previous_mod'] = {'name': old_name, 'was_active': old_record['active']}
        options = {key: params[key] for key in _ARCHIVE_OPTIONS if key in params}
        options['active']=False
        with _install_plan(ops,options) as (plan, release_source_pin):
            checkpoint = {
                'schema': 1, 'action': 'update_archive', 'backup_id': change.backup.name,
                'before_revision': backup_revision, 'original': _update_mod_record(old_record),
                'original_identity': original_identity, 'activate_update': activate,
                'archive_sha256': plan['archive_identity']['sha256'],
                'replacement': {'name': plan['name'], 'path': str(Path(change.before['paths']['mods']) / plan['name'])},
            }
            change.guard(unchanged=True)
            _write_update_checkpoint(change, checkpoint, 'intent')
            can_reuse_source_hash = release_source_pin is not None and plan['archive'].suffix.casefold() == '.zip'
            result, source_pinned = _install(
                change, plan, checkpoint=checkpoint, check_saved_profile=check_saved_profile,
                release_source_pin=release_source_pin,
                stage_source_pin=stage_source_pin if can_reuse_source_hash else None)
        if not result['installed']:
            return result
        saved=ModListPersistence(ops.o,ops.wait_until)
        activation=None
        if activate:
            recheck_payload = _capture_update_checkpoint(change, checkpoint, plan, change.guard(),
                                                         stage_resources=stage_resources, source_pinned=source_pinned)
            stage_source_pin.close()
            # Prove the intended headers before even moving the staged entry.
            # Its future priority is modeled while original providers stay active.
            activation, intermediate, headers = _plan_update_activation(change, result['name'], old_record)
            change.check_activation(change.guard(), intermediate, activation)
            _write_update_checkpoint(change, checkpoint, 'activation_started')
            _apply_update_activation(change, result['name'], old_record, activation, intermediate, headers,
                                     recheck_payload=recheck_payload)
        verified = _verify_update_result(change, result['name'], old_record, activate, activation, saved)
        if activate:
            if recheck_payload is not None:
                change.step('recheck-activated-stage-payload')
                recheck_payload()
            _write_update_checkpoint(change, checkpoint, 'completed')
        else:
            _capture_update_checkpoint(change, checkpoint, plan, change.guard(),
                                       stage_resources=stage_resources, source_pinned=source_pinned)
        return {**result, **verified, **stage_payload_warnings(checkpoint)}


def _removal_plan(change, name):
    before = change.comparison_before
    providers = ProviderIndex(before['mods'])
    primary = set(map(plugin_filename_key, change.ops.o.managedGame().primaryPlugins()))
    removed = set()
    for plugin in before['plugins']:
        if provider_identity(plugin, providers, change.ops.o.resolvePath)['origin'] != windows_name_key(name):
            continue
        origins = change.ops.o.getFileOrigins(plugin['name'])
        if not isinstance(origins,(list,tuple)) or set(map(windows_name_key, origins)) != {windows_name_key(name)}:
            raise ValueError('Alternate plugin providers prevent safe removal: ' + plugin['name'])
        if plugin_filename_key(plugin['name']) in primary:
            raise ValueError('Primary game plugins cannot be removed')
        removed.add(plugin_filename_key(plugin['name']))
    surviving = [item for item in before['plugins'] if plugin_filename_key(item['name']) not in removed]
    order = [item['name'] for item in sorted(surviving,key=lambda value:value['priority'])]
    states = {item['name']:item['active'] for item in surviving}
    validate_plugin_state(surviving,order,states,list(change.ops.o.managedGame().primaryPlugins()),order)
    if not any(item['name'].casefold().endswith('.esp') and not item['master']
               and plugin_filename_key(item['name']) not in primary for item in surviving):
        raise ValueError('No surviving ordinary ESP is available to verify native saved plugin lists')
    if removed:
        change.plugin_locks = check_lock_plan(change.ops, change.before, order, states)
    return {'mods':_facts(before['mods'],skip=(name,)), 'plugins':_facts(surviving,provider_mods=before['mods'],resolver=change.ops.o.resolvePath),
            'order':order,'states':states,'removed_plugins':sorted(removed)}


def _require_absent(root):
    try:
        root.lstat()
    except FileNotFoundError:
        return
    raise RuntimeError('Removed mod folder is still present')


def _check_removal_providers(ops, current, plan, root, evidence):
    # Native plugin origins can lag the directory index. The worker already
    # inventoried the target. Query the VFS only for affected visible plugins.
    keys = getattr(evidence, 'root_plugins', None)
    if keys is None:
        raise ValueError('Removal target verification did not return matching evidence')
    dropping = set(plan['removed_plugins'])
    if not dropping <= keys:
        raise ValueError('A planned plugin is missing from the removal target')
    if not keys:
        return
    target = windows_name_key(root.name)
    unmatched = set(keys)
    for plugin in current['plugins']:
        name = plugin['name']
        key = plugin_filename_key(name)
        if key not in keys:
            continue
        unmatched.discard(key)
        origins = ops.o.getFileOrigins(name)
        path = ops.o.resolvePath(name)
        if (not isinstance(origins, (list, tuple)) or not origins
                or not all(isinstance(value, str) and value for value in origins)
                or not isinstance(path, str) or not Path(path).is_absolute()):
            raise ValueError('Unverified removal provider: ' + name)
        indexed = windows_name_key(origins[0]) == target
        if indexed != (Path(path) == root / name) or indexed != (key in dropping):
            raise ValueError('Removal winner changed before native removal: ' + name)
        if indexed and set(map(windows_name_key, origins)) != {target}:
            raise ValueError('Alternate plugin providers prevent safe removal: ' + name)
    if unmatched and ops.is_active(root.name):
        raise ValueError('An enabled removal target contains plugins missing from the current model')


def remove_mod(ops, params, backup, *, check_saved_profile):
    with _Change(ops, backup, 'remove_mod') as change:
        def report(phase):
            reporter = getattr(ops, 'report_job_phase', None)
            if reporter is not None:
                reporter(phase)

        recovery = {'payload_backup_created': False, 'restoring_mod_files_requires_user_backup': True}
        change.progress.update(recovery)
        _fields(params, {'mod', 'acknowledge_shared_folder', 'expected_removal_scope'})
        if params.get('acknowledge_shared_folder') is not True:
            raise ValueError('Removing a mod affects every profile. Explicitly acknowledge_shared_folder=true.')
        ops.check_removal_policy()
        name = params['mod']
        scope = capture_removal_scope(ops, name)
        if params.get('expected_removal_scope') != scope['revision']:
            raise ValueError('Removal scope changed or was not supplied. Review mod_profile_usage before removing.')
        root = Path(scope['path'])
        identity = scope['directory_identity']
        plan = _removal_plan(change, name)
        saved = ModListPersistence(ops.o, ops.wait_until)
        PluginPersistence(ops.o, ops.m, ops.wait_until)
        write_json(change.backup / 'removal-intent.json', {'schema': 1, 'action': 'remove_mod',
                                                          'scope': scope, **recovery})
        change.step('validate-removal-target')
        report('validating-removal-target')
        with observe_removal_target(root, identity) as verify_current:
            evidence = ops.archive_verifier.run(validate_removal_target, root, identity)
            current = change.guard(unchanged=True)
            with observe_removal_scope(ops, scope, partial(change.confirm_profile, check_saved_profile)):
                mod = ops.mod(name, writable=True)
                if mod.name() != name or Path(mod.absolutePath()) != root or mod.isSeparator():
                    raise ValueError('Removal target changed before native removal')
                mods = ops.o.modList()
                report('removing-mod')
                change.step('native-remove')
                ops.check_removal_policy()
                if plan['removed_plugins']:
                    change.retain_locks(check_lock_plan(ops, current, plan['order'], plan['states']))
                _check_removal_providers(ops, current, plan, root, evidence)
                change.guard_context()
            verify_current(evidence)
            # Only native removal can change state. Checks above may refuse
            # permission or a scope change without changing any mod files.
            change.progress['changes_may_have_occurred'] = True
            removed = mods.removeMod(mod)
        change.completed(native_remove_returned=bool(removed),mod=name)
        if not removed:
            raise RuntimeError('MO2 did not confirm mod removal; inspect the folder and saved state before retrying')
        change.guard_context()
        change.step('refresh-after-native-remove')
        report('refreshing-after-removal')
        ops.refresh()
        change.guard_context()

        report('verifying-removal-saved-state')
        def check():
            current = change.guard()
            key = windows_name_key(name)
            if any(windows_name_key(item['name']) == key for item in current['mods']):
                raise RuntimeError('Removed mod is still present')
            _require_absent(root)
            if _facts(comparison_mods(ops,current['mods'])) != plan['mods']:
                raise RuntimeError('Other mod identity, order or enabled state changed during removal')
            if _facts(current['plugins'],provider_mods=comparison_mods(ops,current['mods']),resolver=ops.o.resolvePath) != plan['plugins']:
                raise RuntimeError('Surviving plugin identity, headers, order or enabled state changed during removal')
            return current
        survivors = check()['plugins']
        change.step('persist-removed-plugin-lists')
        plugin_save = PluginPersistence(ops.o, ops.m, ops.wait_until)

        def before_write():
            ops.check_write_policy()
            change.guard_context()
            change.require_plugin_save(survivors)

        persistence = plugin_save.commit(plan['order'], plan['states'], before_write=before_write,
                                         reuse_saved=not plan['removed_plugins'])
        change.step('verify-removed-mod-save')
        mod_save = saved.verify(check()['mods'], check)
        current = check()
        plugins = sorted(current['plugins'], key=lambda row: row['priority'])
        enabled = [row['load_order'] for row in plugins if row['active']]
        if enabled != list(range(len(enabled))) or any(row['load_order'] != -1 for row in plugins if not row['active']):
            raise RuntimeError('MO2 derived plugin indexes changed while verifying removal')
        if persistence.get('reused_saved_plugin_lists'):
            matches = plugin_save.matching_native_saved_bytes(plan['order'], plan['states']) is not None
            reason = 'native file bytes or identity could not be verified'
        else:
            matches, reason = plugin_save.saved_matches(plan['order'], plan['states'])
        if not matches:
            raise RuntimeError('Saved plugin state changed while verifying removal: ' + reason)
        verify_retained_locks(ops, change.plugin_locks)
        return {'removed': True, 'name': name, 'removed_plugins': plan['removed_plugins'],
                **recovery, 'approved_removal_scope': scope['revision'],
                **persistence,**mod_save,
                'verified_files':persistence['verified_files']+['modlist.txt'],
                'scope': 'Shared Mods folder. Recovery records preserve profile state only.'}
