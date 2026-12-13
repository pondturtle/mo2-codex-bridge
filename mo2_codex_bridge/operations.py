"""All organizer access in this module runs on MO2's Qt GUI thread."""
import os
import re
import secrets
import shutil
import stat
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

from .common import (READ_ACTION_NAMES, WRITE_ACTION_NAMES, VERSION, atomic_write, contained_path,
                     relative_path_parts, removed_action_message, safe_existing_name, safe_name,
                     snapshot_for_backup, snapshot_revision, write_backup_snapshot, write_json)
from .persistence import PluginPersistence, require_known_activations
from . import agent_reads
from .mo2_settings import core_prefix_required
from .configuration_encoding import read_configuration
from .archive_worker import ArchiveVerifier
from .disk_work import DiskWork, PRIORITY_DRAIN_MS, defer_disk_read
from .conflict_scan import ConflictScanChanged, ConflictScans
from .managed_operations import (create_separator as create_managed_separator,
    remove_empty_separator as remove_managed_separator,
    install_archive as install_managed_archive, update_archive as update_managed_archive,
    remove_mod as remove_managed_mod, validate_archive)
from .config_recovery import write_configuration, restore_configuration
from .order_recovery import (
    SKYRIM_SE_FULL_PLUGIN_LIMIT, build_restore_plan, read_order_backup, recovery_context,
    revalidate_restore_plan, validate_core_plugin_prefix, validate_full_plugin_activations, validate_plugin_state,
    verify_restore_result,
)
from .mod_persistence import MAX_PROFILE_LIST_BYTES, ModListPersistence
from .planned_profile_state import PROFILE_FILES, check_saved_plugins, keep_profile_files, read_profile_files
from .prospective_plugins import comparison_mods, native_relationship_order
from .plugin_order_locks import (check_lock_plan, check_mod_toggle, live_locks_present,
                                 report_locks, saved_locks_present, verified_locks, verify_retained_locks)
from .native_backups import browse_native_mod_backups
from .profile_usage import pin_saved_lists, report_mod_profile_usage
from .optional_plugin_preview import preview_optional_plugin
from .plugin_identity import plugin_filename_key, windows_name_key
from .replacement_preview import preview_mod_replacement
from .staged_recovery import inspect_staged_update
from .staged_resume import resume_staged_update
from .recovery_history import RecoveryHistoryListings, search_recovery_history
from .recovery_storage import summarize_recovery_storage
from .profile_state_diff import profile_state_diff
from .mod_change_previews import ModChangePreviews
from .mod_placement import (build_placement, ordered_mods, placement_provider_evidence, priority_move_changes_precedence,
                            require_same_context)
from .mod_rename import build_rename
from .log_diagnostics import read_diagnostic_log

# Dialog controls run immediately in BridgePlugin.enqueue, outside the queue.
READ_ACTIONS = frozenset(READ_ACTION_NAMES) - {'installer_state'}
WRITE_ACTIONS = frozenset(WRITE_ACTION_NAMES) - {'installer_choose'}
_PRIORITY_STORAGE_WRITES = {'install_archive', 'update_archive', 'resume_staged_update', 'remove_mod', 'rename_mod'}
_SAVED_PROFILE_WRITES = {'install_archive', 'update_archive', 'remove_mod'}
_PRIORITY_INDEX_ACTIONS = {
    'file_conflict', 'mod_conflicts', 'mod_profile_usage', 'preview_mod_change',
    'preview_optional_plugin', 'preview_mod_replacement', 'place_mod', 'rename_mod',
    'install_archive', 'update_archive', 'resume_staged_update', 'remove_mod',
    'set_mod_active', 'set_plugin_active', 'set_plugin_order', 'restore_order', 'hide_file', 'unhide_file',
}
_PRIORITY_INDEX_WARNING = ('MO2’s conflict index is unverified after a priority write. '
                           'Inspect the original job and saved order. '
                           'Reapply the confirmed priority with a fresh snapshot or restart MO2.')
_CONFLICT_WINNER_MISMATCH = 'The indexed winner could not be matched to the reported path'
_UNVERIFIED_CONFLICT_PATH = 'The indexed winner has a linked, unsafe, or unavailable physical path'
_DOWNLOAD_ARCHIVE_SUFFIXES = {'.zip', '.7z', '.rar', '.omod', '.fomod'}


def _check_conflict_provider_path(folder, resolved):
    # Inspect parents before children, without traversing a detected link.
    for path in (*reversed(resolved.parents), resolved):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path != folder and path.is_relative_to(folder):
                # MO2 may report a virtual member below an existing archive provider.
                return
            raise
        regular = stat.S_ISREG if path == resolved else stat.S_ISDIR
        if not regular(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(_UNVERIFIED_CONFLICT_PATH)


def _verify_priority_plugin_refresh(before, current, *, skyrim_se):
    for old, new in zip(before, current, strict=True):
        if old['load_order'] != new['load_order']:
            raise RuntimeError('Derived plugin load order changed during the priority refresh')
    active = [row for row in current if row['active']]
    old_active = [row for row in before if row['active']]
    headers = ('masters', 'master', 'light')
    if not any(old[key] != new[key] for old, new in zip(old_active, active, strict=True) for key in headers):
        return
    # A priority move may select a same-named plugin from another provider.
    # Validate that new header against the preserved active order.
    order = [row['name'] for row in active]
    validate_plugin_state(active, order, dict.fromkeys(order, True), (), order)
    if skyrim_se:
        full_count = sum(not row['light'] for row in active)
        if full_count > SKYRIM_SE_FULL_PLUGIN_LIMIT and full_count > sum(not row['light'] for row in old_active):
            raise RuntimeError('The new plugin provider would exceed Skyrim SE’s full plugin limit')


class Operations:
    def __init__(self, organizer, mobase, data_path, refresh, select_profile=None, wait_until=None,
                 *, archive_wait_until=None, archive_prepare_rearm=None, wait_for_native_idle=None):
        self.o, self.m = organizer, mobase
        self.data = Path(data_path)
        self.refresh = refresh
        self.wait_for_native_idle = wait_for_native_idle
        self._priority_index_unverified = False
        self.profile_selector = select_profile
        self.plugin_window = None
        self.wait_until = wait_until
        self.archive_verifier = ArchiveVerifier(archive_wait_until, prepare_rearm=archive_prepare_rearm)
        self.disk_work = DiskWork(lambda: getattr(self.archive_verifier, 'worker_active', False) is True)
        self.link_job_backup = None
        self.recovery_job = None
        self.report_job_phase = None
        self.write_policy_guard = None
        self.removal_policy_guard = None
        self.permission_probe = None
        self.restart_after_plugin_disable = False
        self.inventory_key = secrets.token_bytes(32)
        self.running = set()
        self.nexus = None
        self.conflict_scans = ConflictScans()
        self.recovery_history_listings = RecoveryHistoryListings()
        self.resume_token_key = secrets.token_bytes(32)
        self.mod_previews = ModChangePreviews(self, secrets.token_bytes(32), {
            'place_mod': lambda params, before, resources: build_placement(self, params, before),
            'rename_mod': lambda params, before, resources: build_rename(self, params, before, resources),
        })

    def is_active(self, name):
        return bool(self.o.modList().state(name) & self.m.ModState.ACTIVE)

    def check_write_policy(self):
        if self.write_policy_guard is not None:
            self.write_policy_guard()

    def permanent_removal_enabled(self):
        return self.removal_policy_guard is not None and self.removal_policy_guard() is True

    def check_removal_policy(self):
        self.check_write_policy()
        if not self.permanent_removal_enabled():
            error = ValueError('Permanent mod removal is disabled in MO2 Codex Bridge settings')
            error.bridge_failure = {'reason': 'permanent_removal_disabled', 'changes_may_have_occurred': False}
            raise error

    def mod(self, name, writable=False):
        mod = self.o.modList().getMod(name)
        if mod is None:
            raise ValueError('Unknown mod: ' + str(name))
        if writable and (mod.isForeign() or mod.isOverwrite() or mod.isBackup()):
            raise ValueError('This operation requires a regular MO2-managed mod')
        if writable:
            root = Path(mod.absolutePath()).resolve()
            if not root.is_relative_to(Path(self.o.modsPath()).resolve()):
                raise ValueError('Mod folder is outside configured Mods directory')
        return mod

    def snapshot(self, *, include_version_notices=True, require_all_mods=False, read_gaps=None):
        mods = []
        ml = self.o.modList()
        for name in ml.allModsByProfilePriority():
            mod = ml.getMod(name)
            if mod is None:
                if require_all_mods:
                    raise ValueError('Inventory incomplete. A listed mod is unavailable. Restart the query after refresh.')
                if read_gaps is not None:
                    read_gaps['omitted_mod_count'] = read_gaps.get('omitted_mod_count', 0) + 1
                continue
            row = {'name': name, 'display_name': ml.displayName(name),
                   'priority': ml.priority(name), 'active': self.is_active(name),
                   'separator': mod.isSeparator(), 'foreign': mod.isForeign(),
                   'overwrite': mod.isOverwrite(), 'path': mod.absolutePath(),
                   'version': mod.version().displayString(), 'nexus_id': mod.nexusId()}
            if include_version_notices:
                row['latest_known_version'] = mod.newestVersion().displayString()
            mods.append(row)
        plugins = self._plugin_rows(read_gaps=read_gaps)
        result = {'bridge_version': VERSION, 'mo2_version': self.o.appVersion().displayString(),
                  'profile': self.o.profileName(), 'profile_path': self.o.profilePath(),
                  'paths': {'mods': self.o.modsPath(), 'downloads': self.o.downloadsPath(),
                            'overwrite': self.o.overwritePath()}, 'mods': mods, 'plugins': plugins,
                  'running_applications': sorted(self.running),
                  'recovery_identity': {'bridge_data_path': str(self.data.resolve()),
                                        'game': self.o.managedGame().gameShortName()}}
        result['revision'] = snapshot_revision(result)
        return result

    def _plugin_rows(self, *, diagnostics_only=False, read_gaps=None):
        pl = self.o.pluginList()
        rows = []
        for name in pl.pluginNames():
            state = pl.state(name)
            row = {'name': name, 'priority': pl.priority(name),
                   'active': state == self.m.PluginState.ACTIVE,
                   'masters': list(pl.masters(name)),
                   'light': pl.isLightFlagged(name) or pl.hasLightExtension(name)}
            if not row['active'] and state != self.m.PluginState.INACTIVE:
                row['activation_unknown'] = True
                if read_gaps is not None:
                    read_gaps['unknown_activation_count'] = read_gaps.get('unknown_activation_count', 0) + 1
            if not diagnostics_only:
                row.update(load_order=pl.loadOrder(name), origin=pl.origin(name),
                           master=pl.isMasterFlagged(name) or pl.hasMasterExtension(name))
            rows.append(row)
        rows.sort(key=lambda item: item['priority'])
        return rows

    def dispatch(self, action, p):
        backup = None
        backup_created = False
        operation_entered = False
        phase = 'preflight'
        result = None
        prepared = None
        preview_resources = None
        backup_revision = None
        saved_profile = None
        check_saved_profile = None
        disk_reserved = False
        mutating = isinstance(action, str) and action in WRITE_ACTIONS
        try:
            if action not in READ_ACTIONS | WRITE_ACTIONS:
                raise ValueError(removed_action_message(action) or 'Unknown action: ' + str(action))
            if not isinstance(p, dict):
                raise ValueError('Parameters must be a JSON object')
            if self._priority_index_unverified and (action in _PRIORITY_INDEX_ACTIONS
                                                    or action == 'inventory' and p.get('kind') == 'plugins'):
                error = RuntimeError(_PRIORITY_INDEX_WARNING)
                error.bridge_failure = {'reason': 'priority_index_unverified'}
                raise error
            if mutating:
                if action == 'write_config' and p.keys() & {'start_line', 'line_count', 'fragment', 'partial'}:
                    raise ValueError('Never submit a fragment to write_config. Read the full configuration first.')
                if action == 'remove_mod':
                    self.check_removal_policy()
                    if p.get('acknowledge_shared_folder') is not True:
                        raise ValueError('Removing a mod affects every profile. Explicitly acknowledge_shared_folder=true.')
                    scope = p.get('expected_removal_scope')
                    if not isinstance(scope, str) or re.fullmatch(r'[0-9a-f]{64}', scope) is None:
                        raise ValueError('Read mod_profile_usage and supply its approved removal_scope.revision')
                before = self.snapshot()
                if p.get('expected_profile') != before['profile'] or p.get('expected_revision') != before['revision']:
                    raise ValueError('Profile or state changed. Read snapshot again before making changes.')
                if self.running:
                    raise ValueError('Close the game or running MO2-launched tools before changing mods')
                if action in _PRIORITY_STORAGE_WRITES:
                    self.disk_work.reserve(action)
                    disk_reserved = True
                    workers = self.disk_work.active_workers()
                    if any(workers.values()):
                        self._drain_disk_workers(before, workers)
                if action == 'unhide_file':
                    self._check_unhide_path(p['path'])
                if action in {'nexus_download', 'nexus_download_retry'}:
                    def before_claim():
                        nonlocal phase, operation_entered
                        phase = 'operation'
                        operation_entered = True

                    return getattr(self, action)(p, None, before_claim=before_claim)
                if action in self.mod_previews.builders:
                    if action == 'rename_mod':
                        preview_resources = ExitStack()
                    prepared = self.mod_previews.prepare_apply(action, p, before, resources=preview_resources)
                if action == 'set_mod_active' and self._matching_mod_activation(before, p):
                    persistence = self._change_modlist_entry(p, None, setting='active', verify_only=True)
                    return {'mod': p['mod'], 'active': p['active'], **persistence}
                if action == 'set_plugin_active':
                    self._validate_plugin_activation_request(p, before)
                    self._check_toggle_locks(before, p)
                elif action == 'set_plugin_order':
                    self._validate_plugin_order(p['plugins'], before)
                elif action in _SAVED_PROFILE_WRITES or action in {'restore_order', 'resume_staged_update'}:
                    require_known_activations(before['plugins'])
                elif action == 'select_profile':
                    self._validate_profile_selection(p['profile'])
                if action in _SAVED_PROFILE_WRITES:
                    saved_profile, check_saved_profile = self._prepare_managed_profile_write(before)
                if prepared is None or not prepared.summary['no_op']:
                    phase = 'backup'
                    root = self.data / 'backups'
                    if root.is_symlink() or (hasattr(root, 'is_junction') and root.is_junction()):
                        raise ValueError('Linked recovery backup directory refused')
                    backup = contained_path(root, time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
                    backup.mkdir(parents=True)
                    backup_created = True
                    backup_snapshot = snapshot_for_backup(before)
                    write_backup_snapshot(backup / 'before.json', backup_snapshot)
                    backup_revision = backup_snapshot['revision']
                    if self.link_job_backup is not None:
                        self.link_job_backup(backup)
                    if saved_profile is not None:
                        keep_profile_files(backup / 'saved-profile', saved_profile, file_limit=MAX_PROFILE_LIST_BYTES)
            phase = 'operation'
            operation_entered = True
            if prepared is not None:
                result = prepared.apply(backup)
            elif action == 'restore_order':
                result = self.restore_order(p, backup, current=before)
            elif action == 'update_archive':
                result = self.update_archive(p, backup, check_saved_profile=check_saved_profile,
                                             backup_revision=backup_revision)
            elif check_saved_profile is not None:
                result = getattr(self, action)(p, backup, check_saved_profile=check_saved_profile)
            else:
                result = self.snapshot_action(p, backup) if action == 'snapshot' else getattr(self, action)(p, backup)
            if backup is not None:
                phase = 'result_record'
                result['backup_id'] = backup.name
                write_json(backup / 'result.json', {'action': action, 'result': result})
            return result
        except Exception as error:
            # Preserve the original exception type for existing callers/tests.
            # Unknown partial outcomes must never be presented as safe retries.
            inherited = getattr(error, 'bridge_failure', {})
            failure = dict(inherited) if isinstance(inherited, dict) else {}
            recovery = getattr(error, 'recovery_details', None)
            if isinstance(recovery, dict):
                failure['recovery_details'] = recovery
                if type(recovery.get('changes_may_have_occurred')) is bool:
                    failure.setdefault('changes_may_have_occurred', recovery['changes_may_have_occurred'])
            failure.setdefault('message', str(error))
            failure.setdefault('error_type', type(error).__name__)
            failure.setdefault('action', action if isinstance(action, str) else None)
            failure.setdefault('phase', phase)
            failure.setdefault('changes_may_have_occurred', bool(mutating and operation_entered))
            if backup_created:
                failure['backup_id'] = backup.name
            if result is not None and phase == 'result_record':
                failure['completed_result'] = result
            if failure['changes_may_have_occurred']:
                try:
                    observed = self.snapshot()
                    failure['observed_state'] = {key: observed[key] for key in ('profile', 'profile_path', 'revision')}
                except Exception as observation_error:
                    failure['observation_error'] = str(observation_error)
            if backup_created:
                try:
                    write_json(backup / 'error.json', failure)
                    failure['error_recorded'] = True
                except Exception as record_error:
                    # A full disk or failed backup write must not mask the cause.
                    failure['error_recorded'] = False
                    failure['error_record_error'] = str(record_error)
            error.bridge_failure = failure
            raise
        finally:
            if preview_resources is not None:
                preview_resources.close()
            if disk_reserved:
                self.disk_work.release()

    def _drain_disk_workers(self, before, workers):
        started = time.monotonic()
        outcome = 'interrupted'
        try:
            if self.nexus is not None and (self.disk_work.optional_active or self.disk_work.recheck_active):
                self.nexus.cancel_archive_reads()
            if not self.disk_work.workers_idle() and callable(self.wait_until):
                self.wait_until(self.disk_work.workers_idle, PRIORITY_DRAIN_MS)
            idle = self.disk_work.workers_idle()
            outcome = 'drained' if idle else 'still_stopping'
        finally:
            self.disk_work.record_contention(workers, started, outcome)
        if not idle:
            error = RuntimeError('A previous bridge storage check is still stopping. Check status and take a fresh snapshot before a new approved request.')
            error.bridge_failure = {'reason': 'disk_work_still_stopping',
                                    'next_read_only_check': {'action': 'status', 'params': {}}}
            raise error
        # A nested GUI wait can dispatch tool events, a profile switch, or
        # permission revocation. None may fall through to a recovery backup.
        self.check_write_policy()
        if self.running:
            raise ValueError('Close the game or running MO2-launched tools before changing mods')
        current = self.snapshot()
        if (current['profile'], current['revision']) != (before['profile'], before['revision']):
            raise ValueError('Profile or state changed while waiting for storage. Read snapshot again before making changes.')

    def status(self, p, b):
        if p.keys() - {'include_launch_details'} or type(p.get('include_launch_details', False)) is not bool:
            raise ValueError('Status accepts only the boolean include_launch_details')
        result = {'bridge_version': VERSION, 'profile': self.o.profileName(),
                  'disk_work': self.disk_work.describe()}
        if self._priority_index_unverified:
            result['priority_index_unverified'] = True
        if callable(getattr(self.running, 'describe', None)):
            tracking = self.running.describe(include_launch_details=p.get('include_launch_details', False))
            result['running_applications'] = tracking.pop('running_applications')
            result['running_application_tracking'] = tracking
        else:
            result['running_applications'] = sorted(self.running)
        # Report known preflight blockers from this observation. Execution
        # still checks settings, launches, revision and action-specific guards.
        changes = removal = None
        blockers = []
        try:
            if self.permission_probe:
                changes, modal, stopping = self.permission_probe()
                if modal:
                    blockers.append('modal_dialog')
                if stopping:
                    blockers.append('bridge_stopping')
        except Exception:
            blockers.append('permission_check_failed')
        if changes is not True:
            blockers.append('changes_disabled' if changes is False else 'changes_unknown')
        if self.restart_after_plugin_disable:
            blockers.append('restart_after_plugin_disable')
        elif result['running_applications']:
            blockers.append('game_or_tool_running')
        removal_blockers = list(blockers)
        try:
            if self.removal_policy_guard:
                removal = self.removal_policy_guard()
        except Exception:
            removal_blockers.append('removal_check_failed')
        if removal is not True:
            removal_blockers.append('removal_disabled' if removal is False else 'removal_unknown')
        if self._priority_index_unverified:
            removal_blockers.append('priority_index_unverified')
        result.update(allow_changes=changes is True, allow_permanent_removal=removal is True,
                      write_blockers=blockers, removal_blockers=removal_blockers,
                      effective_permanent_removal=not removal_blockers)
        if callable(getattr(self, 'job_retention', None)):
            result['job_retention'] = self.job_retention()
        return result

    def inventory(self, p, b):
        return agent_reads.inventory(self, p)

    def action_help(self, p, b):
        return agent_reads.action_help(p)

    def api_capabilities(self, p, b):
        # Installer controls use a separate dispatch path in the plugin.
        result = {'bridge_version': VERSION,
                  'read_actions': sorted(READ_ACTIONS | {'installer_state'}),
                  'write_actions': sorted(WRITE_ACTIONS | {'installer_choose'})}
        if callable(getattr(self, 'job_retention', None)):
            result['job_retention'] = self.job_retention()
        return result

    def preview_mod_change(self, p, b):
        return self.mod_previews.preview(p)

    def preview_optional_plugin(self, p, b):
        params, compact = agent_reads.preview_params(p)
        return agent_reads.preview_reply(preview_optional_plugin(self, params), compact)

    def preview_mod_replacement(self, p, b):
        params, compact = agent_reads.preview_params(p)
        return agent_reads.preview_reply(preview_mod_replacement(self, params), compact)

    def inspect_staged_update(self, p, b):
        return inspect_staged_update(self, p)

    def search_recovery_history(self, p, b):
        return search_recovery_history(self, p, listings=self.recovery_history_listings)

    def recovery_storage(self, p, b):
        if p:
            raise ValueError('recovery_storage takes no parameters')
        if self.running:
            return {'status': 'deferred', 'reason': 'game_or_tool_running',
                    'message': 'Repeat this storage report after the game or tools have closed.',
                    'next_read_only_check': {'action': 'recovery_storage', 'params': {}}}
        if not self.disk_work.read_available():
            return defer_disk_read({}, 'recovery_storage', p)
        return self.archive_verifier.run(summarize_recovery_storage, self.data)

    def plugin_order_locks(self, p, b):
        return report_locks(self, p)

    def profile_state_diff(self, p, b):
        return profile_state_diff(self, p)

    def resume_staged_update(self, p, b):
        return resume_staged_update(self, p, b)

    def native_mod_backups(self, p, b):
        return browse_native_mod_backups(self.o, p)

    def mod_profile_usage(self, p, b):
        return report_mod_profile_usage(self, p)

    def profiles(self, p, b):
        root = Path(self.o.profilePath()).parent
        return {'profiles': sorted(x.name for x in root.iterdir() if x.is_dir() and (x / 'modlist.txt').is_file()),
                'current': self.o.profileName()}

    def _validate_profile_selection(self, profile):
        available = self.profile_selector is not None
        if not available or profile not in self.profiles({}, None)['profiles']:
            error = ValueError('Unknown profile or profile selection unavailable')
            error.bridge_failure = {'reason': 'unknown_profile' if available else 'profile_selection_unavailable'}
            raise error

    def select_profile(self, p, b):
        self._validate_profile_selection(p['profile'])
        self.check_write_policy()
        self.profile_selector(p['profile'])
        self.refresh()
        if self.o.profileName() != p['profile']:
            raise RuntimeError('MO2 did not switch profiles')
        return {'profile': self.o.profileName()}

    def snapshot_action(self, p, b):
        if p.keys() - {'compact'}:
            raise ValueError('Snapshot accepts only compact. Use compact=true for the profile, revision and counts.')
        compact = p.get('compact', False)
        if type(compact) is not bool:
            raise ValueError('Snapshot compact must be a boolean')
        # Warnings and redactions belong only to the reply. Keep the canonical
        # revision available for a verified priority refresh and recovery.
        gaps = {}
        snapshot = self.snapshot(include_version_notices=not compact, read_gaps=gaps)
        if compact:
            snapshot['compact'] = True
            snapshot['mod_count'] = len(snapshot.pop('mods'))
            snapshot['plugin_count'] = len(snapshot.pop('plugins'))
        if self._priority_index_unverified:
            snapshot['plugin_count' if compact else 'plugins'] = None
            gaps.pop('unknown_activation_count', None)
            gaps.update(priority_index_unverified=True, message=_PRIORITY_INDEX_WARNING)
        if gaps:
            snapshot.update(incomplete=True, **gaps)
        return snapshot

    def downloads(self, p, b):
        if p.keys() - {'name'}:
            raise ValueError('Downloads accepts only name, the exact local archive filename.')
        name = safe_existing_name(p['name']) if 'name' in p else None
        root = Path(self.o.downloadsPath())
        files = []
        with os.scandir(root) as entries:
            for entry in entries:
                if name is not None and entry.name != name:
                    continue
                leaf = Path(entry.name)
                if leaf.suffix.lower() not in _DOWNLOAD_ARCHIVE_SUFFIXES:
                    continue
                try:
                    info = entry.stat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    files.append((root / leaf, info.st_size))
        files.sort(key=lambda row: row[0])
        return {'archives': [{'name': path.name, 'path': str(path), 'bytes': size} for path, size in files]}

    def nexus_files(self, p, b):
        if self.nexus is None:
            raise ValueError('Nexus operations are unavailable in this MO2 session')
        return self.nexus.files(p)

    def nexus_find_archive(self, p, b):
        if self.nexus is None:
            raise ValueError('Nexus operations are unavailable in this MO2 session')
        return self.nexus.find_archive(p)

    def _nexus_download_change(self, operation, p, *, before_claim=None):
        if self.nexus is None:
            raise ValueError('Nexus operations are unavailable in this MO2 session')

        def revalidate():
            current = self.snapshot()
            if current['profile'] != p['expected_profile'] or current['revision'] != p['expected_revision']:
                raise ValueError('Profile or state changed while preparing the Nexus download')
            if self.running:
                raise ValueError('Close the game or running MO2-launched tools before requesting a download')
            self.check_write_policy()

        return getattr(self.nexus, operation)(p, revalidate=revalidate, before_claim=before_claim)

    def nexus_download(self, p, b, *, before_claim=None):
        return self._nexus_download_change('start', p, before_claim=before_claim)

    def nexus_download_retry(self, p, b, *, before_claim=None):
        return self._nexus_download_change('retry', p, before_claim=before_claim)

    def nexus_download_status(self, p, b):
        if self.nexus is None:
            raise ValueError('Nexus operations are unavailable in this MO2 session')
        return self.nexus.status(p)

    def file_conflict(self, p, b):
        relative = '/'.join(relative_path_parts(p['path'], existing=True))
        report = self._file_conflict(relative)
        self._check_conflict_winner(report, verify_provider_path=True)
        return report

    def _file_conflict(self, relative):
        origins = self.o.getFileOrigins(relative)
        if isinstance(origins, (str, bytes)) or origins is None:
            raise ValueError('MO2 reported an invalid file origin list')
        origins = list(origins)
        if any(not isinstance(origin, str) or not origin.strip() for origin in origins):
            raise ValueError('MO2 reported an invalid file origin')
        return {'path': relative, 'origins_in_priority_order': origins,
                'winning_physical_path': self.o.resolvePath(relative),
                'scope': 'MO2 virtual file origins, including archives when indexed by MO2; not ESP record conflicts'}

    def _check_conflict_winner(self, report, *, verify_provider_path=False, resolve_provider=None):
        winner, reason = self._conflict_winner(report['path'], report['origins_in_priority_order'],
                                               report['winning_physical_path'],
                                               verify_provider_path=verify_provider_path,
                                               resolve_provider=resolve_provider)
        report['current_winner'] = winner
        if reason is not None:
            report['reason'] = reason
        if reason == _UNVERIFIED_CONFLICT_PATH:
            report['winning_physical_path'] = None

    def _conflict_provider(self, origin):
        provider = self.o.modList().getMod(origin)
        key = origin.lower()
        if key == 'data' and (provider is None or provider.isForeign()):
            folder = self.o.managedGame().dataDirectory().absolutePath()
        elif key == 'overwrite' and (provider is None or provider.isOverwrite()):
            folder = self.o.overwritePath()
        elif provider is not None and key not in {'data', 'overwrite'}:
            if not (provider.isForeign() or provider.isOverwrite() or self.is_active(origin)):
                return None, 'Indexed winner and current MO2 activation disagree'
            folder = provider.absolutePath()
        else:
            return None, _CONFLICT_WINNER_MISMATCH
        return Path(folder), None

    def _conflict_winner(self, relative, origins, resolved, *, verify_provider_path=False, resolve_provider=None):
        """Check MO2's indexed winner against its reported path, including archive origins."""
        if not origins:
            return None, 'MO2 reported a resolved path without an indexed origin' if resolved else None
        if not isinstance(resolved, str) or not Path(resolved).is_absolute():
            return None, _CONFLICT_WINNER_MISMATCH
        origin = origins[0]
        folder, reason = (resolve_provider or self._conflict_provider)(origin)
        if reason is not None:
            return None, reason
        resolved = Path(resolved)
        if resolved != folder / relative:
            return None, _CONFLICT_WINNER_MISMATCH
        if verify_provider_path:
            try:
                _check_conflict_provider_path(folder, resolved)
            except (OSError, ValueError):
                return None, _UNVERIFIED_CONFLICT_PATH
        return origin, None

    def mod_conflicts(self, p, b):
        name = p['mod']
        maximum = p.get('max_files', 300)
        cursor = p.get('offset', 0)
        token = p.get('scan_id')
        if type(maximum) is not int or not 1 <= maximum <= 2000:
            raise ValueError('max_files must be an integer from 1 through 2000')
        if type(cursor) is not int or cursor < 0:
            raise ValueError('offset must be a nonnegative integer')
        if token is not None and (not isinstance(token, str) or len(token) != 32):
            raise ValueError('scan_id must be the token from the previous conflict page')
        if self.running:
            return {'mod': name, 'status': 'deferred', 'reason': 'game_or_tool_running',
                    'message': 'Repeat this conflict scan after the game or tools have closed and launch tracking is clear.',
                    'next_read_only_check': {'action': 'mod_conflicts', 'params': dict(p)}}
        if not self.disk_work.read_available():
            return defer_disk_read({'mod': name}, 'mod_conflicts', p)
        mod = self.mod(name)
        root = Path(mod.absolutePath())
        foreign = mod.isForeign()
        active = foreign or mod.isOverwrite() or self.is_active(name)
        name_key = name.lower()
        scan = None
        provider_facts = {}
        reused_providers = set()

        def resolve_provider(origin):
            # Only the provider's folder and eligibility are shared within a page.
            # Each file still gets its own MO2 origins and resolved path.
            if origin in provider_facts:
                reused_providers.add(origin)
            else:
                provider_facts[origin] = self._conflict_provider(origin)
            return provider_facts[origin]

        try:
            revision = self.snapshot(include_version_notices=False)['revision']
            scan = self.conflict_scans.get(name_key, root, revision, cursor, token)
            paths, next_offset = scan.page(cursor, maximum)
            files = []
            uninspected = list(scan.warnings)
            for relative in paths:
                try:
                    contained = contained_path(root, relative, existing=True)
                    if not stat.S_ISREG(contained.lstat().st_mode):
                        raise ValueError('The inspected entry is no longer a regular file')
                except (OSError, ValueError):
                    uninspected.append({'path': relative, 'reason': 'File path is unsafe or unavailable'})
                    continue
                try:
                    report = self._mod_file_overlap(relative, name_key, active, foreign,
                                                    resolve_provider=resolve_provider)
                except (OSError, ValueError, RuntimeError):
                    uninspected.append({'path': relative, 'reason': 'MO2 could not report current providers'})
                    continue
                if report is not None:
                    files.append(report)
            revision = self.snapshot(include_version_notices=False)['revision']
            for origin in reused_providers:
                try:
                    current_facts = self._conflict_provider(origin)
                except (OSError, ValueError, RuntimeError) as error:
                    raise ConflictScanChanged('The indexed provider became unavailable') from error
                if current_facts != provider_facts[origin]:
                    raise ConflictScanChanged('The indexed provider changed during the conflict scan')
            token = self.conflict_scans.finish(scan, revision, next_offset)
        except ConflictScanChanged:
            if scan is not None:
                self.conflict_scans.discard(scan)
            return {'mod': name, 'status': 'restart_required', 'reason': 'conflict_scan_changed',
                    'message': 'The earlier conflict scan no longer matches the current files or profile. Restart at offset 0.',
                    'next_read_only_check': {'action': 'mod_conflicts', 'params': {'mod': name, 'max_files': maximum}}}
        except BaseException:
            if scan is not None:
                self.conflict_scans.discard(scan)
            raise
        result = {'mod': name, 'mod_active': active, 'conflicts': files, 'uninspected': uninspected,
                  'scanned': len(paths), 'next_offset': next_offset,
                  'scope': "Loose files in the inspected mod checked against MO2's current virtual file origins, "
                           'which may include archives'}
        if scan.warnings_truncated:
            result['uninspected_truncated'] = True
        if scan.entry_limit_reached:
            result.update(status='scan_limit_reached', reason='conflict_scan_entry_limit',
                          entry_limit=scan.walked_entries - 1,
                          message='Partial results. The mod tree exceeded the entry limit including folders. '
                                  'Use file_conflict for known paths. No continuation is available.')
        elif next_offset is not None:
            params = {'mod': name, 'max_files': maximum, 'offset': next_offset}
            if token is not None:
                result['scan_id'] = params['scan_id'] = token
            else:
                result.update(continuation='stateless_offset',
                              message='Directory change notifications are unavailable. '
                                      'The next page rescans from the beginning and may reflect a changed tree.')
            result['next_read_only_check'] = {
                'action': 'mod_conflicts', 'params': params,
            }
        return result

    def _mod_file_overlap(self, relative, name_key, active, foreign, *, resolve_provider=None):
        report = self._file_conflict(relative)
        origins = report['origins_in_priority_order']
        providers = {}
        for origin in origins:
            providers.setdefault(origin.lower(), origin)
        in_origins = name_key in providers
        # Foreign entries can share a physical root with the rest of game Data.
        if foreign and not in_origins:
            return None
        self._check_conflict_winner(report, resolve_provider=resolve_provider)
        inconsistent_winner = 'reason' in report
        if not origins and not inconsistent_winner:
            return None
        other_providers = [origin for key, origin in providers.items() if key != name_key]
        if not other_providers and active == in_origins and not inconsistent_winner:
            return None
        winner = report['current_winner']
        if inconsistent_winner:
            relationship = 'unknown'
        elif active != in_origins:
            relationship = 'unknown'
            report['reason'] = 'Mod activation and current MO2 origins disagree'
        elif not active:
            relationship = 'inactive_overlap'
        else:
            relationship = 'wins' if winner.lower() == name_key else 'loses'
        return {**report, 'relationship': relationship,
                'inspected_mod_in_origins': in_origins, 'other_providers': other_providers}

    def config_path(self, p):
        scope = p.get('scope', 'mod')
        if scope == 'mod':
            mod = self.mod(p['mod'], writable=True)
            if mod.isSeparator():
                raise ValueError('Separators do not have editable mod configuration')
            return contained_path(mod.absolutePath(), p['path'], text_only=True)
        if scope == 'profile':
            filename = p['path']
            if filename.lower() not in {'skyrim.ini', 'skyrimprefs.ini', 'skyrimcustom.ini'}:
                raise ValueError('Only profile-local Skyrim game INIs can be edited')
            if not self.o.profile().localSettingsEnabled():
                raise ValueError('Enable profile-specific game settings first; global game INIs are not edited')
            return contained_path(self.o.profilePath(), filename, text_only=True)
        if scope == 'overwrite':
            return contained_path(self.o.overwritePath(), p['path'], text_only=True)
        raise ValueError('Unknown configuration scope')

    def read_config(self, p, b):
        return read_configuration(self.config_path(p), p)

    def write_config(self, p, b):
        return write_configuration(self, p, b)

    def get_backup(self, name):
        name = safe_name(name)
        path = contained_path(self.data / 'backups', name)
        if not path.is_dir():
            raise ValueError('Unknown backup ID')
        return path

    def restore_config(self, p, b):
        return restore_configuration(self, p, b)

    def create_separator(self, p, b):
        return create_managed_separator(self, p, b)

    def move_mod(self, name, priority):
        self.mod(name, writable=True)
        maximum = len(self.o.modList().allModsByProfilePriority()) - 1  # backups/Overwrite are automatic
        if type(priority) is not int or not 0 <= priority <= maximum:
            raise ValueError('Priority must be an integer within the movable list')
        if not self.o.modList().setPriority(name, priority):
            if self.o.modList().priority(name) != priority:
                raise RuntimeError('MO2 rejected this mod priority')
        return self.o.modList().priority(name)

    def set_mod_priority(self, p, b):
        persistence = self._change_modlist_entry(p, b, setting='priority')
        return {'name': p['mod'], 'priority': p['priority'], **persistence}

    def set_mod_active(self, p, b):
        persistence = self._change_modlist_entry(p, b, setting='active')
        return {'mod': p['mod'], 'active': p['active'], **persistence}

    @staticmethod
    def _matching_mod_activation(before, params):
        return type(params.get('active')) is bool and any(
            row['name'] == params.get('mod') and row['active'] is params['active']
            and not (row['separator'] or row['foreign'] or row['overwrite']) for row in before['mods'])

    def _routine_write_snapshot(self, params):
        before = self.snapshot()
        if (params.get('expected_profile', before['profile']) != before['profile']
                or params.get('expected_revision', before['revision']) != before['revision']):
            raise ValueError('MO2 state changed before the profile-list operation')
        return before

    def _require_routine_profile(self, before):
        if (self.o.profileName(), self.o.profilePath()) != (before['profile'], before['profile_path']):
            raise RuntimeError('Profile changed during saved-list verification')
        if self.running:
            raise RuntimeError('A game or MO2-launched tool is running')

    def _read_routine_profile_files(self, before, names):
        return read_profile_files(before['profile_path'], names,
                                  [len(names) * MAX_PROFILE_LIST_BYTES], file_limit=MAX_PROFILE_LIST_BYTES)

    def _prepare_routine_profile_files(self, before, backup, names, verify):
        # Native delayed writers may still be catching up with the current
        # view. Pump events without calling refresh or a setter ourselves.
        observed, prepared, mismatch = None, None, None

        def matches():
            nonlocal observed, prepared, mismatch
            self._require_routine_profile(before)
            observed = None
            try:
                observed = self._read_routine_profile_files(before, names)
                prepared = verify(observed)
            except (OSError, ValueError, RuntimeError) as error:
                mismatch = error
                return False
            return True

        matched = matches()
        if not matched and callable(self.wait_until):
            self.wait_until(matches, 5000)
            matched = matches()
        if backup is not None and observed is not None:
            keep_profile_files(backup / 'saved-profile', observed, file_limit=MAX_PROFILE_LIST_BYTES)
        if not matched:
            if observed is None:
                raise RuntimeError('Saved MO2 profile files cannot be read: ' + str(mismatch)) from mismatch
            raise RuntimeError('Saved MO2 profile differs from its live state: ' + str(mismatch)) from mismatch
        return observed, prepared

    def _require_routine_profile_files(self, before, saved, *, check_revision=True):
        self._require_routine_profile(before)
        if check_revision and require_same_context(self, before)['revision'] != before['revision']:
            raise ValueError('MO2 state changed before the native profile-list change')
        self.check_write_policy()
        observed = self._read_routine_profile_files(before, saved)
        changed = [name for name, data in saved.items() if observed[name] != data]
        if changed:
            raise RuntimeError('Saved MO2 profile files changed before the native write: ' + ', '.join(changed))

    def _verify_saved_mod_baseline(self, before, mods, files):
        aliases = []
        comparable = comparison_mods(self, mods, aliases, saved_modlist=files['modlist.txt'])
        matches, reason = ModListPersistence.saved_matches(files['modlist.txt'], comparable)
        if not matches:
            raise ValueError(reason)
        if 'plugins.txt' in files:
            check_saved_plugins(self.o, files, before['plugins'], allow_inactive_unavailable=True)
        return comparable, aliases

    def _prepare_managed_profile_write(self, before):
        def verify(files):
            return self._verify_saved_mod_baseline(before, before['mods'], files)

        try:
            saved, _ = self._prepare_routine_profile_files(before, None, PROFILE_FILES, verify)
        except (OSError, ValueError, RuntimeError) as error:
            self._saved_profile_preflight_failure(error, 'saved_profile_baseline_unverified')
            raise

        def check():
            try:
                self._require_routine_profile_files(before, saved)
            except (OSError, ValueError, RuntimeError) as error:
                self._saved_profile_preflight_failure(error, 'saved_profile_changed_before_native_write')
                raise
            return saved

        # A pending native save may have pumped events. Confirm the same approved
        # context before creating the backup, and recheck at native entry after
        # the archive or removal worker has returned.
        check()
        return saved, check

    @staticmethod
    def _saved_profile_preflight_failure(error, reason):
        error.bridge_failure = {**getattr(error, 'bridge_failure', {}),
                                'phase': 'preflight', 'reason': reason, 'changes_may_have_occurred': False,
                                'next_read_only_check': {'action': 'profile_state_diff', 'params': {}}}

    def _refresh_priority_index(self, before, check_live, read_verified_saved, *, mark_refresh_started=None):
        # A rebuild in flight may consume MO2's next refresh notification.
        # Keep conflict evidence unavailable until the fresh rebuild and its
        # verification have both finished.
        self._priority_index_unverified = True
        if self.wait_for_native_idle is not None:
            self.wait_for_native_idle()
        check_live()
        expected_saved = read_verified_saved()
        self.check_write_policy()
        if mark_refresh_started is not None:
            mark_refresh_started()
        self.refresh()
        refreshed = check_live()
        _verify_priority_plugin_refresh(before['plugins'], refreshed['plugins'],
            skyrim_se=before['recovery_identity']['game'].casefold() == 'skyrimse')
        try:
            current_saved = read_verified_saved()
        except (OSError, RuntimeError, ValueError) as error:
            raise RuntimeError('Saved profile changed during the priority refresh: ' + str(error)) from error
        if current_saved != expected_saved:
            raise RuntimeError('Saved profile changed during the priority refresh')
        self._priority_index_unverified = False

    def _change_modlist_entry(self, p, backup, *, setting, verify_only=False):
        stage = 'preflight'
        attempted = False
        try:
            name, requested = p['mod'], p[setting]
            mod = self.mod(name, writable=True)
            before = self._routine_write_snapshot(p)
            mods = ordered_mods(before)
            target_key = windows_name_key(name)
            target = next((row for row in mods if windows_name_key(row['name']) == target_key), None)
            if target is None:
                raise ValueError('The mod is absent from the current profile order')

            if setting == 'priority' and (type(requested) is not int or not 0 <= requested < len(mods)):
                raise ValueError('Priority must be an integer within the movable list')
            if setting == 'active' and (mod.isSeparator() or type(requested) is not bool):
                raise ValueError('Specify a regular mod and a boolean active value')
            if verify_only:
                if mod.name() != name or target['active'] is not requested:
                    raise ValueError('Mod state changed before verification; inspect the current profile')
                self.check_write_policy()

            persistence = ModListPersistence(self.o, self.wait_until)
            stage = 'verify-saved-baseline'

            refresh_priority = False
            if setting == 'priority':
                refresh_priority = (self._priority_index_unverified
                                    or priority_move_changes_precedence(mods, target, requested))
            game = before['recovery_identity']['game'].casefold()
            # Native refresh can update the plugin model and saved lists too.
            names = PROFILE_FILES if game == 'skyrimse' and (setting == 'active' or refresh_priority) else ('modlist.txt',)
            files, (planned, aliases) = self._prepare_routine_profile_files(
                before, backup, names, lambda saved: self._verify_saved_mod_baseline(before, mods, saved))
            if verify_only:
                self._require_routine_profile_files(before, files)
                return {'modlist_persisted': True, 'verified_mod_files': ['modlist.txt'], 'no_op': True,
                        'changes_may_have_occurred': False}
            if aliases and backup is not None:
                write_json(backup / 'metadata-identity-proof.json', {'mod_aliases': aliases})
            if setting == 'priority':
                moved = planned.pop(target['priority'])
                planned.insert(requested, moved)
                planned = [{**row, 'priority': index} for index, row in enumerate(planned)]
            else:
                planned[target['priority']]['active'] = requested

            def facts(rows):
                # Remote version metadata may change independently of the left pane.
                return [(row['name'], row['priority'], row['active'], os.path.normcase(os.path.normpath(row['path'])),
                         row['separator'], row['foreign'], row['overwrite'],
                         row['display_name'] if row['foreign'] else None) for row in rows]

            expected = facts(planned)

            def plugin_order(snapshot):
                return [(row['name'], row['priority'], row['active']) for row in snapshot['plugins']]

            def check_live():
                view = require_same_context(self, before)
                if refresh_priority and plugin_order(view) != plugin_order(before):
                    raise RuntimeError('Plugin order or activation changed during the priority update')
                current = ordered_mods(view)
                if facts(current) == expected:
                    return view
                if aliases:
                    observed_aliases = []
                    compared = comparison_mods(self, current, observed_aliases, saved_modlist=files['modlist.txt'])
                    if all(proof in aliases for proof in observed_aliases) and facts(compared) == expected:
                        return view
                raise RuntimeError('Observed mod order or enabled states differ from the requested change')

            self._require_routine_profile_files(before, files)
            locks = {}
            if target[setting] != requested:
                if setting == 'active':
                    stage = 'plugin-locks'
                    locks = check_mod_toggle(self, before, name, requested)
                elif refresh_priority and target['active']:
                    stage = 'plugin-locks'
                    locks = verified_locks(self, before)
                    if locks:
                        start, end = sorted((target['priority'], requested))
                        crossed = [row for row in mods[start:end + 1] if row['name'] != name]
                        placement_provider_evidence(self, before, target, crossed)
                stage = 'set-mod-' + setting
                attempted = True
                if setting == 'priority':
                    if refresh_priority:
                        self._priority_index_unverified = True
                    self.move_mod(name, requested)
                else:
                    self.o.modList().setActive(name, requested)
                    self._require_routine_profile(before)
                    self.check_write_policy()
                    self.refresh()
            stage = 'verify-mod-save'
            result = persistence.verify(planned, check_live)
            if refresh_priority:
                stage = 'refresh-priority-index'

                def read_verified_saved():
                    observed = self._read_routine_profile_files(before, names)
                    matches, reason = ModListPersistence.saved_matches(observed['modlist.txt'], planned)
                    if not matches or any(observed[key] != files[key] for key in names if key != 'modlist.txt'):
                        raise RuntimeError('Saved profile changed before the priority refresh: ' +
                                           (reason if not matches else 'plugin lists differ'))
                    return observed

                def mark_refresh_started():
                    nonlocal attempted
                    attempted = True

                self._refresh_priority_index(before, check_live, read_verified_saved,
                                             mark_refresh_started=mark_refresh_started)
                result['priority_index_refreshed'] = True
            verify_retained_locks(self, locks)
            return result
        except Exception as error:
            error.recovery_details = {'stage': stage, 'changes_may_have_occurred': attempted,
                                      'automatic_rollback_attempted': False}
            raise

    def _prepare_routine_plugin_write(self, before, backup):
        try:
            files, _ = self._prepare_routine_profile_files(
                before, backup, PROFILE_FILES[1:],
                lambda saved: check_saved_plugins(
                    self.o, saved, before['plugins'], allow_inactive_unavailable=True))
            self._require_routine_profile_files(before, files)
        except Exception as error:
            error.recovery_details = {'stage': 'verify-saved-baseline', 'changes_may_have_occurred': False,
                                      'automatic_rollback_attempted': False}
            raise
        return lambda: self._require_routine_profile_files(before, files, check_revision=False)

    @staticmethod
    def _validate_plugin_activation_request(p, before):
        # A save covers the whole list, including any unknown dependent or
        # unrelated plugin. Check one coherent view for all prerequisites.
        rows = before['plugins']
        require_known_activations(rows)
        name = p['plugin']
        names = {plugin_filename_key(row['name']): row for row in rows}
        if len(names) != len(rows):
            raise ValueError('Current plugin identities are ambiguous')
        target = names.get(plugin_filename_key(name)) if isinstance(name, str) else None
        if target is None or target['name'] != name or type(p['active']) is not bool:
            raise ValueError('Specify an existing plugin and a boolean active value')
        if p['active']:
            inactive = []
            for master in target['masters']:
                matched = names.get(plugin_filename_key(master))
                if matched is None or not matched['active']:
                    inactive.append(master)
            if inactive:
                raise ValueError('Enable required masters first: ' + ', '.join(inactive))
        else:
            key = plugin_filename_key(name)
            dependents = [row['name'] for row in rows if row['active']
                          and key in map(plugin_filename_key, row['masters'])]
            if dependents:
                error = ValueError('Disable dependent plugins first: ' + ', '.join(dependents))
                error.bridge_failure = {'reason': 'required_master_in_use'}
                raise error

    def _check_toggle_locks(self, before, p):
        states = {row['name']: row['active'] for row in before['plugins']}
        states[p['plugin']] = p['active']
        return check_lock_plan(self, before, states, states)

    def set_plugin_active(self, p, b):
        before = self._routine_write_snapshot(p)
        self._validate_plugin_activation_request(p, before)
        pl = self.o.pluginList()
        name = p['plugin']
        commit = PluginPersistence(self.o, self.m, self.wait_until)
        if not p['active'] and plugin_filename_key(name) in commit.primary:
            raise ValueError('Primary game plugins cannot be disabled')
        current_states = {row['name']: row['active'] for row in before['plugins']}
        order = list(current_states)
        states = {**current_states, name: p['active']}
        try:
            validate_full_plugin_activations(before['plugins'], states)
        except ValueError as error:
            error.bridge_failure = {'changes_may_have_occurred': False}
            raise
        before_save = self._prepare_routine_plugin_write(before, b)
        try:
            locks = self._check_toggle_locks(before, p)
        except ValueError as error:
            error.recovery_details = {'stage': 'plugin-locks', 'changes_may_have_occurred': False}
            raise

        def guard_save():
            before_save()
            # setState does not refresh the derived indexes. Compare lock intent
            # against the last committed view until the native save signal.
            check_lock_plan(self, before, order, states)

        try:
            self.check_write_policy()
            commit.check_live(order, current_states, stage='before the native setter')
            commit.check_activations({name: current_states[name]}, stage='before the native setter')
        except (ValueError, RuntimeError) as error:
            error.recovery_details = {'stage': 'plugin-preflight', 'changes_may_have_occurred': False}
            raise
        pl.setState(name, self.m.PluginState.ACTIVE if p['active'] else self.m.PluginState.INACTIVE)
        persistence = commit.commit(order, states, before_write=guard_save)
        verify_retained_locks(self, locks)
        return {'plugin': name, 'active': p['active'], **persistence}

    def _validate_plugin_order(self, order, before, *, check_locks=True):
        require_known_activations(before['plugins'])
        plugins = {item['name']: item for item in before['plugins']}
        if (not isinstance(order, list) or any(not isinstance(n, str) for n in order)
                or len(order) != len(set(order)) or set(order) != plugins.keys()):
            error = ValueError('Supply every currently visible plugin exactly once')
            error.bridge_failure = {'reason': 'incomplete_plugin_order'}
            raise error
        positions = {plugin_filename_key(name): i for i, name in enumerate(order)}
        if len(positions) != len(order):
            raise ValueError('Current plugin identities are ambiguous')
        for name in order:
            if any(positions.get(plugin_filename_key(master), -1) > positions[plugin_filename_key(name)]
                   for master in plugins[name]['masters']):
                raise ValueError('A master must load before its dependent: ' + name)
        forced_primary = list(self.o.managedGame().primaryPlugins()) if core_prefix_required() else []
        validate_core_plugin_prefix(order, forced_primary)
        if before['mo2_version'] != '2.5.2':
            return
        pl = self.o.pluginList()
        requested = list(positions)
        expected = {plugin_filename_key(name): {
            'master': item['master'],
            'light_extension': pl.hasLightExtension(name),
            'masters': set(map(plugin_filename_key, item['masters'])),
        } for name, item in plugins.items()}
        native_names = list(pl.pluginNames())
        native_order = native_relationship_order({'expected': expected, 'existing_order': requested},
                                                 native_names, forced_primary, before['plugins'])
        if native_order != requested:
            first_changed = next(i for i, (wanted, actual) in enumerate(zip(requested, native_order))
                                 if wanted != actual)
            error = ValueError(f'MO2 2.5.2 refresh would change the requested plugin order. '
                               f'First difference is position {first_changed + 1} ({order[first_changed]}).')
            error.bridge_failure = {'reason': 'native_plugin_order_would_change'}
            raise error
        if not check_locks:
            return
        try:
            locked = saved_locks_present(before['profile_path']) or live_locks_present(self.plugin_window, native_names)
        except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError) as cause:
            error = ValueError('MO2 plugin-order lock state could not be verified. Check it in MO2 before reordering.')
            error.bridge_failure = {'reason': 'native_plugin_order_locks_unverified'}
            raise error from cause
        if locked:
            error = ValueError('MO2 plugin-order locks are present. Review the locked plugins in MO2 before reordering.')
            error.bridge_failure = {'reason': 'native_plugin_order_locked'}
            raise error

    def set_plugin_order(self, p, b):
        before = self._routine_write_snapshot(p)
        pl = self.o.pluginList()
        order = p['plugins']
        commit = PluginPersistence(self.o, self.m, self.wait_until)
        states = {row['name']: row['active'] for row in before['plugins']}
        before_save = self._prepare_routine_plugin_write(before, b)
        try:
            self._validate_plugin_order(order, before)
            if before['mo2_version'] == '2.5.2':
                # Check the original bytes and write policy after walking the
                # native plugin model. This check does not pump Qt events.
                before_save()
            commit.check_live(list(states), states, stage='before the native setter')
        except (ValueError, RuntimeError) as error:
            error.bridge_failure = {**getattr(error, 'bridge_failure', {}), 'phase': 'preflight',
                                    'changes_may_have_occurred': False}
            raise
        pl.setLoadOrder(order)
        persistence = commit.commit(order, states, before_write=before_save)
        return {'requested': order, 'actual': sorted(pl.pluginNames(), key=pl.priority),
                'exact_match': True, **persistence}

    def archive(self, p):
        return validate_archive(p['archive'])

    def install_archive(self, p, b, *, check_saved_profile):
        return install_managed_archive(self, p, b, check_saved_profile=check_saved_profile)

    def update_archive(self, p, b, *, check_saved_profile, backup_revision):
        return update_managed_archive(self, p, b, check_saved_profile=check_saved_profile,
                                      backup_revision=backup_revision)

    def hide_file(self, p, b):
        mod = self.mod(p['mod'], writable=True)
        path = contained_path(mod.absolutePath(), p['path'])
        if path.name.lower() == 'meta.ini' or path.suffix.lower() in {'.esp', '.esm', '.esl'}:
            raise ValueError('Use plugin tools for ESP/ESM/ESL files; mod metadata is protected')
        hidden = Path(str(path) + '.mohidden')
        if not path.is_file() or hidden.exists():
            raise ValueError('File missing or an existing hidden copy would be overwritten')
        self.check_write_policy()
        path.rename(hidden)
        self.refresh()
        return {'hidden': p['path'], 'mod': p['mod'], 'scope': 'Shared mod file: affects every profile using this mod'}

    @staticmethod
    def _check_unhide_path(relative):
        if not isinstance(relative, str):
            return
        target = relative.casefold().removesuffix('.mohidden')
        if target.endswith(('.esp', '.esm', '.esl')):
            raise ValueError('Generic unhide would expose a plugin in shared mod storage. '
                             'Manage ESP/ESM/ESL files in MO2.')

    def unhide_file(self, p, b):
        self._check_unhide_path(p['path'])
        mod = self.mod(p['mod'], writable=True)
        path = contained_path(mod.absolutePath(), p['path'])
        hidden = contained_path(mod.absolutePath(), p['path'] + '.mohidden')
        if path.exists() or not hidden.is_file():
            raise ValueError('Hidden file missing or visible file already exists')
        self.check_write_policy()
        hidden.rename(path)
        self.refresh()
        return {'unhidden': p['path'], 'mod': p['mod']}

    def backups(self, p, b):
        root = self.data / 'backups'
        return {'backup_ids': sorted((x.name for x in root.iterdir() if x.is_dir()), reverse=True) if root.exists() else []}

    def _validate_restore_plugin_plan(self, plan, current):
        order = plan['order']
        order_changes = order != [row['name'] for row in current['plugins']]
        self._validate_plugin_order(order, current, check_locks=order_changes)
        if order_changes or current['mo2_version'] != '2.5.2':
            return {}
        # A restore frees full slots before enabling replacements. Even when
        # the final count is identical a locked plugin can move in between.
        remaining = {row['name']: row['active'] and plan['states'][row['name']] for row in current['plugins']}
        return check_lock_plan(self, current, order, plan['states'], (order, remaining))

    def restore_order(self, p, b, *, current):
        progress = {'stage': 'restore-preflight', 'changes_may_have_occurred': False,
                    'completed_steps': []}
        try:
            source = self.get_backup(p['backup_id'])
            before = read_order_backup(source)
            primary = list(self.o.managedGame().primaryPlugins())
            # Both save verifiers must be available BEFORE any mutation.
            PluginPersistence(self.o, self.m, self.wait_until)
            mod_save = ModListPersistence(self.o, self.wait_until)
            # A checkpoint describes the live model. It cannot authorize overwriting
            # a different saved choice, including for a plugin added since then.
            approved = current
            try:
                saved, _ = self._prepare_routine_profile_files(
                    approved, b, PROFILE_FILES,
                    lambda files: self._verify_saved_mod_baseline(approved, approved['mods'], files))
            except (OSError, ValueError, RuntimeError) as error:
                self._saved_profile_preflight_failure(error, 'saved_profile_baseline_unverified')
                raise
            plugin_files = {name: saved[name] for name in PROFILE_FILES[1:]}
            plan = build_restore_plan(before, current, primary,
                                      plugin_origins=self.o.getFileOrigins)
            locks = self._validate_restore_plugin_plan(plan, current)

            def guard_context(current=None):
                # Between setters, check the exact recovery identity without
                # enumerating the mod and plugin models again.
                if current is None:
                    current = {
                        'profile': self.o.profileName(),
                        'profile_path': self.o.profilePath(),
                        'paths': {'mods': self.o.modsPath(), 'downloads': self.o.downloadsPath(),
                                  'overwrite': self.o.overwritePath()},
                        'recovery_identity': {'bridge_data_path': str(self.data.resolve()),
                                              'game': self.o.managedGame().gameShortName()},
                    }
                if recovery_context(current) != plan['context']:
                    raise RuntimeError('Profile or physical context changed during restore; no further setters applied')
                if self.running:
                    raise RuntimeError('A game or MO2 tool started during restore; no further setters applied')

            def guarded_snapshot():
                current = self.snapshot()
                guard_context(current)
                return current

            def require_saved(files, *, check_revision=True):
                # Hold just the observed lists for this one comparison. Do
                # not carry a writer restriction into refresh or any setter.
                self._require_routine_profile(approved)
                with pin_saved_lists(Path(approved['profile_path']) / name for name in files):
                    self._require_routine_profile_files(approved, files, check_revision=check_revision)

            def before_mod_setter():
                guard_context()
                if progress['changes_may_have_occurred']:
                    self.check_write_policy()
                else:
                    require_saved(saved)
                progress['changes_may_have_occurred'] = True
                self._priority_index_unverified = True

            change_mods = bool(plan['mod_moves'] or plan['mod_states'])
            for name, priority in plan['mod_moves']:
                progress['stage'] = 'restore-mod-priority'
                before_mod_setter()
                self.move_mod(name, priority)
                progress['completed_steps'].append({'mod': name, 'priority': priority})
            for name, active in plan['mod_states']:
                progress['stage'] = 'restore-mod-state'
                before_mod_setter()
                self.o.modList().setActive(name, active)
                progress['completed_steps'].append({'mod': name, 'active': active})
            if change_mods:
                progress['stage'] = 'restore-mod-refresh'
                # An older refresh can swallow our request. Nothing below may
                # trust the index until our own rebuild and verification finish.
                if self.wait_for_native_idle is not None:
                    self.wait_for_native_idle()
                guard_context()
                require_saved(plugin_files, check_revision=False)
                self.refresh()
            progress['stage'] = 'restore-revalidate'
            current = guarded_snapshot()
            revalidate_restore_plan(plan, current,
                plugin_origins=self.o.getFileOrigins,
                primary_plugins=list(self.o.managedGame().primaryPlugins()))
            if change_mods:
                refreshed = self._validate_restore_plugin_plan(plan, current)
                verify_retained_locks(self, locks, now=refreshed)
                locks = refreshed
            commit = PluginPersistence(self.o, self.m, self.wait_until)
            pl = self.o.pluginList()
            current_states = {item['name']: item['active'] for item in current['plugins']}
            remaining_active = {name: active and plan['states'][name] for name, active in current_states.items()}
            progress['stage'] = 'restore-plugin-state'
            guard_context()
            require_saved(plugin_files if change_mods else saved, check_revision=not change_mods)
            if plan['order'] != list(current_states):
                commit.check_live(list(current_states), current_states, stage='before restoring plugin order')
                progress['changes_may_have_occurred'] = True
                pl.setLoadOrder(plan['order'])
                progress['completed_steps'].append({'plugin_order_setter_returned': True})

            def restore_states(positions, expected, enable):
                # Check the whole phase after its first policy callback. In
                # particular setLoadOrder may have changed more than order.
                # Re-read each target last without a full scan per setter.
                first = True
                state = self.m.PluginState.ACTIVE if enable else self.m.PluginState.INACTIVE
                for position in positions:
                    name = plan['order'][position]
                    if expected[name] == plan['states'][name] or plan['states'][name] != enable:
                        continue
                    guard_context()
                    self.check_write_policy()
                    if first:
                        commit.check_live(plan['order'], expected, stage='before restoring plugin states')
                        first = False
                    if pl.priority(name) != position:
                        raise RuntimeError('Plugin priority changed before the native setter: ' + name)
                    commit.check_activations({name: expected[name]}, stage='before the native setter')
                    progress['changes_may_have_occurred'] = True
                    pl.setState(name, state)
                    progress['completed_steps'].append({'plugin': name, 'requested_active': enable})

            # Release full slots before using them. Reverse order disables
            # dependents first; forward order enables masters first.
            positions = range(len(plan['order']))
            restore_states(reversed(positions), current_states, False)
            progress['stage'] = 'restore-pre-enable'
            revalidate_restore_plan(plan, guarded_snapshot(),
                plugin_origins=self.o.getFileOrigins,
                primary_plugins=list(self.o.managedGame().primaryPlugins()),
                remaining_active=remaining_active)
            progress['stage'] = 'restore-plugin-state'
            restore_states(positions, remaining_active, True)
            progress['completed_steps'].append({'plugin_order_and_states_applied': True})
            progress['stage'] = 'verify-plugin-save'
            guard_context()
            def before_plugin_save():
                guard_context()
                latest = self._validate_restore_plugin_plan(plan, current)
                verify_retained_locks(self, locks, now=latest)
                require_saved(plugin_files, check_revision=False)
                progress['changes_may_have_occurred'] = True

            persistence = commit.commit(plan['order'], plan['states'], before_write=before_plugin_save)

            def check_final():
                verify_restore_result(plan, guarded_snapshot(),
                    plugin_origins=self.o.getFileOrigins,
                    primary_plugins=list(self.o.managedGame().primaryPlugins()))
                matches, why = commit.saved_matches(plan['order'], plan['states'])
                if not matches:
                    raise RuntimeError('Saved plugin files changed during final restore verification: ' + why)

            progress['stage'] = 'verify-mod-save'
            final_snapshot = self.snapshot()
            check_final()
            mod_persistence = mod_save.verify(final_snapshot['mods'], check_final)
            check_final()
            verify_retained_locks(self, locks)
            if change_mods:
                self._priority_index_unverified = False
            return {**persistence, **mod_persistence,
                    'verified_files': persistence['verified_files'] + ['modlist.txt'],
                    'restored_profile_order': before['profile'],
                    'extra_mods_disabled': plan['extra_mods_disabled'],
                    'scope': 'Priorities and enabled states only; mod files and removed mods are not restored'}
        except Exception as error:
            error.recovery_details = {**progress, 'automatic_rollback_attempted': False}
            raise

    def remove_empty_separator(self, p, b):
        self.check_write_policy()
        return remove_managed_separator(self, p, b)

    def remove_mod(self, p, b, *, check_saved_profile):
        return remove_managed_mod(self, p, b, check_saved_profile=check_saved_profile)

    def diagnostics(self, p, b):
        if self._priority_index_unverified:
            return {'profile': self.o.profileName(), 'priority_index_unverified': True, 'incomplete': True,
                    'problems': [{'type': 'priority_index_unverified'}], 'full_plugins': None,
                    'light_plugins': None, 'message': _PRIORITY_INDEX_WARNING}
        plugins = self._plugin_rows(diagnostics_only=True)
        positions = {}
        duplicates = set()
        unknown = set()
        unknown_count = 0
        problems = []
        for plugin in plugins:
            key = plugin_filename_key(plugin['name'])
            if key in positions:
                duplicates.add(key)
            if plugin['active']:
                positions[key] = plugin['priority']
            else:
                positions.setdefault(key, None)
                if plugin.get('activation_unknown'):
                    unknown.add(key)
                    unknown_count += 1
                    problems.append({'type': 'activation_unknown', 'plugin': plugin['name']})
        for plugin in plugins:
            if not plugin['active']:
                continue
            for master in plugin['masters']:
                key = plugin_filename_key(master)
                if key in duplicates:
                    problems.append({'type': 'ambiguous_master', 'plugin': plugin['name'], 'master': master})
                elif positions.get(key) is None:
                    if key not in unknown:
                        problems.append({'type': 'missing_or_disabled_master', 'plugin': plugin['name'], 'master': master})
                elif positions[key] > plugin['priority']:
                    problems.append({'type': 'master_loads_after_dependent', 'plugin': plugin['name'], 'master': master})
        full = sum(x['active'] and not x['light'] for x in plugins)
        light = sum(x['active'] and x['light'] for x in plugins)
        if full > SKYRIM_SE_FULL_PLUGIN_LIMIT:
            problems.append({'type': 'full_plugin_limit', 'count': full})
        if light > 4096:
            problems.append({'type': 'light_plugin_limit', 'count': light})
        result = {'profile': self.o.profileName(), 'problems': problems, 'full_plugins': full, 'light_plugins': light,
                  'limits': 'Checks plugin dependencies and budgets; cannot certify DLL, animation or ESP record compatibility'}
        if unknown_count:
            result.update(incomplete=True, unknown_activation_count=unknown_count,
                          message='Counts and dependency checks cover confirmed active plugins only.')
        return result

    def logs(self, p, b):
        return read_diagnostic_log(p.get('lines', 50))


