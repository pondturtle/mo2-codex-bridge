"""Validated native mod operations with verified saved state and recovery evidence."""
from contextlib import contextmanager, ExitStack, nullcontext
import json
import re
from pathlib import Path

from .archive_worker import (
    ArchiveEvidenceChanged, ArchiveVerificationError, archive_identity, archive_path,
    pin_install_archive, require_matching_archive_identity, validate_archive, verify_archive_identity,
)
from .common import contained_path, digest, safe_name, write_json
from .mod_persistence import ModListPersistence
from .persistence import PluginPersistence
from .order_recovery import recovery_context, validate_plugin_state
from .plugin_identity import plugin_filename_key, windows_name_key
from .profile_usage import capture_removal_scope
from .prospective_plugins import (
    comparison_mods, native_relationship_order, plan_activation, provider_identity, read_headers,
    verify_activation, verify_activation_providers,
)
from .removal_target import observe_removal_target, validate_removal_target
from .staged_payload import (
    StagedPayloadEvidenceChanged, StagedPayloadMismatch, capture_staged_payload_with_evidence,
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
        self.metadata_aliases = []
        baseline = self.before if comparison_snapshot is None else comparison_snapshot
        self.comparison_before = {**baseline,'mods':comparison_mods(ops,baseline['mods'],self.metadata_aliases)}
        if self.metadata_aliases:
            write_json(self.backup/'metadata-identity-proof.json',{'mod_aliases':self.metadata_aliases})

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        if error is not None:
            nested = getattr(error, 'recovery_details', None)
            if isinstance(nested, dict):
                self.progress['nested_failure'] = nested
                if nested.get('changes_may_have_occurred') is True:
                    self.progress['changes_may_have_occurred'] = True
            error.recovery_details = {**self.progress, 'backup_id':self.backup.name,
                'automatic_rollback_attempted':False}
        return False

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

    def step(self, stage, *, mutating=False):
        self.progress['stage'] = stage
        if mutating:
            self.ops.check_write_policy()
            self.progress['changes_may_have_occurred'] = True

    def completed(self, **value):
        self.progress['completed_steps'].append(value)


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


def _verify_source_after_install(change, archive, expected, revision):
    """Recheck the original source before moving or enabling the staged mod."""
    ops = change.ops
    change.step('verify-installed-archive')
    try:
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
    result = []
    for item in sorted(items, key=lambda value:value['priority']):
        key = windows_name_key(item['name'])
        if key in skip:
            continue
        row = {key:value for key,value in item.items() if key not in {'priority','display_name','version','latest_known_version','nexus_id','load_order'}}
        if key in permit:
            row.pop('active', None)
        if provider_mods is not None:
            row.update(provider_identity(item,provider_mods,resolver))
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


def _save_plugins(change):
    current = change.guard()
    order = [item['name'] for item in sorted(current['plugins'], key=lambda value:value['priority'])]
    states = {item['name']:item['active'] for item in current['plugins']}
    primary = list(change.ops.o.managedGame().primaryPlugins())
    validate_plugin_state(current['plugins'], order, states, primary, order)
    commit = PluginPersistence(change.ops.o, change.ops.m, change.ops.wait_until)
    change.step('verify-plugin-save')
    result = commit.commit(order, states, before_write=change.guard)
    change.guard()
    return result


def _move(change, name, priority):
    change.guard()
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


def _unchanged_plugins(change, current):
    if _facts(current['plugins'],provider_mods=comparison_mods(change.ops,current['mods']),resolver=change.ops.o.resolvePath) != _facts(change.comparison_before['plugins'],provider_mods=change.comparison_before['mods'],resolver=change.ops.o.resolvePath):
        raise RuntimeError('Existing plugin identity, state or relative order changed during archive staging')


def _commit_activation_order(change, activation, *, permit_active=()):
    """Complete a preplanned insertion after MO2's native master repair.

    Verify all non-order facts first, then bind the corrective setter to that
    exact observed revision. Later user/callback work is never rolled back.
    """
    ops = change.ops
    current = change.guard()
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
    if change.guard()['revision'] != revision:
        raise RuntimeError('MO2 state changed before planned insertion commit; no order setter applied')
    change.step('commit-planned-plugin-insertion',mutating=True)
    ops.o.pluginList().setLoadOrder(order)
    change.completed(plugin_order=order)
    verify_activation(ops,activation,change.guard())
    _save_plugins(change)
    verify_activation(ops,activation,change.guard())


def _install(change, plan, *, check_saved_profile, release_source_pin, checkpoint=None):
    ops = change.ops
    saved = ModListPersistence(ops.o, ops.wait_until)
    PluginPersistence(ops.o, ops.m, ops.wait_until)
    change.guard(unchanged=True)
    archive, proof = plan['archive'], plan['archive_identity']
    if release_source_pin is None:
        _same_archive(ops, archive, proof)
    change.guard(unchanged=True)
    _new_name(ops, plan['name'])
    write_json(change.backup / 'archive-install-plan.json', {
        **{key:value for key,value in plan.items() if key!='archive'}, 'archive':str(archive)})
    change.guard(unchanged=True)
    installer = getattr(ops, 'archive_installer', nullcontext)
    with installer():
        check_saved_profile()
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
                'reason':'Installer returned no mod; no visible model change, but partial files cannot be ruled out'}
    installed_name = created.name()
    change.progress['staged_mod'] = {'name': installed_name}
    change.completed(installed=installed_name)
    if installed_name != plan['name']:
        raise RuntimeError('Installer returned an unexpected mod name; inspect partial installation')
    if checkpoint is not None:
        _write_update_checkpoint(change, checkpoint, 'staged', replacement={
            'name': installed_name, 'path': str(created.absolutePath()), 'active': None, 'priority': None})
    change.guard()
    ops.refresh()
    current = change.guard()
    _existing_preserved(change,current,installed_name)
    # MO2 core creates regular mods disabled. Third-party installed callbacks may
    # enable one: report that partial outcome, never pretend proof preceded it.
    staged_active = _mod_snapshot(current,installed_name)['active']
    change.progress['staged_mod']['active_when_staged'] = staged_active
    if staged_active:
        raise RuntimeError('Native installer unexpectedly enabled the new mod before activation preflight')
    _unchanged_plugins(change,current)
    _verify_source_after_install(change, archive, proof, current['revision'])
    activation = None
    if plan['active'] is True:
        headers = read_headers(ops,installed_name)
        staged = change.guard()
        staged = {**staged,'mods':comparison_mods(ops,staged['mods'])}
        activation = plan_activation(ops,change.comparison_before,staged,installed_name,headers,target_priority=plan['priority'])
    if plan['priority'] is not None:
        _move(change,installed_name,plan['priority'])
        _unchanged_plugins(change,change.guard())
    if activation is not None:
        current = change.guard()
        _unchanged_plugins(change,current)
        if read_headers(ops,installed_name)!=headers:
            raise ValueError('New plugin headers changed before activation')
        verify_activation_providers(ops,current,activation['provider_keys'])
        change.step('set-new-mod-active',mutating=True)
        ops.o.modList().setActive(installed_name,True)
        change.completed(mod=installed_name,active=True)
        change.guard()
        ops.refresh()
        _commit_activation_order(change,activation)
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
    check()
    change.step('verify-mod-save')
    persistence = saved.verify(change.guard()['mods'],check)
    plugin_save = _save_plugins(change)
    check()
    observed = _mod_snapshot(change.guard(),installed_name)
    return {'installed':True,'name':observed['name'],'active':observed['active'],
            'priority':observed['priority'],'archive_sha256':plan['archive_identity']['sha256'],
            **persistence,**plugin_save,'verified_files':plugin_save['verified_files']+['modlist.txt']}


def install_archive(ops, params, backup, *, check_saved_profile):
    with _Change(ops, backup, 'install_archive') as change:
        _approved_archive_state(change, params)
        with _install_plan(ops, params) as (plan, release_source_pin):
            return _install(change, plan, check_saved_profile=check_saved_profile,
                            release_source_pin=release_source_pin)


def _update_mod_record(row):
    return {key: row[key] for key in ('name', 'path', 'active', 'priority')}


def _write_update_checkpoint(change, checkpoint, phase, **fields):
    data = {**checkpoint, **fields, 'phase': phase}
    write_json(contained_path(change.backup, 'staged-update.json'), data)
    checkpoint.update(data)


def _capture_update_checkpoint(change, checkpoint, plan, current):
    replacement = _update_mod_record(_mod_snapshot(current, plan['name']))
    original = _mod_snapshot(current, checkpoint['original']['name'])
    reason = None
    proof = None
    verification_failure = None
    original_path = Path(checkpoint['original']['path'])
    intended_path = Path(change.before['paths']['mods']) / plan['name']
    if not original['active'] or Path(original['path']) != original_path:
        reason = 'The original mod is not active at its recorded path'
    elif replacement['active'] or Path(replacement['path']) != intended_path:
        reason = 'The staged replacement is not disabled at its expected path'
    elif plan['archive'].suffix.casefold() != '.zip':
        reason = 'Automatic stage verification requires a simple ZIP'
    else:
        change.step('verify-staged-payload')
        try:
            if staged_directory_identity(original_path) != checkpoint['original_identity']:
                raise ValueError('The original mod directory changed since preflight')
            profile_hashes = staged_profile_hashes(current)
            proof, evidence = change.ops.archive_verifier.run(
                capture_staged_payload_with_evidence, plan['archive'], plan['archive_identity'], intended_path)
        except (StagedPayloadEvidenceChanged, StagedPayloadMismatch) as error:
            verification_failure = error
            reason = str(error)
        except OSError:
            reason = 'A source, staged file, or saved profile list could not be read'
        except (ValueError, RuntimeError) as error:
            reason = str(error)[:240] or 'The archive and staged files could not be matched'
    if change.guard()['revision'] != current['revision']:
        raise RuntimeError('MO2 state changed during staged payload verification; inspect the original job')
    if proof is not None:
        if staged_profile_hashes(current) != profile_hashes:
            raise RuntimeError('Saved profile files changed during staged payload verification; inspect the original job')

        def recheck_payload():
            confirm_staged_payload_current(intended_path, evidence)

        change.step('recheck-staged-payload-after-verification')
        recheck_payload()
        state_hash = stage_state_digest(current, protected_mods=(original['name'], replacement['name']))
        _write_update_checkpoint(change, checkpoint, 'verified', replacement=replacement, proof=proof,
                                 verified_revision=current['revision'], state_sha256=state_hash,
                                 state_proof_version=STAGED_STATE_PROOF_VERSION,
                                 saved_profile_hashes=profile_hashes)
        return recheck_payload
    _write_update_checkpoint(change, checkpoint, 'staged', replacement=replacement, proof_reason=reason)
    if verification_failure is not None and checkpoint['activate_update']:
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
    # Keep an original provider visible until the replacement is enabled.
    # A no-provider gap makes MO2 forget disabled optional states.
    if recheck_payload is not None:
        change.step('recheck-staged-payload-before-enabling-replacement')
        recheck_payload()
    change.step('activate-updated-version-beside-previous', mutating=True)
    ops.o.modList().setActive(name, True)
    change.completed(mod=name, active=True, previous_still_active=True)
    change.guard()
    ops.refresh()
    current = change.guard()
    if not _mod_snapshot(current, name)['active']:
        raise RuntimeError('MO2 did not enable the replacement; previous version remains enabled')
    _commit_activation_order(change, intermediate)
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
    if recheck_payload is not None:
        change.step('recheck-staged-payload-before-disabling-original')
        try:
            recheck_payload()
        except (OSError, ValueError, RuntimeError):
            change.progress['observed_activation'] = {
                'original': {'name': old_name, 'active': _mod_snapshot(current, old_name)['active']},
                'replacement': {'name': name, 'active': staged['active']},
            }
            change.progress['rollback_skipped_reason'] = (
                'Disabling the replacement could rewrite plugin choices or order after native activation')
            raise
    change.step('disable-previous-version', mutating=True)
    ops.o.modList().setActive(old_name, False)
    change.completed(mod=old_name, active=False)
    change.guard()
    ops.refresh()
    _commit_activation_order(change, activation, permit_active=(old_name,))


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

    check()
    change.step('verify-update-mod-save')
    mod_save = saved.verify(change.guard()['mods'], check)
    plugin_save = _save_plugins(change)
    check()
    current = change.guard()
    matches, reason = saved.saved_matches(saved.read_saved_bytes(), current['mods'])
    if not matches:
        raise RuntimeError('Saved mod order changed after plugin verification: ' + reason)
    previous = _mod_snapshot(current, old_name)
    updated = _mod_snapshot(current, name)
    return {'active': updated['active'], 'priority': updated['priority'],
            'previous_mod': old_name, 'previous_mod_preserved': True,
            'previous_mod_active': previous['active'], 'previous_mod_priority': previous['priority'],
            'previous_mod_priority_before_update': original['priority'],
            'update_activated': activate, **mod_save, **plugin_save,
            'verified_files': plugin_save['verified_files'] + ['modlist.txt'],
            'scope': 'New version preserved separately; enabled-state changes affect only the current profile'}


def update_archive(ops, params, backup, *, check_saved_profile, backup_revision):
    with _Change(ops,backup,'update_archive') as change:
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
            result = _install(change, plan, checkpoint=checkpoint, check_saved_profile=check_saved_profile,
                              release_source_pin=release_source_pin)
        if not result['installed']:
            return result
        saved=ModListPersistence(ops.o,ops.wait_until)
        activation=None
        if activate:
            recheck_payload = _capture_update_checkpoint(change, checkpoint, plan, change.guard())
            # Prove the intended headers before even moving the staged entry.
            # Its future priority is modeled while original providers stay active.
            activation, intermediate, headers = _plan_update_activation(change, result['name'], old_record)
            change.guard()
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
            _capture_update_checkpoint(change, checkpoint, plan, change.guard())
        return {**result, **verified, **stage_payload_warnings(checkpoint)}


def _removal_plan(change, name):
    before = change.comparison_before
    primary = set(map(plugin_filename_key, change.ops.o.managedGame().primaryPlugins()))
    removed = set()
    for plugin in before['plugins']:
        if provider_identity(plugin,before['mods'],change.ops.o.resolvePath)['origin'] != windows_name_key(name):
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
    return {'mods':_facts(before['mods'],skip=(name,)), 'plugins':_facts(surviving,provider_mods=before['mods'],resolver=change.ops.o.resolvePath),
            'order':order,'states':states,'removed_plugins':sorted(removed)}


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
            change.guard(unchanged=True)
            check_saved_profile()
            change.guard_context()
            current_scope = capture_removal_scope(ops, name)
            if current_scope != scope:
                raise ValueError('Removal scope changed before native removal; review mod_profile_usage again')
            mod = ops.mod(name, writable=True)
            if mod.name() != name or Path(mod.absolutePath()) != root or mod.isSeparator():
                raise ValueError('Removal target changed before native removal')
            mods = ops.o.modList()
            report('removing-mod')
            change.step('native-remove')
            ops.check_removal_policy()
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
            try:
                root.lstat()
            except FileNotFoundError:
                pass
            else:
                raise RuntimeError('Removed mod folder is still present')
            if _facts(comparison_mods(ops,current['mods'])) != plan['mods']:
                raise RuntimeError('Other mod identity, order or enabled state changed during removal')
            if _facts(current['plugins'],provider_mods=comparison_mods(ops,current['mods']),resolver=ops.o.resolvePath) != plan['plugins']:
                raise RuntimeError('Surviving plugin identity, headers, order or enabled state changed during removal')
            return current
        check()
        change.step('persist-removed-plugin-lists')
        plugin_save = PluginPersistence(ops.o, ops.m, ops.wait_until)
        persistence = plugin_save.commit(plan['order'], plan['states'], before_write=ops.check_write_policy,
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
        return {'removed': True, 'name': name, 'removed_plugins': plan['removed_plugins'],
                **recovery, 'approved_removal_scope': scope['revision'],
                **persistence,**mod_save,
                'verified_files':persistence['verified_files']+['modlist.txt'],
                'scope': 'Shared Mods folder. Recovery records preserve profile state only.'}
