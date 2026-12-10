"""All organizer access in this module runs on MO2's Qt GUI thread."""
import os
import re
import secrets
import shutil
import stat
import time
import uuid
from pathlib import Path

from .common import (VERSION, atomic_write, contained_path, digest, relative_path_parts,
                     safe_name, snapshot_for_backup, snapshot_revision, write_json)
from .persistence import PluginPersistence
from .mo2_settings import core_prefix_required
from .configuration_encoding import decode_configuration
from .archive_worker import ArchiveVerificationError, ArchiveVerifier
from .disk_work import DiskWork, PRIORITY_DRAIN_MS, defer_disk_read
from .conflict_scan import ConflictScanChanged, ConflictScans
from .managed_operations import (create_separator as create_managed_separator,
    install_archive as install_managed_archive, update_archive as update_managed_archive,
    remove_mod as remove_managed_mod, validate_archive)
from .config_recovery import write_configuration, restore_configuration
from .order_recovery import (
    SKYRIM_SE_FULL_PLUGIN_LIMIT, build_restore_plan, read_order_backup, recovery_context,
    revalidate_restore_plan, validate_core_plugin_prefix, validate_full_plugin_activations, verify_restore_result,
)
from .mod_persistence import MAX_PROFILE_LIST_BYTES, ModListPersistence
from .planned_profile_state import PROFILE_FILES, check_saved_plugins, keep_profile_files, read_profile_files
from .prospective_plugins import comparison_mods, native_relationship_order
from .plugin_order_locks import live_locks_present, saved_locks_present
from .native_backups import browse_native_mod_backups
from .profile_usage import report_mod_profile_usage
from .optional_plugin_preview import preview_optional_plugin
from .plugin_identity import plugin_filename_key, windows_name_key
from .replacement_preview import preview_mod_replacement
from .staged_recovery import inspect_staged_update
from .staged_resume import resume_staged_update
from .recovery_history import RecoveryHistoryListings, search_recovery_history
from .recovery_storage import summarize_recovery_storage
from .recovery_retention import (build_recovery_cleanup_preview, cleanup_preview_days, finish_cleanup_preview,
                                 observe_cleanup_preview, unavailable_cleanup_preview)
from .profile_state_diff import profile_state_diff
from .mod_change_previews import ModChangePreviews
from .mod_placement import build_placement, ordered_mods, require_same_context
from .mod_rename import build_rename
from .log_diagnostics import read_diagnostic_log

READ_ACTIONS = {'status', 'snapshot', 'downloads', 'file_conflict', 'mod_conflicts',
                'read_config', 'diagnostics', 'backups', 'logs', 'api_capabilities', 'profiles',
                'native_mod_backups', 'mod_profile_usage', 'preview_mod_change', 'preview_optional_plugin', 'preview_mod_replacement',
                'inspect_staged_update', 'search_recovery_history', 'recovery_storage', 'preview_recovery_cleanup',
                'profile_state_diff',
                'nexus_files', 'nexus_download_status', 'nexus_find_archive'}
WRITE_ACTIONS = {'create_separator', 'set_mod_priority', 'set_mod_active', 'set_plugin_active',
                 'set_plugin_order', 'install_archive', 'update_archive', 'write_config',
                 'restore_config', 'hide_file', 'unhide_file', 'restore_order', 'remove_empty_separator',
                 'remove_mod', 'select_profile', 'place_mod', 'rename_mod', 'nexus_download', 'nexus_download_retry', 'resume_staged_update'}
_PRIORITY_STORAGE_WRITES = {'install_archive', 'update_archive', 'resume_staged_update', 'remove_mod'}
_SAVED_PROFILE_WRITES = {'install_archive', 'update_archive', 'remove_mod'}
_UNVERIFIED_CONFLICT_PATH = 'The indexed winner has a linked, unsafe, or unavailable physical path'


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


class Operations:
    def __init__(self, organizer, mobase, data_path, refresh, select_profile=None, wait_until=None,
                 *, archive_wait_until=None, archive_prepare_rearm=None):
        self.o, self.m = organizer, mobase
        self.data = Path(data_path)
        self.refresh = refresh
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
        self.running = set()
        self.nexus = None
        self.conflict_scans = ConflictScans()
        self.recovery_history_listings = RecoveryHistoryListings()
        self.resume_token_key = secrets.token_bytes(32)
        self.mod_previews = ModChangePreviews(self, secrets.token_bytes(32), {
            'place_mod': lambda params, before: build_placement(self, params, before),
            'rename_mod': lambda params, before: build_rename(self, params, before),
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

    def snapshot(self, *, include_version_notices=True):
        mods = []
        ml = self.o.modList()
        for name in ml.allModsByProfilePriority():
            mod = ml.getMod(name)
            if mod is None:
                continue
            row = {'name': name, 'display_name': ml.displayName(name),
                   'priority': ml.priority(name), 'active': self.is_active(name),
                   'separator': mod.isSeparator(), 'foreign': mod.isForeign(),
                   'overwrite': mod.isOverwrite(), 'path': mod.absolutePath(),
                   'version': mod.version().displayString(), 'nexus_id': mod.nexusId()}
            if include_version_notices:
                row['latest_known_version'] = mod.newestVersion().displayString()
            mods.append(row)
        pl = self.o.pluginList()
        plugins = []
        for name in pl.pluginNames():
            plugins.append({'name': name, 'priority': pl.priority(name), 'load_order': pl.loadOrder(name),
                            'active': pl.state(name) == self.m.PluginState.ACTIVE,
                            'origin': pl.origin(name), 'masters': list(pl.masters(name)),
                            'light': pl.isLightFlagged(name) or pl.hasLightExtension(name),
                            'master': pl.isMasterFlagged(name) or pl.hasMasterExtension(name)})
        plugins.sort(key=lambda item: item['priority'])
        result = {'bridge_version': VERSION, 'mo2_version': self.o.appVersion().displayString(),
                  'profile': self.o.profileName(), 'profile_path': self.o.profilePath(),
                  'paths': {'mods': self.o.modsPath(), 'downloads': self.o.downloadsPath(),
                            'overwrite': self.o.overwritePath()}, 'mods': mods, 'plugins': plugins,
                  'running_applications': sorted(self.running),
                  'recovery_identity': {'bridge_data_path': str(self.data.resolve()),
                                        'game': self.o.managedGame().gameShortName()}}
        result['revision'] = snapshot_revision(result)
        return result

    def dispatch(self, action, p):
        backup = None
        backup_created = False
        operation_entered = False
        phase = 'preflight'
        result = None
        prepared = None
        backup_revision = None
        saved_profile = None
        check_saved_profile = None
        disk_reserved = False
        mutating = isinstance(action, str) and action in WRITE_ACTIONS
        try:
            if action not in READ_ACTIONS | WRITE_ACTIONS:
                raise ValueError('Unknown action: ' + str(action))
            if not isinstance(p, dict):
                raise ValueError('Parameters must be a JSON object')
            if mutating:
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
                    prepared = self.mod_previews.prepare_apply(action, p, before)
                if action == 'set_mod_active' and self._matching_mod_activation(before, p):
                    persistence = self._change_modlist_entry(p, None, setting='active', verify_only=True)
                    return {'mod': p['mod'], 'active': p['active'], **persistence}
                if action == 'set_plugin_active':
                    self._validate_plugin_activation_request(p)
                elif action == 'set_plugin_order':
                    self._validate_plugin_order(p['plugins'], before)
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
                    write_json(backup / 'before.json', backup_snapshot)
                    backup_revision = backup_snapshot['revision']
                    if self.link_job_backup is not None:
                        self.link_job_backup(backup)
                    if saved_profile is not None:
                        keep_profile_files(backup / 'saved-profile', saved_profile, file_limit=MAX_PROFILE_LIST_BYTES)
            phase = 'operation'
            operation_entered = True
            if prepared is not None:
                result = prepared.apply(backup)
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
        result = {'bridge_version': VERSION, 'profile': self.o.profileName(), 'running_applications': sorted(self.running),
                  'allow_permanent_removal': self.permanent_removal_enabled(),
                  'disk_work': self.disk_work.describe()}
        if callable(getattr(self.running, 'describe', None)):
            result['running_application_tracking'] = self.running.describe()
        if callable(getattr(self, 'job_retention', None)):
            result['job_retention'] = self.job_retention()
        return result

    def api_capabilities(self, p, b):
        # Installer controls use a separate dispatch path in the plugin.
        result = {'bridge_version': VERSION,
                  'read_actions': sorted(READ_ACTIONS | {'installer_state'}),
                  'write_actions': sorted(WRITE_ACTIONS | {'installer_choose'}),
                  'organizer_methods': [x for x in dir(self.o) if not x.startswith('_')]}
        if callable(getattr(self.running, 'describe', None)):
            result['running_application_tracking'] = self.running.describe()
        if callable(getattr(self, 'job_retention', None)):
            result['job_retention'] = self.job_retention()
        return result

    def preview_mod_change(self, p, b):
        return self.mod_previews.preview(p)

    def preview_optional_plugin(self, p, b):
        return preview_optional_plugin(self, p)

    def preview_mod_replacement(self, p, b):
        return preview_mod_replacement(self, p)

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

    def preview_recovery_cleanup(self, p, b):
        days = cleanup_preview_days(p)
        action = 'preview_recovery_cleanup'
        if self.running:
            return {'status': 'deferred', 'reason': 'game_or_tool_running',
                    'next_read_only_check': {'action': action, 'params': dict(p)}}
        if not self.disk_work.read_available():
            return defer_disk_read({}, action, p)
        game = self.o.managedGame().gameShortName()
        interruption = getattr(self, 'cleanup_preview_interruption', None)
        interrupt = interruption() if interruption is not None else None

        def deferred_for_launch():
            return {'status': 'deferred', 'reason': 'tool_launch_during_preview',
                    'next_read_only_check': {'action': action, 'params': dict(p)}}

        try:
            with observe_cleanup_preview(self.data) as watch:
                result = self.archive_verifier.run(build_recovery_cleanup_preview, self.data, game, days, watch,
                                                   interrupt=interrupt)
                if interrupt is not None and interrupt.is_set():
                    return deferred_for_launch()
                if self.running or not watch.current():
                    return unavailable_cleanup_preview(days, 'bridge_data_or_launch_state_changed')
                return finish_cleanup_preview(result)
        except ArchiveVerificationError as error:
            if error.reason == 'archive_verification_interrupted_for_launch':
                return deferred_for_launch()
            return unavailable_cleanup_preview(days, error.reason)
        except (OSError, ValueError):
            return unavailable_cleanup_preview(days, 'local_preview_evidence_unavailable')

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
        self.profile_selector(p['profile'])
        self.refresh()
        if self.o.profileName() != p['profile']:
            raise RuntimeError('MO2 did not switch profiles')
        return {'profile': self.o.profileName()}

    def snapshot_action(self, p, b):
        compact = p.get('compact', False)
        if type(compact) is not bool:
            raise ValueError('Snapshot compact must be a boolean')
        snapshot = self.snapshot()
        if compact:
            snapshot['compact'] = True
            snapshot['mod_count'] = len(snapshot.pop('mods'))
            snapshot['plugin_count'] = len(snapshot.pop('plugins'))
        return snapshot

    def downloads(self, p, b):
        files = []
        for path in sorted(Path(self.o.downloadsPath()).iterdir()):
            if path.is_file() and path.suffix.lower() in {'.zip', '.7z', '.rar', '.omod', '.fomod'}:
                files.append({'name': path.name, 'path': str(path), 'bytes': path.stat().st_size})
        return {'archives': files}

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

    def _check_conflict_winner(self, report, *, verify_provider_path=False):
        winner, reason = self._conflict_winner(report['path'], report['origins_in_priority_order'],
                                               report['winning_physical_path'],
                                               verify_provider_path=verify_provider_path)
        report['current_winner'] = winner
        if reason is not None:
            report['reason'] = reason
        if reason == _UNVERIFIED_CONFLICT_PATH:
            report['winning_physical_path'] = None

    def _conflict_winner(self, relative, origins, resolved, *, verify_provider_path=False):
        """Check MO2's indexed winner against its reported path, including archive origins."""
        no_match = 'The indexed winner could not be matched to the reported path'
        if not origins:
            return None, 'MO2 reported a resolved path without an indexed origin' if resolved else None
        if not isinstance(resolved, str) or not Path(resolved).is_absolute():
            return None, no_match
        origin = origins[0]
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
            return None, no_match
        folder, resolved = Path(folder), Path(resolved)
        if resolved != folder / relative:
            return None, no_match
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
                    report = self._mod_file_overlap(relative, name_key, active, foreign)
                except (OSError, ValueError, RuntimeError):
                    uninspected.append({'path': relative, 'reason': 'MO2 could not report current providers'})
                    continue
                if report is not None:
                    files.append(report)
            revision = self.snapshot(include_version_notices=False)['revision']
            token = self.conflict_scans.finish(scan, revision, next_offset)
        except ConflictScanChanged:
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
                          message='Stopped at the directory scan limit. The results are partial. '
                                  'Use file_conflict for known paths.')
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

    def _mod_file_overlap(self, relative, name_key, active, foreign):
        report = self._file_conflict(relative)
        origins = report['origins_in_priority_order']
        providers = {}
        for origin in origins:
            providers.setdefault(origin.lower(), origin)
        in_origins = name_key in providers
        # Foreign entries can share a physical root with the rest of game Data.
        if foreign and not in_origins:
            return None
        self._check_conflict_winner(report)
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
        path = self.config_path(p)
        if not path.exists():
            return {'path': str(path), 'exists': False, 'sha256': None, 'text': ''}
        if path.stat().st_size > 1024 * 1024:
            raise ValueError('Configuration file exceeds the 1 MiB limit')
        content = path.read_bytes()
        return {'path': str(path), 'exists': True, 'sha256': digest(content), **decode_configuration(content)}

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

            # MO2 refreshes the plugin list when mod activation changes.
            game = before['recovery_identity']['game'].casefold()
            names = PROFILE_FILES if setting == 'active' and game == 'skyrimse' else ('modlist.txt',)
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

            def check_live():
                current = ordered_mods(require_same_context(self, before))
                if facts(current) == expected:
                    return
                if aliases:
                    observed_aliases = []
                    compared = comparison_mods(self, current, observed_aliases, saved_modlist=files['modlist.txt'])
                    if all(proof in aliases for proof in observed_aliases) and facts(compared) == expected:
                        return
                raise RuntimeError('Observed mod order or enabled states differ from the requested change')

            self._require_routine_profile_files(before, files)
            if target[setting] != requested:
                stage = 'set-mod-' + setting
                attempted = True
                if setting == 'priority':
                    self.move_mod(name, requested)
                else:
                    self.o.modList().setActive(name, requested)
                    self._require_routine_profile(before)
                    self.check_write_policy()
                    self.refresh()
            stage = 'verify-mod-save'
            return persistence.verify(planned, check_live)
        except Exception as error:
            error.recovery_details = {'stage': stage, 'changes_may_have_occurred': attempted,
                                      'automatic_rollback_attempted': False}
            raise

    def plugin_state(self):
        pl = self.o.pluginList()
        return {n: pl.state(n) == self.m.PluginState.ACTIVE for n in pl.pluginNames()}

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

    def _validate_plugin_activation_request(self, p):
        pl = self.o.pluginList()
        name = p['plugin']
        visible = list(pl.pluginNames())
        if name not in visible or type(p['active']) is not bool:
            raise ValueError('Specify an existing plugin and a boolean active value')
        names = {plugin_filename_key(n): n for n in visible}
        if len(names) != len(visible):
            raise ValueError('Current plugin identities are ambiguous')
        if p['active']:
            inactive = []
            for master in pl.masters(name):
                matched = names.get(plugin_filename_key(master))
                if matched is None or pl.state(matched) != self.m.PluginState.ACTIVE:
                    inactive.append(master)
            if inactive:
                raise ValueError('Enable required masters first: ' + ', '.join(inactive))
        else:
            key = plugin_filename_key(name)
            dependents = [n for n in visible if pl.state(n) == self.m.PluginState.ACTIVE
                          and key in set(map(plugin_filename_key, pl.masters(n)))]
            if dependents:
                error = ValueError('Disable dependent plugins first: ' + ', '.join(dependents))
                error.bridge_failure = {'reason': 'required_master_in_use'}
                raise error

    def set_plugin_active(self, p, b):
        before = self._routine_write_snapshot(p)
        self._validate_plugin_activation_request(p)
        pl = self.o.pluginList()
        name = p['plugin']
        commit = PluginPersistence(self.o, self.m, self.wait_until)
        if not p['active'] and plugin_filename_key(name) in commit.primary:
            raise ValueError('Primary game plugins cannot be disabled')
        order = sorted(pl.pluginNames(), key=pl.priority)
        current_states = self.plugin_state()
        states = {**current_states, name: p['active']}
        plugins = [dict(name=plugin, active=current_states[plugin],
                        light=pl.isLightFlagged(plugin) or pl.hasLightExtension(plugin))
                   for plugin in order]
        try:
            validate_full_plugin_activations(plugins, states)
        except ValueError as error:
            error.bridge_failure = {'changes_may_have_occurred': False}
            raise
        before_save = self._prepare_routine_plugin_write(before, b)
        pl.setState(name, self.m.PluginState.ACTIVE if p['active'] else self.m.PluginState.INACTIVE)
        persistence = commit.commit(order, states, before_write=before_save)
        return {'plugin': name, 'active': p['active'], **persistence}

    def _validate_plugin_order(self, order, before):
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
        states = self.plugin_state()
        before_save = self._prepare_routine_plugin_write(before, b)
        try:
            self._validate_plugin_order(order, before)
            if before['mo2_version'] == '2.5.2':
                # Check the original bytes and write policy after walking the
                # native plugin model. This check does not pump Qt events.
                before_save()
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
        hidden.rename(path)
        self.refresh()
        return {'unhidden': p['path'], 'mod': p['mod']}

    def backups(self, p, b):
        root = self.data / 'backups'
        return {'backup_ids': sorted((x.name for x in root.iterdir() if x.is_dir()), reverse=True) if root.exists() else []}

    def restore_order(self, p, b):
        progress = {'stage': 'restore-preflight', 'changes_may_have_occurred': False,
                    'completed_steps': []}
        try:
            source = self.get_backup(p['backup_id'])
            before = read_order_backup(source)
            current = self.snapshot()
            primary = list(self.o.managedGame().primaryPlugins())
            # Both save verifiers must be available BEFORE any mutation.
            PluginPersistence(self.o, self.m, self.wait_until)
            mod_save = ModListPersistence(self.o, self.wait_until)
            plan = build_restore_plan(before, current, primary,
                                      plugin_origins=self.o.getFileOrigins)

            def guard_context():
                current = self.snapshot()
                if recovery_context(current) != plan['context']:
                    raise RuntimeError('Profile or physical context changed during restore; no further setters applied')
                if self.running:
                    raise RuntimeError('A game or MO2 tool started during restore; no further setters applied')
                return current

            for name, priority in plan['mod_moves']:
                progress['stage'] = 'restore-mod-priority'
                guard_context()
                self.check_write_policy()
                progress['changes_may_have_occurred'] = True
                self.move_mod(name, priority)
                progress['completed_steps'].append({'mod': name, 'priority': priority})
            for name, active in plan['mod_states']:
                progress['stage'] = 'restore-mod-state'
                guard_context()
                self.check_write_policy()
                progress['changes_may_have_occurred'] = True
                self.o.modList().setActive(name, active)
                progress['completed_steps'].append({'mod': name, 'active': active})
            if plan['mod_moves'] or plan['mod_states']:
                progress['stage'] = 'restore-mod-refresh'
                self.refresh()
            progress['stage'] = 'restore-revalidate'
            current = guard_context()
            revalidate_restore_plan(plan, current,
                plugin_origins=self.o.getFileOrigins,
                primary_plugins=list(self.o.managedGame().primaryPlugins()))
            commit = PluginPersistence(self.o, self.m, self.wait_until)
            pl = self.o.pluginList()
            current_states = {item['name']: item['active'] for item in current['plugins']}
            remaining_active = {name: active and plan['states'][name] for name, active in current_states.items()}
            progress['stage'] = 'restore-plugin-state'
            guard_context()
            self.check_write_policy()
            progress['changes_may_have_occurred'] = True
            pl.setLoadOrder(plan['order'])
            progress['completed_steps'].append({'plugin_order_setter_returned': True})
            # Release full slots before using them. Reverse order disables
            # dependents first; forward order enables masters first.
            for name in reversed(plan['order']):
                if current_states[name] and not remaining_active[name]:
                    guard_context()
                    self.check_write_policy()
                    pl.setState(name, self.m.PluginState.INACTIVE)
                    progress['completed_steps'].append({'plugin': name, 'requested_active': False})
            progress['stage'] = 'restore-pre-enable'
            revalidate_restore_plan(plan, guard_context(),
                plugin_origins=self.o.getFileOrigins,
                primary_plugins=list(self.o.managedGame().primaryPlugins()),
                remaining_active=remaining_active)
            progress['stage'] = 'restore-plugin-state'
            for name in plan['order']:
                if plan['states'][name] and not remaining_active[name]:
                    guard_context()
                    self.check_write_policy()
                    pl.setState(name, self.m.PluginState.ACTIVE)
                    progress['completed_steps'].append({'plugin': name, 'requested_active': True})
            progress['completed_steps'].append({'plugin_order_and_states_applied': True})
            progress['stage'] = 'verify-plugin-save'
            guard_context()
            persistence = commit.commit(plan['order'], plan['states'], before_write=self.check_write_policy)

            def check_final():
                guard_context()
                verify_restore_result(plan, self.snapshot(),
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
            return {**persistence, **mod_persistence,
                    'verified_files': persistence['verified_files'] + ['modlist.txt'],
                    'restored_profile_order': before['profile'],
                    'extra_mods_disabled': plan['extra_mods_disabled'],
                    'scope': 'Priorities and enabled states only; mod files and removed mods are not restored'}
        except Exception as error:
            error.recovery_details = {**progress, 'automatic_rollback_attempted': False}
            raise

    def remove_empty_separator(self, p, b):
        mod = self.mod(p['mod'], writable=True)
        if not mod.isSeparator():
            raise ValueError('Only empty separators can be removed through this tool')
        contents = list(Path(mod.absolutePath()).iterdir())
        if any(x.name.lower() != 'meta.ini' or not x.is_file() for x in contents):
            raise ValueError('Separator contains unexpected files; removal refused')
        removed = self.o.modList().removeMod(mod)
        self.refresh()
        return {'removed': bool(removed), 'name': p['mod']}

    def remove_mod(self, p, b, *, check_saved_profile):
        return remove_managed_mod(self, p, b, check_saved_profile=check_saved_profile)

    def diagnostics(self, p, b):
        snapshot = self.snapshot()
        positions = {}
        duplicates = set()
        for plugin in snapshot['plugins']:
            key = plugin_filename_key(plugin['name'])
            if key in positions:
                duplicates.add(key)
            if plugin['active']:
                positions[key] = plugin['priority']
            else:
                positions.setdefault(key, None)
        problems = []
        for plugin in snapshot['plugins']:
            if not plugin['active']:
                continue
            for master in plugin['masters']:
                key = plugin_filename_key(master)
                if key in duplicates:
                    problems.append({'type': 'ambiguous_master', 'plugin': plugin['name'], 'master': master})
                elif positions.get(key) is None:
                    problems.append({'type': 'missing_or_disabled_master', 'plugin': plugin['name'], 'master': master})
                elif positions[key] > plugin['priority']:
                    problems.append({'type': 'master_loads_after_dependent', 'plugin': plugin['name'], 'master': master})
        full = sum(x['active'] and not x['light'] for x in snapshot['plugins'])
        light = sum(x['active'] and x['light'] for x in snapshot['plugins'])
        if full > SKYRIM_SE_FULL_PLUGIN_LIMIT:
            problems.append({'type': 'full_plugin_limit', 'count': full})
        if light > 4096:
            problems.append({'type': 'light_plugin_limit', 'count': light})
        return {'profile': snapshot['profile'], 'problems': problems, 'full_plugins': full, 'light_plugins': light,
                'limits': 'Checks plugin dependencies and budgets; cannot certify DLL, animation or ESP record compatibility'}

    def logs(self, p, b):
        return read_diagnostic_log(p.get('lines', 50))


# Keep the public snapshot method callable internally without a parameter signature.
Operations.snapshot_rpc = Operations.snapshot_action
