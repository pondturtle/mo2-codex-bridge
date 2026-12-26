"""Validated native mod operations with verified saved state and recovery evidence."""
from contextlib import contextmanager, ExitStack, nullcontext
from functools import partial
import json
import re
from pathlib import Path

from .archive_worker import (
    ArchiveEvidenceChanged, ArchiveVerificationError, archive_identity, archive_path, check_install_source,
    InstallOrigin, installed_identity,
    pin_install_archive, require_matching_archive_identity, validate_archive, verify_archive_identity,
)
from .common import atomic_write, contained_path, digest, safe_name, write_json
from .mod_persistence import ArchiveModSaves, ModListPersistence
from .mod_rename import regular_mod_name
from .persistence import PluginPersistence, has_save_anchor, plugin_file_lines
from .planned_profile_state import PROFILE_FILES, check_saved_plugins
from .order_recovery import recovery_context, validate_plugin_state
from .plugin_identity import plugin_filename_key, windows_name_key
from .plugin_order_locks import check_lock_plan, verify_retained_locks
from .profile_usage import capture_removal_scope, observe_removal_scope
from .prospective_plugins import (
    ProviderIndex, comparison_mods, native_relationship_order, plan_activation, provider_identity, read_headers,
    verify_activation, verify_activation_providers,
)
from .removal_target import observe_empty_separator, observe_removal_target, validate_removal_target
from .staged_payload import (
    StagedPayloadEvidenceChanged, StagedPayloadMismatch, StagedPayloadUnsupportedLayout,
    capture_staged_payload_with_evidence, check_zip_activation_capacity,
    confirm_staged_payload_current, plugin_free_zip_layout, staged_directory_identity, verify_update_folders,
)
from .staged_recovery import (
    STAGE_CONFIRMATION, STAGED_STATE_PROOF_VERSION, _record_matches,
    stage_payload_warnings, stage_snapshot, stage_state_digest, staged_profile_hashes,
)

_GENERIC = {'expected_profile', 'expected_revision'}
_ARCHIVE_OPTIONS = {'name', 'archive', 'priority', 'expected_sha256', 'acknowledge_unverified_payload'}


class _Change:
    def __init__(self, ops, backup, action, *, comparison_snapshot=None):
        self.ops, self.backup = ops, Path(backup)
        # The dispatch backup and the staged recovery proof have their own
        # full snapshots. This comparison uses installed facts and revision.
        if action in {'install_archive', 'update_archive', 'resume_staged_update'}:
            self.before = ops.snapshot(include_version_notices=False, require_all_mods=True)
        else:
            self.before = ops.snapshot()
        self.context = recovery_context(self.before)
        self.progress = {'stage':'preflight', 'action':action,
                         'changes_may_have_occurred':False, 'completed_steps':[]}
        self.plugin_locks = None
        self.stage_lock_failure = None
        self.activation_providers = None
        self.update_checkpoint = None
        self.staged_revision = None
        self.resume_guard = None
        self.install_name = None
        self.install_origin = None
        self.mod_saves = None
        self.installed_folder = None
        self.verify_only_stage = False
        self.passive_install = False
        self.saved_plugins = self.before['plugins']
        self.initial_files = None
        self.metadata_aliases = []
        baseline = self.before if comparison_snapshot is None else comparison_snapshot
        self.comparison_before = {**baseline,'mods':comparison_mods(ops,baseline['mods'],self.metadata_aliases)}
        if action in {'install_archive', 'update_archive', 'resume_staged_update'}:
            mods = self.comparison_before['mods'] if baseline is self.before else comparison_mods(ops, self.before['mods'])
            self.mod_saves = ArchiveModSaves(mods)
        if self.metadata_aliases:
            write_json(self.backup/'metadata-identity-proof.json',{'mod_aliases':self.metadata_aliases})

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        if error is not None:
            checkpoint = self.update_checkpoint
            if (self.progress['action'] == 'update_archive' and checkpoint is not None
                    and checkpoint.get('phase') == 'verified'
                    and (not checkpoint['activate_update'] or checkpoint.get('final_proof') is not True or
                         getattr(error, 'bridge_failure', {}).get('reason') == 'installed_archive_origin_unverified')):
                # Never turn a failed final proof into resumable approval.
                # Other interruptions before activation retain their valid proof.
                try:
                    _write_update_checkpoint(self, checkpoint, 'staged', proof_failure='final_stage_check_failed',
                                             proof=None)
                except (OSError, ValueError):
                    self.progress['checkpoint_invalidation_failed'] = True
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
            'Inspect the affected providers and saved lists before retrying.')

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

    def refresh_archive(self, *, first=False):
        # A setter has just run. Check the context and policy before refreshing,
        # then read the complete models once MO2 has rebuilt them.
        self.guard_context()
        self.ops.check_write_policy()
        # A rebuild can flush a pending native modlist write before reloading.
        data = self.ops._read_routine_profile_files(self.before, ('modlist.txt',))['modlist.txt']
        if first:
            self.mod_saves.before_first_refresh(data, self.progress['staged_mod'])
        else:
            self.mod_saves.check(data)
        self.ops.refresh_profile(self.before)
        return self.guard()

    def refresh_origin(self):
        # A changed meta.ini may require a worker wait. Run it before acquiring
        # the live/lock/payload proofs, never inside a setter handoff.
        if self.install_origin is not None:
            self.install_origin.refresh(self.ops.archive_verifier)

    def check_origin(self):
        if self.install_origin is not None:
            return self.install_origin.check(self.ops.mod(self.install_name))

    def guard(self, *, unchanged=False, stage_proof=False):
        # Recovery hashes retain notices for both update participants. Routine
        # comparisons use the same revision without querying remote notices.
        if stage_proof:
            checkpoint = self.update_checkpoint
            current = stage_snapshot(self.ops, (checkpoint['original']['name'], checkpoint['replacement']['name']))
        elif self.progress['action'] in {'install_archive', 'update_archive', 'resume_staged_update'}:
            current = self.ops.snapshot(include_version_notices=False, require_all_mods=True)
        else:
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

    def require_plugin_save(self, plugins, before_reorder=None, *, profile_hashes=None, settled=False):
        # A refresh or a Qt wait may have let another writer change the
        # saved choices. Accept a complete native generation only. The disk
        # can still reflect the last verified list, the refresh order before
        # a planned insertion, or the intended result.
        with ExitStack() as pins:
            names = PROFILE_FILES if self.mod_saves is not None else ('plugins.txt', 'loadorder.txt')
            files = self.ops._read_routine_profile_files(self.before, names, pins=pins)
            if self.mod_saves is not None:
                self.mod_saves.check(files['modlist.txt'], settled=settled)
            if profile_hashes is not None and any(digest(data) != profile_hashes[key] for key, data in files.items()):
                raise RuntimeError('Saved profile files changed during staged payload verification; inspect the original job')
            # Reuse preflight proof only for the first signal. It may
            # include inactive, unavailable rows from an earlier native save.
            if self.initial_files and all(files[name] == self.initial_files[name] for name in ('plugins.txt', 'loadorder.txt')):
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
                extra = set(map(plugin_filename_key, plugin_file_lines(files['loadorder.txt'], 'loadorder.txt'))) - current
                if extra and extra <= removed:
                    try:
                        check_saved_plugins(self.ops.o, files, plugins, allow_inactive_unavailable=True)
                    except ValueError as error:
                        reason = str(error)
                    else:
                        return
            error = RuntimeError('Saved plugin choices changed before ' + self.progress['stage'] + ': ' + reason)
            error.bridge_failure = {'reason': 'saved_plugin_choices_changed',
                                    'next_read_only_check': {'action': 'profile_state_diff', 'params': {}}}
            raise error

    def require_stage_locks(self):
        if self.stage_lock_failure is not None:
            raise self.stage_lock_failure

    def check_archive_handoff(self, stage=None, *, plugins=None, passive=False, settled=False):
        """Check the latest authorized generation, not just worker-to-worker stability."""
        # A refusal before a first native setter (including a claimed resume)
        # must not imply that this call wrote a mod.
        prior = self.progress['changes_may_have_occurred']
        self.step(stage or self.progress['stage'], mutating=True)
        self.progress['changes_may_have_occurred'] = prior
        if not passive and stage != 'native-install':
            self.require_stage_locks()
        self.ops._require_index_idle()
        self.guard_context()
        if stage == 'native-install':
            # The caller immediately compares all three files byte-for-byte
            # with the approved backup, before claiming any native effect.
            return
        self.check_origin()
        self.require_plugin_save(self.saved_plugins if plugins is None else plugins, settled=settled)
        if stage is not None:
            # Policy, lock and persistence callbacks may have run since the payload check.
            if self.resume_guard is not None:
                self.resume_guard()
            # A revocation inside the saved-list or recovery checks must
            # stop this setter even if the earlier policy check passed.
            self.ops.check_write_policy()
            self.ops.check_game(self.before)
            self.progress['changes_may_have_occurred'] = True

    def step(self, stage, *, mutating=False):
        self.progress['stage'] = stage
        if mutating:
            self.ops.check_write_policy()
            verify_retained_locks(self.ops, self.plugin_locks)
            # Policy and lock callbacks may have changed either provider.
            if self.update_checkpoint is not None:
                before_install = stage == 'native-install'
                for role in ('original',) if before_install else ('original', 'replacement'):
                    target = self.update_checkpoint[role]
                    mod = self.ops.mod(target['name'])
                    if mod.name() != target['name'] or Path(mod.absolutePath()) != Path(target['path']):
                        raise ValueError('MO2 changed an update target before the native write')
                verify_update_folders(self.update_checkpoint, before_install=before_install)
            elif self.installed_folder is not None:
                self.check_install_folder()
            if stage == 'native-install':
                # Last check after all waits, policy callbacks and native
                # installer preparation, before claiming any native effect.
                available_mod_name(self.ops, self.install_name)
            self.progress['changes_may_have_occurred'] = True

    def check_install_folder(self):
        name, path, identity = self.installed_folder
        mod = self.ops.mod(name)
        if (mod.name() != name or mod.isSeparator() or mod.isBackup() or mod.isOverwrite() or mod.isForeign()
                or Path(mod.absolutePath()) != path
                or staged_directory_identity(path) != identity):
            raise ValueError('The installed mod folder identity changed')

    def check_update_folders(self):
        if self.update_checkpoint is not None:
            verify_update_folders(self.update_checkpoint)
        elif self.installed_folder is not None:
            self.check_install_folder()

    def completed(self, **value):
        self.progress['completed_steps'].append(value)

    def retain_locks(self, locks):
        verify_retained_locks(self.ops, self.plugin_locks, now=locks, allow_new=True)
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


def available_mod_name(ops, value, *, separator=False):
    name = safe_name(value) if separator else regular_mod_name(value)
    if separator and not name.endswith('_separator'):
        name = safe_name(name + '_separator')
    key = windows_name_key(name)
    if not any(windows_name_key(entry) == key for entry in ops.o.modList().allMods()):
        try:
            (Path(ops.o.modsPath()) / name).lstat()
        except FileNotFoundError:
            return name
    raise ValueError('A mod or separator with this name already exists')


def _archive_hash(ops, path, *, inspect=None):
    verifier = getattr(ops, 'archive_verifier', None)
    if verifier is None:
        return archive_identity(path, inspect=inspect)
    return verifier.hash(path, inspect=inspect)


def _same_archive(ops, path, expected):
    if _archive_hash(ops, path) != expected:
        raise ValueError('Archive changed since preflight; inspect before retrying')


def _verify_source_after_install(change, archive, expected, revision, folder, *, stage_source_pin=None):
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
        downloads = change.before['paths']['downloads']
        actual, local, evidence = ops.archive_verifier.run(
            installed_identity, archive, downloads, folder, retry_interrupted=True)
    except ArchiveVerificationError as error:
        error.bridge_failure = {'reason': error.reason}
        raise
    except ArchiveEvidenceChanged as error:
        error.bridge_failure = {'reason': 'source_archive_changed'}
        raise
    except Exception as error:
        if getattr(error, 'bridge_failure', {}).get('reason') == 'installed_archive_origin_unverified':
            change.step('verify-installed-source')
        else:
            error.bridge_failure = {'reason': 'archive_verification_worker_failed'}
        raise
    if actual != expected:
        error = ValueError('Archive changed since preflight; inspect before retrying')
        error.bridge_failure = {'reason': 'source_archive_changed'}
        raise error
    change.install_origin = InstallOrigin(archive, downloads, local, evidence)
    change.refresh_origin()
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
    change.step('verify-installed-source')
    change.check_origin()
    return pinned is not None


def _approved_archive_state(change, params):
    if any(key in params and params[key] != change.before[field]
           for key, field in (('expected_profile', 'profile'), ('expected_revision', 'revision'))):
        raise ValueError('Profile or state changed; read snapshot again before installing an archive')
    change.ops.check_write_policy()


def _unverified_activation(staged):
    detail = ('The new copy is staged. Inspect it before changing activation. Do not reinstall.'
              if staged else 'Stage disabled, or confirm approval for this exact archive before activation.')
    error = ValueError('The native installer output cannot be verified automatically. ' + detail)
    error.bridge_failure = {'reason': 'unverified_payload_approval_required'}
    return error


def _install_arguments(ops, params, *, update=False):
    """Use the same format, approval and placement rules before backup and at use."""
    _fields(params, _ARCHIVE_OPTIONS | ({'mod', 'activate_update'} if update else {'active'}))
    flag = 'activate_update' if update else 'active'
    _boolean(params, flag)
    _boolean(params, 'acknowledge_unverified_payload')
    activate = params.get(flag) is True
    if update:
        if not isinstance(params.get('mod'), str) or not params['mod']:
            raise ValueError('Specify the original mod to update')
        if activate and 'priority' in params:
            raise ValueError('An activated update retains the previous mod priority; omit priority')
    acknowledged = params.get('acknowledge_unverified_payload') is True
    if acknowledged and (not activate or 'expected_sha256' not in params):
        raise ValueError('acknowledge_unverified_payload requires explicit activation and expected_sha256')
    expected_hash = params.get('expected_sha256')
    if 'expected_sha256' in params:
        if not isinstance(expected_hash, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', expected_hash):
            raise ValueError('expected_sha256 must contain exactly 64 hexadecimal characters')
        expected_hash = expected_hash.lower()
    name = regular_mod_name(params['name'])
    priority = _priority(ops, params['priority'], creating=True) if 'priority' in params else None
    archive = archive_path(params.get('archive'))
    if activate and archive.suffix.casefold() != '.zip' and not acknowledged:
        raise _unverified_activation(staged=False)
    return name, archive, priority, expected_hash, acknowledged


def preflight_archive(ops, params, downloads, *, update):
    _, archive, *_ = _install_arguments(ops, params, update=update)
    if update and ops.mod(params['mod'], writable=True).isSeparator():
        raise ValueError('Separators cannot be updated from an archive')
    check_install_source(archive, downloads, preflight=True)


@contextmanager
def _install_plan(ops, params, *, update=False):
    name, archive, priority, expected_hash, acknowledged = _install_arguments(ops, params, update=update)
    with ExitStack() as source_pin:
        pinned = source_pin.enter_context(pin_install_archive(archive))
        # Updates always install disabled. Check the original activation
        # request before creating an intent or handing anything to MO2.
        activate = params.get('activate_update' if update else 'active')
        inspect = (partial(check_zip_activation_capacity, expected_hash=expected_hash)
                   if activate and archive.suffix.casefold() == '.zip' else None)
        identity = _archive_hash(ops, archive, inspect=inspect)
        if pinned is not None:
            require_matching_archive_identity(pinned, identity)
        plan = {'name': name, 'archive': archive, 'archive_identity': identity,
                'active': False if update else params.get('active'), 'priority': priority}
        if expected_hash is not None:
            if identity['sha256'] != expected_hash:
                raise ValueError('Source archive does not match expected_sha256. Review its current checksum before retrying.')
            plan['expected_sha256'] = expected_hash
        if acknowledged:
            plan['acknowledge_unverified_payload'] = True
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
    return current_mods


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
    if change.verify_only_stage or change.passive_install:
        _unchanged_plugins(change, current)
        change.step('verify-unchanged-plugin-lists')
        result = change.ops._verify_plugin_noop(current, change.plugin_locks)
        return {'persisted': True, 'verified_files': result['verified_files'],
                'reused_saved_plugin_lists': True, 'commit_method': result['commit_method']}
    commit = PluginPersistence(change.ops.o, change.ops.m, change.ops.wait_until)
    change.step('verify-plugin-save')

    def before_write():
        if change.guard()['plugins'] != current['plugins']:
            raise RuntimeError('Live plugins changed before the save signal')
        change.require_stage_locks()
        change.check_update_folders()
        # A native save also rewrites lockedorder.txt. Even a disabled
        # stage must prove lock intent before requesting a save. After a
        # reorder the lock indexes still refer to the pre-setter view.
        if before_reorder is not None or change.plugin_locks is None:
            change.retain_locks(check_lock_plan(change.ops, before_reorder or current, order, states))
        else:
            verify_retained_locks(change.ops, change.plugin_locks)
        change.check_origin()
        change.require_plugin_save(current['plugins'], before_reorder)

    # Advance only after both files and the live indexes have been verified.
    # A disabled stage with retained lock evidence can still use an exact
    # native save without asking MO2 to rewrite the same lists.
    reuse = change.plugin_locks is None or (change.install_name is not None and change.activation_providers is None)
    result = commit.commit(order, states, before_write=before_write, reuse_saved=reuse,
                           verify_locks=lambda: verify_retained_locks(change.ops, change.plugin_locks))
    change.saved_plugins = current['plugins']
    change.initial_files = None
    return result


def _move(change, name, priority, *, recheck_payload=None):
    current = change.guard()
    if change.progress['action'] != 'create_separator' and _mod_snapshot(current, name)['active']:
        raise RuntimeError('Staged mod unexpectedly active before priority change')

    def before_priority():
        with ExitStack() as pins:
            if recheck_payload is not None:
                change.step('recheck-staged-payload-before-priority' if change.update_checkpoint is None
                            else 'recheck-staged-payload-before-activation')
                recheck_payload(held=pins)
            if change.progress['action'] == 'create_separator':
                change.step('set-new-mod-priority', mutating=True)
                change.ops._require_index_idle()
                change.guard_context()
                return
            change.check_archive_handoff('set-new-mod-priority')
            if change.ops.is_active(name):
                raise RuntimeError('Staged mod unexpectedly active before priority change')

    actual = change.ops.move_mod(name, priority, before_setter=before_priority)
    if actual != priority:
        raise RuntimeError('MO2 did not apply the requested new mod priority')
    if change.mod_saves is not None:
        change.mod_saves.issued(name, priority=priority)
    change.completed(mod=name, priority=priority)
    change.check_update_folders()


def create_separator(ops, params, backup):
    with _Change(ops, backup, 'create_separator') as change:
        _fields(params, {'name','priority'})
        name = available_mod_name(ops, params['name'], separator=True)
        priority = _priority(ops, params['priority'], creating=True) if 'priority' in params else None
        saved = ModListPersistence(ops.o, ops.wait_until)
        if params.get('expected_revision') != change.before['revision']:
            raise ValueError('MO2 state changed before separator creation')
        proof = ops._prepare_passive_reload(change.before)
        change.step('create-separator')
        ops.check_write_policy()
        ops._check_passive_reload(change.before, proof)
        ops.check_game(change.before)
        change.progress['changes_may_have_occurred'] = True
        ops._model_refresh_required = True
        created = ops.o.createMod(ops.m.GuessedString(name))
        if created is None:
            raise RuntimeError('MO2 did not create the separator')
        change.completed(created=name)
        change.guard_context()
        change.step('refresh-after-separator-creation')
        ops.refresh_profile(change.before)
        ops._model_refresh_required = False
        current = change.guard()
        if not ops.mod(name).isSeparator():
            raise RuntimeError('MO2 did not recognize the new separator')
        if priority is not None:
            ops._check_passive_reload(change.before, proof, completed=current)
            _move(change, name, priority)
        def check():
            current = change.guard()
            _existing_preserved(change, current, name)
            if not _mod_snapshot(current, name)['separator']:
                raise RuntimeError('Separator identity changed')
            if _facts(current['plugins'],provider_mods=comparison_mods(ops,current['mods']),resolver=ops.o.resolvePath) != _facts(change.before['plugins'],provider_mods=change.comparison_before['mods'],resolver=ops.o.resolvePath):
                raise RuntimeError('Plugin state changed during separator creation')
            return current
        current = change.guard()
        change.step('verify-mod-save')
        persistence = saved.verify(current['mods'], check)
        current = check()
        ops._check_passive_reload(change.before, proof, completed=current)
        observed = _mod_snapshot(current, name)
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
        proof = ops._prepare_passive_reload(before)
        if proof[0][2]['modlist.txt'] != files['modlist.txt']:
            raise RuntimeError('Saved mod list changed after separator backup')
        remove = ops.o.modList().removeMod
        with observe_empty_separator(root) as finish:
            mod = ops.mod(name, writable=True)
            if not mod.isSeparator() or mod.name() != name or Path(mod.absolutePath()) != root:
                raise ValueError('Separator identity changed before removal')
            ops.check_write_policy()
            ops._check_passive_reload(before, proof)
            change.guard_context()
            change.step('native-remove')
            finish()
            ops.check_game(before)
            change.progress['changes_may_have_occurred'] = True
            ops._model_refresh_required = True
            removed = remove(mod)
        change.completed(native_remove_returned=bool(removed), mod=name)
        change.guard_context()
        change.step('refresh-after-native-remove')
        ops.refresh_profile(before)
        ops._model_refresh_required = False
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
        ops._check_passive_reload(before, proof, completed=check())
        return {'removed': True, 'name': name, **persistence}


def _unchanged_plugins(change, current, *, providers=None):
    if providers is None:
        providers = comparison_mods(change.ops, current['mods'])
    if _facts(current['plugins'],provider_mods=providers,resolver=change.ops.o.resolvePath) != _facts(change.comparison_before['plugins'],provider_mods=change.comparison_before['mods'],resolver=change.ops.o.resolvePath):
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
    change.check_archive_handoff('commit-planned-plugin-insertion', plugins=current['plugins'])
    ops.o.pluginList().setLoadOrder(order)
    change.completed(plugin_order=order)
    verify_activation(ops,activation,change.guard())
    _save_plugins(change, before_reorder=current)
    verify_activation(ops,activation,change.guard())


def _save_before_final_checks(change):
    result = _save_plugins(change)
    # A save can pump events. Stop in the correct recovery phase before
    # opening the staged files again, even if MO2 needed no save signal.
    change.ops.check_write_policy()
    change.guard_context()
    return result


def _after_plugin_save(change, check):
    # Both the save and the last payload check can outlive an earlier proof.
    # Only the final approved live state may reach the completed receipt.
    ops = change.ops
    verify_retained_locks(ops, change.plugin_locks)
    current = check()
    with ExitStack() as pins:
        files = ops._read_routine_profile_files(current, PROFILE_FILES, pins=pins)
        check_saved_plugins(ops.o, files, current['plugins'])
        matches, reason = ModListPersistence.saved_matches(files['modlist.txt'], current['mods'])
        if not matches:
            raise RuntimeError('Saved mod order changed after plugin verification: ' + reason)
        change.guard_context()
    return current


def _staged_model(change, current, name, *, register=False):
    providers = _existing_preserved(change, current, name)
    active = _mod_snapshot(current, name)['active']
    change.progress['staged_mod']['active_when_staged'] = active
    if active:
        raise RuntimeError('Native installer unexpectedly enabled the new mod before activation preflight')
    _unchanged_plugins(change, current, providers=providers)
    if register:
        change.mod_saves.staged(providers)
    return current


def _settle_install(change, plan):
    # doInstall may return before its refresh, and directoryStructureReady
    # can even belong to an earlier request. A notification alone proves
    # neither folder identity nor freshness of the active directory tree.
    ops, name = change.ops, plan['name']
    if ops.wait_for_native_idle is None:
        # Synchronous adapters have no native completion channel.
        return _staged_model(change, change.refresh_archive(first=True), name, register=True)
    try:
        change.step('wait-for-install-refresh')
        ops.wait_for_native_idle()
        change.step('verify-install-refresh')
        current = _staged_model(change, change.guard(), name, register=True)
        update = change.update_checkpoint
        passive = (not plan['active'] and plan['priority'] is None
                   and not (update and update['activate_update']))
        # MO2 builds its directory from enabled mods only. A disabled,
        # unmoved stage needs no directory mutation or plugin save signal.
        # Independently verify the exact saved and live lists and installed
        # bytes. Never reuse this observation as proof for a later setter.
        change.check_archive_handoff(passive=passive, settled=True)
        if passive:
            change.passive_install = True
            return current
        # No public directory generation ID. Before relying on the active
        # tree, require one observed rebuild after the folder was established.
        change.step('rebuild-after-install')
        ops.refresh_profile(change.before)
        return _staged_model(change, change.guard(), name)
    except Exception as error:
        failure = dict(getattr(error, 'bridge_failure', {}))
        failure.setdefault('reason', 'install_refresh_unconfirmed')
        failure.setdefault('next_step', 'Inspect mo2_job with the original ID and check the staged mod. Do not reinstall.')
        error.bridge_failure = failure
        raise


def _install(change, plan, *, check_saved_profile, release_source_pin, stage_source_pin, stage_resources,
             checkpoint=None):
    if checkpoint is not change.update_checkpoint or (checkpoint is not None and plan['active'] is not False):
        raise ValueError('Updates must stage a disabled replacement before separate activation')
    ops = change.ops
    saved = ModListPersistence(ops.o, ops.wait_until)
    archive, proof = plan['archive'], plan['archive_identity']
    rows = change.before['plugins']
    primary = set(map(plugin_filename_key, ops.o.managedGame().primaryPlugins()))
    if not has_save_anchor(rows, primary):
        if (plan['active'] or plan['priority'] is not None or (checkpoint and checkpoint['activate_update'])
                or archive.suffix.casefold() != '.zip'
                or not ops.archive_verifier.run(plugin_free_zip_layout, archive, proof)):
            error = RuntimeError('No ordinary ESP available. Only disabled plugin-free ZIP staging is supported.')
            error.bridge_failure = {'reason': 'no_plugin_save_signal'}
            raise error
        # No setter or repair is available. Require a fully aligned baseline
        # and retain even an empty lock set through both sides of refresh.
        change.verify_only_stage = True
    # Preserve observed locks even across the installer. A missing lock
    # model can support an ordinary disabled stage with existing evidence only.
    states = {row['name']: row['active'] for row in rows}
    try:
        change.retain_locks(check_lock_plan(ops, change.before, list(states), states))
    except ValueError as error:
        if (change.verify_only_stage or
                getattr(error, 'bridge_failure', {}).get('reason') != 'native_plugin_order_locks_unverified'):
            raise
        change.stage_lock_failure = error.with_traceback(None)
    PluginPersistence(ops.o, ops.m, ops.wait_until, verify_only=change.verify_only_stage)
    change.install_name = plan['name']
    if release_source_pin is None:
        change.guard(unchanged=True)
        _same_archive(ops, archive, proof)
    change.guard(unchanged=True)
    write_json(change.backup / 'archive-install-plan.json', {
        **{key:value for key,value in plan.items() if key!='archive'}, 'archive':str(archive)})
    change.guard(unchanged=True)
    installer = getattr(ops, 'archive_installer', nullcontext)
    def before_read():
        verify_archive_identity(archive, proof)
        change.check_archive_handoff('native-install')

    with installer() as installer_evidence:
        change.initial_files = check_saved_profile(before_read=before_read)
        if change.verify_only_stage:
            check_saved_plugins(ops.o, change.initial_files, rows)
        if release_source_pin is not None:
            # Native MO2 receives the path with its original sharing behavior.
            release_source_pin()
        ops.check_write_policy()
        ops.check_game(change.before)
        # Final check after callbacks and pin release. No organizer work between
        # this check and installMod. The job may already own a recovery record.
        check_install_source(archive, change.before['paths']['downloads'])
        change.progress['changes_may_have_occurred'] = True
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
    if created.isBackup() or created.isSeparator() or created.isForeign() or created.isOverwrite():
        raise RuntimeError('Installer did not return a regular mod. Inspect the partial installation.')
    path = Path(created.absolutePath())
    if path != Path(change.before['paths']['mods']) / installed_name:
        raise RuntimeError('Installer returned an unexpected replacement path. Inspect the partial installation.')
    # Capture before refresh or any worker wait. A later matching payload
    # must not silently adopt a different directory at the same path.
    identity = staged_directory_identity(path)
    fomod_accepted = (isinstance(installer_evidence, dict)
                      and installer_evidence.get('fomod_approved_name') == installed_name)
    if checkpoint is None:
        change.installed_folder = installed_name, path, identity
    else:
        if fomod_accepted:
            checkpoint['fomod_accepted'] = True
        _write_update_checkpoint(change, checkpoint, 'staged', replacement={
            'name': installed_name, 'path': str(path), 'active': None, 'priority': None},
            replacement_identity=identity)
    current = _settle_install(change, plan)
    reuse = release_source_pin is not None and archive.suffix.casefold() == '.zip'
    source_pinned = _verify_source_after_install(
        change, archive, proof, current['revision'], path, stage_source_pin=stage_source_pin if reuse else None)
    change.check_update_folders()
    recheck_payload, payload = None, {}
    if checkpoint is None:
        recheck_payload, payload = _capture_payload(
            change, plan, current, stage_resources=stage_resources, source_pinned=source_pinned,
            fomod_accepted=fomod_accepted)
        stage_source_pin.close()
    activation = None
    if plan['active'] is True:
        headers = read_headers(ops,installed_name)
        staged = change.guard()
        staged = {**staged,'mods':comparison_mods(ops,staged['mods'])}
        activation = plan_activation(ops,change.comparison_before,staged,installed_name,headers,target_priority=plan['priority'])
    if plan['priority'] is not None:
        if activation is not None:
            change.check_activation(staged, activation)
        _move(change, installed_name, plan['priority'], recheck_payload=recheck_payload)
    # Both activation and the disabled check below start with a fresh guard
    # and compare the same plugin facts. Do not construct that snapshot twice.
    if activation is not None:
        current = change.guard()
        _unchanged_plugins(change,current)
        new = _mod_snapshot(current, installed_name)
        if new['active'] or plan['priority'] is not None and new['priority'] != plan['priority']:
            raise RuntimeError('Staged mod activation or priority changed before enabling it')
        if read_headers(ops,installed_name)!=headers:
            raise ValueError('New plugin headers changed before activation')
        verify_activation_providers(ops,current,activation['provider_keys'])
        with ExitStack() as pins:
            if recheck_payload is not None:
                change.step('recheck-staged-payload-before-activation')
                recheck_payload(held=pins)
            change.check_activation(current, activation)
            change.check_archive_handoff('set-new-mod-active')
        change.activation_providers = {'installed': installed_name}
        ops.o.modList().setActive(installed_name,True)
        change.mod_saves.issued(installed_name, active=True)
        change.completed(mod=installed_name,active=True)
        _commit_activation_order(change, activation, change.refresh_archive())
    def check():
        current = change.guard()
        providers = _existing_preserved(change,current,installed_name)
        new = _mod_snapshot(current,installed_name)
        if new['active']!=(plan['active'] is True):
            raise RuntimeError('MO2 did not apply the requested new mod activation')
        if plan['priority'] is not None and new['priority']!=plan['priority']:
            raise RuntimeError('MO2 did not apply the requested new mod priority')
        if activation is None:
            _unchanged_plugins(change,current,providers=providers)
        else:
            verify_activation(ops,activation,current)
        return current
    current = check()
    change.step('verify-mod-save')
    persistence = saved.verify(current['mods'], check, check_pending=change.mod_saves.check)
    plugin_save = _save_before_final_checks(change)
    change.refresh_origin()
    if checkpoint is None:
        if recheck_payload is not None:
            change.step('recheck-installed-payload')
            recheck_payload()
        change.check_install_folder()
    current = _after_plugin_save(change, check)
    if checkpoint is not None:
        change.staged_revision = current['revision']
    observed = _mod_snapshot(current,installed_name)
    origin = change.check_origin()
    return {'installed':True,'name':observed['name'],'active':observed['active'], 'archive_origin':origin,
            'priority':observed['priority'],'archive_sha256':plan['archive_identity']['sha256'],
            **payload, **persistence,**plugin_save,'verified_files':plugin_save['verified_files']+['modlist.txt']}, source_pinned


def install_archive(ops, params, backup, *, check_saved_profile):
    with (_Change(ops, backup, 'install_archive') as change,
          ExitStack() as stage_source_pin, ExitStack() as stage_resources):
        _approved_archive_state(change, params)
        with _install_plan(ops, params) as (plan, release_source_pin):
            result, _ = _install(change, plan, check_saved_profile=check_saved_profile,
                                 release_source_pin=release_source_pin, stage_source_pin=stage_source_pin,
                                 stage_resources=stage_resources)
            return result


def _update_mod_record(row):
    return {key: row[key] for key in ('name', 'path', 'active', 'priority')}


def _write_update_checkpoint(change, checkpoint, phase, **fields):
    data = {**checkpoint, **fields, 'phase': phase}
    write_json(contained_path(change.backup, 'staged-update.json'), data)
    if fields.get('final_proof') is True:
        expected = json.dumps(data, indent=2, ensure_ascii=False).encode('utf-8')
        if not _record_matches(change.backup, 'staged-update.json', expected):
            raise OSError('The final staging proof could not be verified')
        # A failed readback can leave this file visible even when neither
        # subsequent error write succeeds. Only attest to bytes we read back.
        atomic_write(contained_path(change.backup, STAGE_CONFIRMATION),
                     digest(expected).encode('ascii'), create_only=True)
    checkpoint.update(data)


def _capture_payload(change, plan, current, *, stage_resources, source_pinned, fomod_accepted=False):
    """Prove the installed bytes before activation, recording a journal only for updates."""
    checkpoint = change.update_checkpoint
    activate = plan['active'] is True
    if checkpoint is not None:
        if current['revision'] != change.staged_revision:
            raise RuntimeError('Staged MO2 state changed before payload verification')
        activate = checkpoint['activate_update']
        fomod_accepted = checkpoint.get('fomod_accepted') is True
        original = _mod_snapshot(current, checkpoint['original']['name'])
    replacement = _update_mod_record(_mod_snapshot(current, plan['name']))
    reason = None
    proof = None
    verification_failure = None
    profile_hashes = None
    intended_path = Path(change.before['paths']['mods']) / plan['name']
    change.step('verify-staged-payload')
    if checkpoint is not None and (original['active'] != checkpoint['original']['active']
                                   or Path(original['path']) != Path(checkpoint['original']['path'])):
        verification_failure = ValueError('The original mod no longer matches its recorded path or activation')
    elif replacement['active'] or Path(replacement['path']) != intended_path:
        verification_failure = ValueError('The staged replacement is not disabled at its expected path')
    elif plan['archive'].suffix.casefold() != '.zip':
        reason = 'Automatic stage verification requires a simple ZIP'
    else:
        try:
            if checkpoint is not None:
                # Updates finalize their saved lists between source and payload
                # checks. Fresh installs enter directly after the folder check.
                verify_update_folders(checkpoint)
            profile_hashes = staged_profile_hashes(current)
            identity = (checkpoint['replacement_identity'] if checkpoint is not None
                        else change.installed_folder[2])
            capture = partial(capture_staged_payload_with_evidence, source_pinned=source_pinned,
                              expected_stage_identity=identity)
            proof, evidence = change.ops.archive_verifier.run(
                capture, plan['archive'], plan['archive_identity'], intended_path, retry_interrupted=True)
            stage_resources.callback(evidence.close)
        except StagedPayloadUnsupportedLayout as error:
            reason = str(error)
            if activate and not fomod_accepted:
                action = 'update' if checkpoint is not None else 'install'
                verification_failure = ValueError(f'FOMOD acceptance for this {action} was not confirmed. '
                                                  'Review the staged files before activation.')
        except (OSError, ValueError, RuntimeError) as error:
            verification_failure = error
    if verification_failure is None:
        change.refresh_origin()
    if change.guard()['revision'] != current['revision']:
        raise RuntimeError('MO2 state changed during staged payload verification; inspect the original job')
    change.check_update_folders()
    # A verified update below checks those hashes against the same three
    # pinned files as the choice guard. All other paths need their own read.
    if (verification_failure is None and profile_hashes is not None and (proof is None or checkpoint is None)
            and staged_profile_hashes(current) != profile_hashes):
        raise RuntimeError('Saved profile files changed during staged payload verification; inspect the original job')
    if proof is not None:
        def recheck_payload(*, held=None):
            confirm_staged_payload_current(intended_path, evidence, held=held)

        change.step('recheck-staged-payload-after-verification')
        recheck_payload()
        if checkpoint is not None:
            # Never grant a verified checkpoint to a conflicting choice
            # that predated, and therefore survived, the worker's hash pair.
            change.check_origin()
            change.require_plugin_save(change.saved_plugins, profile_hashes=profile_hashes, settled=True)
            state_hash = stage_state_digest(current, protected_mods=(original['name'], replacement['name']))
            _write_update_checkpoint(change, checkpoint, 'verified', replacement=replacement, proof=proof,
                                     verified_revision=current['revision'], state_sha256=state_hash,
                                     state_proof_version=STAGED_STATE_PROOF_VERSION,
                                     saved_profile_hashes=profile_hashes)
        return recheck_payload, {'payload_verified': True, 'payload_files': proof['file_count'],
                                 'payload_bytes': proof['bytes']}
    if verification_failure is None:
        if reason is None:
            raise RuntimeError('The installer returned no payload evidence. Inspect the staged files.')
        if change.verify_only_stage:
            raise ValueError('Could not confirm a plugin-free ZIP after staging. Inspect the disabled copy.')
        refused = activate and plan.get('acknowledge_unverified_payload') is not True
        if checkpoint is not None:
            failure = {'proof_failure': 'unverified_payload_approval_required'} if refused else {}
            _write_update_checkpoint(change, checkpoint, 'staged', replacement=replacement, proof_reason=reason,
                                     **failure)
        if refused:
            raise _unverified_activation(staged=True)
        report = {'payload_verified': False}
        if activate:
            report['unverified_payload_acknowledged'] = True
        if checkpoint is None or activate:
            report.update(stage_payload_warnings({'phase': 'completed', 'proof_reason': reason}))
        return None, report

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
    details = {'proof_reason': reason, 'proof_failure': error_code}
    if checkpoint is not None:
        _write_update_checkpoint(change, checkpoint, 'staged', replacement=replacement, **details)
    if activate or change.verify_only_stage:
        verification_failure.bridge_failure = {'reason': error_code, 'message': reason}
        raise verification_failure
    return None, {'payload_verified': False, **stage_payload_warnings(details)}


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
    change.activation_providers = {'original': old_name, 'replacement': name}
    # Use the same pinned priority handoff as a plain install. An earlier
    # standalone payload check would release the files before the move.
    _move(change, name, original['priority'], recheck_payload=recheck_payload)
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
    # Keep verified leaves protected through the final lock and policy
    # checks. Release them before handing control to MO2.
    with ExitStack() as pins:
        if recheck_payload is not None:
            change.step('recheck-staged-payload-before-enabling-replacement')
            recheck_payload(held=pins)
        change.check_activation(current, intermediate, activation)
        change.check_archive_handoff('activate-updated-version-beside-previous')
    ops.o.modList().setActive(name, True)
    change.mod_saves.issued(name, active=True)
    change.completed(mod=name, active=True, previous_still_active=True)
    change.check_update_folders()
    current = change.refresh_archive()
    if not _mod_snapshot(current, name)['active']:
        raise RuntimeError('MO2 did not enable the replacement; previous version remains enabled')
    _commit_activation_order(change, intermediate, current)
    _save_plugins(change)
    change.refresh_origin()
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
        change.check_archive_handoff('disable-previous-version')
    ops.o.modList().setActive(old_name, False)
    change.mod_saves.issued(old_name, active=False)
    change.completed(mod=old_name, active=False)
    change.check_update_folders()
    _commit_activation_order(change, activation, change.refresh_archive(), permit_active=(old_name,))


def _verify_update_result(change, name, original, activate, activation, saved, *, final_payload):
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
        if not activate and current['revision'] != change.staged_revision:
            raise RuntimeError('Staged MO2 state changed after the verified save')
        if Path(updated['path']) != Path(change.update_checkpoint['replacement']['path']):
            raise RuntimeError('MO2 changed the replacement mod path during the update')
        if activation is None:
            _unchanged_plugins(change, current)
        else:
            verify_activation(change.ops, activation, current)
        return current

    # _install already awaited and verified both saves for the disabled
    # replacement. Only activation changes that model again. In either case
    # check every list and both participants afresh after the payload worker.
    persistence = {}
    if activate:
        current = check()
        change.step('verify-update-mod-save')
        mod_save = saved.verify(current['mods'], check, check_pending=change.mod_saves.check)
        plugin_save = _save_before_final_checks(change)
        persistence = {**mod_save, **plugin_save, 'verified_files': plugin_save['verified_files'] + ['modlist.txt']}
    if activate:
        change.refresh_origin()
    if activate and final_payload is not None:
        change.step('recheck-activated-stage-payload')
        final_payload()
    current = _after_plugin_save(change, check)
    previous = _mod_snapshot(current, old_name)
    updated = _mod_snapshot(current, name)
    change.check_update_folders()
    return {'active': updated['active'], 'priority': updated['priority'],
            'previous_mod': old_name, 'previous_mod_preserved': True,
            'previous_mod_active': previous['active'], 'previous_mod_priority': previous['priority'],
            'previous_mod_priority_before_update': original['priority'],
            'update_activated': activate, **persistence,
            'scope': 'New version preserved separately; enabled-state changes affect only the current profile'}


def update_archive(ops, params, backup, *, check_saved_profile, backup_revision):
    with (_Change(ops, backup, 'update_archive') as change,
          ExitStack() as stage_source_pin, ExitStack() as stage_resources):
        _approved_archive_state(change, params)
        old = ops.mod(params['mod'],writable=True)
        if old.isSeparator():
            raise ValueError('Separators cannot be updated from an archive')
        activate = params.get('activate_update',False)
        old_name=old.name()
        old_record=_mod_snapshot(change.before,old_name)
        original_identity = staged_directory_identity(Path(old_record['path']))
        change.progress['previous_mod'] = {'name': old_name, 'was_active': old_record['active']}
        with _install_plan(ops, params, update=True) as (plan, release_source_pin):
            checkpoint = {
                'schema': 3 if activate else 2, 'action': 'update_archive', 'backup_id': change.backup.name,
                'before_revision': backup_revision, 'original': _update_mod_record(old_record),
                'original_identity': original_identity, 'activate_update': activate,
                'archive_sha256': plan['archive_identity']['sha256'],
                'replacement': {'name': plan['name'], 'path': str(Path(change.before['paths']['mods']) / plan['name'])},
            }
            change.guard(unchanged=True)
            change.update_checkpoint = checkpoint
            _write_update_checkpoint(change, checkpoint, 'intent')
            result, source_pinned = _install(
                change, plan, checkpoint=checkpoint, check_saved_profile=check_saved_profile,
                release_source_pin=release_source_pin, stage_source_pin=stage_source_pin,
                stage_resources=stage_resources)
        if not result['installed']:
            return result
        saved = ModListPersistence(ops.o, ops.wait_until) if activate else None
        activation = None
        recheck_payload, payload = _capture_payload(change, plan, change.guard(stage_proof=True),
                                                   stage_resources=stage_resources, source_pinned=source_pinned)
        change.refresh_origin()
        if activate:
            if recheck_payload is not None:
                # The first verified record proves the payload only. A crash or
                # two failed error writes must never turn it into resume authority.
                change.check_update_folders()
                recheck_payload()
                change.check_origin()
                _write_update_checkpoint(change, checkpoint, 'verified', final_proof=True)
            stage_source_pin.close()
            # Prove the intended headers before even moving the staged entry.
            # Its future priority is modeled while original providers stay active.
            activation, intermediate, headers = _plan_update_activation(change, result['name'], old_record)
            change.check_activation(change.guard(), intermediate, activation)
            _write_update_checkpoint(change, checkpoint, 'activation_started')
            _apply_update_activation(change, result['name'], old_record, activation, intermediate, headers,
                                     recheck_payload=recheck_payload)
        verified = _verify_update_result(change, result['name'], old_record, activate, activation, saved,
                                         final_payload=recheck_payload)
        if not activate and recheck_payload is not None:
            change.step('recheck-disabled-stage-payload')
            recheck_payload()
        if activate:
            _write_update_checkpoint(change, checkpoint, 'completed')
        change.check_update_folders()
        result['archive_origin'] = change.check_origin()
        # The disabled stage and the final activation are separate commits.
        # A non-reused final commit omits the reuse flag. Do not inherit it.
        if activate:
            result.pop('reused_saved_plugin_lists', None)
            result.pop('commit_method', None)
        return {**result, **verified, **payload}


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
    if not has_save_anchor(surviving, primary):
        raise ValueError('No surviving ordinary ESP is available to verify native saved plugin lists')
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
        ops._require_index_idle()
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
            ops._require_index_idle()
            current = change.guard(unchanged=True)
            with observe_removal_scope(ops, scope, partial(change.confirm_profile, check_saved_profile)):
                mod = ops.mod(name, writable=True)
                if mod.name() != name or Path(mod.absolutePath()) != root or mod.isSeparator():
                    raise ValueError('Removal target changed before native removal')
                mods = ops.o.modList()
                report('removing-mod')
                change.step('native-remove')
                ops.check_removal_policy()
                change.retain_locks(check_lock_plan(ops, current, plan['order'], plan['states']))
                _check_removal_providers(ops, current, plan, root, evidence)
                # removeMod reaches shell deletion before any saving refresh.
                # Refuse an overlap while the scope and target are still observed.
                ops._require_index_idle()
                ops.check_removal_policy()
                change.guard_context()
            verify_current(evidence)
            ops.check_game(change.before)
            # Only native removal can change state. Checks above may refuse
            # permission or a scope change without changing any mod files.
            change.progress['changes_may_have_occurred'] = True
            ops._model_refresh_required = True
            removed = mods.removeMod(mod)
        change.completed(native_remove_returned=bool(removed),mod=name)
        if not removed:
            raise RuntimeError('MO2 did not confirm mod removal; inspect the folder and saved state before retrying')
        change.guard_context()
        change.step('refresh-after-native-remove')
        report('refreshing-after-removal')
        ops.refresh_profile(change.before, removal=True)
        ops._model_refresh_required = False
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
            ops._require_index_idle()
            ops.check_write_policy()
            if not ops.permanent_removal_enabled():
                raise RuntimeError('Permanent removal was disabled before saving plugin lists')
            change.guard_context()
            verify_retained_locks(ops, change.plugin_locks)
            change.require_plugin_save(survivors)

        persistence = plugin_save.commit(plan['order'], plan['states'], before_write=before_write,
                                         reuse_saved=not plan['removed_plugins'],
                                         verify_locks=lambda: verify_retained_locks(ops, change.plugin_locks))
        change.step('verify-removed-mod-save')
        mod_save = saved.verify(check()['mods'], check)
        verify_retained_locks(ops, change.plugin_locks)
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
