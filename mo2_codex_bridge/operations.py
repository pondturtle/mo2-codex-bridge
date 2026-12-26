"""All organizer access in this module runs on MO2's Qt GUI thread."""
import os
import re
import secrets
import shutil
import stat
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .common import (READ_ACTION_NAMES, WRITE_ACTION_NAMES, VERSION, atomic_write, contained_path,
                     relative_path_parts, removed_action_message, safe_existing_name, safe_name,
                     encode_backup_snapshot, snapshot_for_backup, snapshot_revision, write_json)
from .persistence import (PluginPersistence, has_save_anchor, plugin_file_lines, plugin_name_risks, require_known_activations,
                          require_safe_plugin_names, require_safe_saved_names)
from . import agent_reads
from .mo2_settings import core_prefix_required
from .configuration_encoding import profile_configuration_path, read_configuration
from .game_capabilities import is_skyrim_se, require_write_context, write_support
from .archive_worker import ArchiveVerifier
from .nexus_archive import INSTALLABLE_ARCHIVE_EXTENSIONS
from .disk_work import DiskWork, PRIORITY_DRAIN_MS, defer_disk_read
from .conflict_scan import ConflictScanChanged, ConflictScans
from .managed_operations import (available_mod_name, preflight_archive, create_separator as create_managed_separator,
    remove_empty_separator as remove_managed_separator,
    install_archive as install_managed_archive, update_archive as update_managed_archive,
    remove_mod as remove_managed_mod, validate_archive)
from .config_recovery import check_config_hash, write_configuration, restore_configuration
from .order_recovery import (
    SKYRIM_SE_FULL_PLUGIN_LIMIT, build_restore_plan, check_restore_reachability, read_order_backup, recovery_context,
    refuse_self_dependency, require_plugin_header, revalidate_restore_plan, validate_core_plugin_prefix,
    validate_full_plugin_activations, validate_plugin_state,
    verify_restore_result,
)
from .mod_persistence import MAX_PROFILE_LIST_BYTES, ModListPersistence
from .planned_profile_state import PROFILE_FILES, check_saved_plugins, keep_profile_files, profile_file_hashes, read_profile_files
from .prospective_plugins import comparison_mods, native_relationship_order
from .plugin_order_locks import (check_lock_plan, live_locks_present,
                                 report_locks, require_lock_support, saved_locks_present, verified_locks, verify_retained_locks)
from .native_backups import browse_native_mod_backups
from .profile_usage import _safe_stat, _signature, pin_saved_lists, report_mod_profile_usage, report_profiles
from .optional_plugin_preview import preview_optional_plugin
from .plugin_identity import plugin_filename_key, windows_name_key
from .replacement_preview import preview_mod_replacement
from .staged_recovery import inspect_staged_update
from .staged_resume import resume_staged_update
from .recovery_history import RecoveryHistoryListings, search_recovery_history
from .recovery_storage import summarize_recovery_storage
from .profile_state_diff import profile_state_diff
from .mod_toggle import plan_toggle, priority_plugin_headers
from .mod_change_previews import ModChangePlan, ModChangePreviews
from .mod_placement import (build_placement, ordered_mods, placement_provider_evidence, priority_move_changes_precedence,
                            require_same_context)
from .mod_rename import build_rename
from .log_diagnostics import read_diagnostic_log

# Dialog controls run immediately in BridgePlugin.enqueue, outside the queue.
READ_ACTIONS = frozenset(READ_ACTION_NAMES) - {'installer_state'}
WRITE_ACTIONS = frozenset(WRITE_ACTION_NAMES) - {'installer_choose'}
_DOWNLOADS = {'nexus_download', 'nexus_download_retry'}
_PRIORITY_STORAGE_WRITES = {'install_archive', 'update_archive', 'resume_staged_update', 'remove_mod', 'rename_mod'}
_SAVED_PROFILE_WRITES = {'install_archive', 'update_archive', 'remove_mod'}
_PRIORITY_INDEX_ACTIONS = {
    'file_conflict', 'mod_conflicts', 'mod_profile_usage', 'preview_mod_change',
    'preview_optional_plugin', 'preview_mod_replacement', 'place_mod', 'rename_mod',
    'install_archive', 'update_archive', 'resume_staged_update', 'remove_mod',
    'set_mod_active', 'set_plugin_active', 'set_plugin_order', 'restore_order', 'hide_file', 'unhide_file', 'select_profile',
}
_PRIORITY_INDEX_WARNING = ('MO2’s conflict index is unverified after a priority write, profile switch or visibility change. '
                           'Inspect the original job and saved order. '
                           'Check affected providers and restart MO2 if the index is still unverified.')
_CONFLICT_WINNER_MISMATCH = 'The indexed winner could not be matched to the reported path'
_UNVERIFIED_CONFLICT_PATH = 'The indexed winner has a linked, unsafe, or unavailable physical path'


def _check_conflict_provider_path(folder, resolved, *, checked_root=None):
    """Verify a directory chain and optional member. False means a missing member."""
    # Inspect parents before children, without traversing a detected link.
    if not resolved.is_absolute() or '..' in resolved.parts:
        raise ValueError(_UNVERIFIED_CONFLICT_PATH)
    parents = resolved.parents
    if checked_root is not None and folder.parent == checked_root and resolved.is_relative_to(folder):
        parents = parents[:len(resolved.parts) - len(checked_root.parts) - 1]
    for path in (*reversed(parents), resolved):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path != folder and path.is_relative_to(folder):
                return False
            raise
        regular = stat.S_ISREG if path == resolved and path != folder else stat.S_ISDIR
        if not regular(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(_UNVERIFIED_CONFLICT_PATH)
    return True


def _indexed_archive(organizer, cache, relative, resolved, origins):
    # Both archive members and loose files resolve to the same virtual path.
    # Query once per directory with a bounded callback budget for this page.
    directory = relative.rpartition('/')[0]
    key = windows_name_key(directory)
    if key not in cache:
        remaining = cache.setdefault(None, 1024)
        if remaining <= 0 or len(cache) > 8:
            return None
        rows = {}

        def collect(info):
            nonlocal remaining
            remaining -= 1
            if remaining < 0:
                raise ValueError('Archive index check exceeded its page budget')
            path = Path(info.filePath)
            leaf = windows_name_key(path.name)
            # Keep no MO2 objects. A duplicate leaf cannot identify a winner.
            if leaf in rows or not isinstance(info.archive, str):
                rows[leaf] = None
            else:
                indexed = tuple(info.origins)
                # Bound retained alternatives as well as file count.
                remaining -= len(indexed)
                if remaining < 0:
                    raise ValueError('Archive origin budget exceeded')
                rows[leaf] = (path, indexed, safe_existing_name(info.archive) if info.archive else '')
            return False

        try:
            organizer.findFileInfos(directory, collect)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            rows.clear()
        cache[None] = remaining
        cache[key] = rows if remaining >= 0 else {}
    row = cache[key].get(windows_name_key(resolved.name))
    if row and windows_name_key(str(row[0])) == windows_name_key(str(resolved)) and row[1] == tuple(origins):
        return row[2]
    return None


class _ConflictPage:
    """Keep only value data for the duration of a single GUI-thread read."""

    def __init__(self, ops, *, exact=False):
        self.ops = ops
        self.exact = exact
        self.generation = ops.conflict_scans.generation
        self.archives = {}
        self.providers = {}
        self.reused = set()

    def check_generation(self):
        if self.generation != self.ops.conflict_scans.generation:
            raise ConflictScanChanged('The index refreshed during inspection')

    def provider(self, origin):
        # Each path still needs its own native origins, resolution and disk check.
        if origin in self.providers:
            self.reused.add(origin)
        else:
            self.providers[origin] = self.ops._conflict_provider(origin)
        return self.providers[origin]

    def verify_providers(self):
        # Mod pages also compare two profile snapshots. Exact groups are small
        # and verify even one-off winners without reading the whole inventory.
        for origin in self.providers if self.exact else self.reused:
            try:
                current = self.ops._conflict_provider(origin)
            except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as error:
                raise ConflictScanChanged('The indexed provider became unavailable') from error
            if current != self.providers[origin]:
                raise ConflictScanChanged('The indexed provider changed during the conflict scan')

    def verify_members(self, reports):
        # Exact paths can span unrelated folders without mod_conflicts' tree
        # watches. Recheck the at-most-eight positive results before delivery.
        for report in reports:
            origin = report['current_winner']
            if origin is None:
                continue
            folder, _ = self.providers[origin]
            loose = report['winner_evidence'] == 'loose'
            path = Path(report['winning_physical_path']) if loose else folder / report['path']
            try:
                present = _check_conflict_provider_path(folder, path)
            except (OSError, ValueError) as error:
                raise ConflictScanChanged('The indexed file became unavailable') from error
            if present != (loose or report['winner_evidence'] == 'provider_only'):
                raise ConflictScanChanged('The loose file changed during inspection')


def _verify_priority_plugin_refresh(before, current, provider_keys=None):
    for old, new in zip(before, current, strict=True):
        if old['load_order'] != new['load_order']:
            raise RuntimeError('Derived plugin load order changed during the priority refresh')
        if (provider_keys is not None and old['active'] and old['origin'] != new['origin']
                and plugin_filename_key(old['name']) not in provider_keys):
            raise RuntimeError('Unexpected active plugin provider change during the priority refresh')
    active = [row for row in current if row['active']]
    old_active = [row for row in before if row['active']]
    headers = ('masters', 'master', 'light')
    if not provider_keys and not any(old[key] != new[key] for old, new in zip(old_active, active, strict=True)
                                     for key in headers):
        return
    # A priority move may select a same-named plugin from another provider.
    # Validate that new header against the preserved active order.
    order = [row['name'] for row in active]
    validate_plugin_state(active, order, dict.fromkeys(order, True), (), order)
    full_count = sum(not row['light'] for row in active)
    if full_count > SKYRIM_SE_FULL_PLUGIN_LIMIT and full_count > sum(not row['light'] for row in old_active):
        raise RuntimeError('The new plugin provider would exceed Skyrim SE’s full plugin limit')


class ProfileSelectionRefused(ValueError):
    """The Qt adapter proved it issued no selector command."""


class Operations:
    def __init__(self, organizer, mobase, data_path, refresh, select_profile=None, wait_until=None,
                 *, archive_wait_until=None, archive_prepare_rearm=None, wait_for_native_idle=None):
        self.o, self.m = organizer, mobase
        self.data = Path(data_path)
        self.refresh = refresh
        self.wait_for_native_idle = wait_for_native_idle
        self._priority_index_unverified = False
        self._pending_priority_plugins = None
        self.profile_selector = select_profile
        self._model_refresh_required = False
        self.refresh_authority = None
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
            'set_mod_active': lambda p, before, issued, resources: self._prepare_toggle(p, before, issued),
            'place_mod': lambda p, before, issued, resources: build_placement(self, p, before, issued),
            'rename_mod': lambda p, before, issued, resources: build_rename(self, p, before, issued, resources),
        })

    def is_active(self, name):
        return bool(self.o.modList().state(name) & self.m.ModState.ACTIVE)

    def check_game(self, before=None):
        identity = before['recovery_identity'] if before is not None else {}
        require_write_context(self.o, self.m, identity.get('game'))
        if 'unsupported_order' in identity:
            raise ValueError('Game context changed. Read snapshot again before making changes.')

    def check_write_policy(self):
        if self.write_policy_guard is not None:
            self.write_policy_guard()

    def refresh_profile(self, before, *, removal=False):
        # A separate native effect. Even refresh(False) can flush pending
        # saves. Never enumerate either model while structural edits settle.
        def verify_context():
            self.check_game(before)
            if (self.o.profileName() != before['profile'] or self.o.profilePath() != before['profile_path']
                    or self.o.modsPath() != before['paths']['mods']
                    or self.o.downloadsPath() != before['paths']['downloads']
                    or self.o.overwritePath() != before['paths']['overwrite']):
                raise RuntimeError('Profile or instance changed during refresh')
            if self.running:
                raise RuntimeError('A game or MO2 tool is running during refresh')

        def authorize():
            self.check_write_policy()
            if removal and not self.permanent_removal_enabled():
                # The native removal has already returned. This is not a
                # preflight refusal and must retain the original effect.
                raise RuntimeError('Permanent removal was disabled before refresh')
            verify_context()

        if self.refresh_authority is not None:
            raise RuntimeError('A bridge refresh is still in progress.')
        authorize()
        # The Qt adapter also checks after its immediate idle probe, with
        # no nested wait or queued policy callback before the native call.
        self.refresh_authority = authorize
        try:
            self.refresh()
        finally:
            self.refresh_authority = None
        verify_context()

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

    def _mod_row(self, ml, name, mod, include_version_notices=False, *, native_details=False, include_mod_flags=False):
        display, priority = ml.displayName(name), ml.priority(name)
        state = ml.state(name)
        row = {'name': name, 'display_name': display,
               'priority': priority, 'active': bool(state & self.m.ModState.ACTIVE),
               'separator': mod.isSeparator(), 'foreign': mod.isForeign(),
               'overwrite': mod.isOverwrite(), 'path': mod.absolutePath()}
        if native_details or include_mod_flags:
            flags = (self.m, state, row) if include_mod_flags else None
            row.update(agent_reads.mod_details(mod, flags=flags, native_details=native_details))
        else:
            row['version'] = mod.version().displayString()
        row['nexus_id'] = mod.nexusId()
        if include_version_notices:
            row['latest_known_version'] = mod.newestVersion().displayString()
        return row

    def snapshot(self, *, include_version_notices=True, require_all_mods=False, read_gaps=None, notice_mods=()):
        result = self._snapshot_state(include_version_notices, require_all_mods, read_gaps, notice_mods=notice_mods)
        result['revision'] = snapshot_revision(result)
        return result

    def _snapshot_state(self, include_version_notices, require_all_mods, read_gaps, *,
                        compare_mods=None, compare_plugins=None, notice_mods=()):
        # A second conflict observation can compare each mod immediately,
        # without another complete row list, JSON serialization and digest.
        mods = [] if compare_mods is None else compare_mods
        checked = 0
        ml = self.o.modList()
        for name in ml.allModsByProfilePriority():
            mod = ml.getMod(name)
            if mod is None:
                if require_all_mods:
                    raise ValueError('Inventory incomplete. A listed mod is unavailable. Restart the query after refresh.')
                if read_gaps is not None:
                    read_gaps['omitted_mod_count'] = read_gaps.get('omitted_mod_count', 0) + 1
                continue
            row = self._mod_row(ml, name, mod, include_version_notices or name in notice_mods)
            if compare_mods is None:
                mods.append(row)
            else:
                if checked >= len(mods) or row != mods[checked]:
                    raise ConflictScanChanged('The mod list changed during inspection')
                checked += 1
        if compare_mods is not None and checked != len(mods):
            raise ConflictScanChanged('A mod disappeared during inspection')
        plugins = self._plugin_rows(read_gaps=read_gaps, compare=compare_plugins)
        support = write_support(self.o, self.m)
        identity = {'bridge_data_path': str(self.data.resolve()), 'game': support['game']}
        # A FileTime or unknown-mode snapshot must not become a valid approval
        # after a mode change. Preserve the existing SE recovery format.
        if not support['supported']:
            identity['unsupported_order'] = support['load_order_mechanism']
        result = {'bridge_version': VERSION, 'mo2_version': self.o.appVersion().displayString(),
                  'profile': self.o.profileName(), 'profile_path': self.o.profilePath(),
                  'paths': {'mods': self.o.modsPath(), 'downloads': self.o.downloadsPath(),
                            'overwrite': self.o.overwritePath()}, 'mods': mods, 'plugins': plugins,
                  'running_applications': sorted(self.running),
                  'recovery_identity': identity}
        return result

    def _plugin_rows(self, *, diagnostics_only=False, read_gaps=None, compare=None):
        pl = self.o.pluginList()
        # A normal MO2 order has unique contiguous priorities, though native
        # enumeration need not be sorted. Check every field and every slot once.
        # Keep the original stable-sort comparison for noncanonical baselines.
        if compare is not None and all(type(row['priority']) is int and row['priority'] == i
                                       for i, row in enumerate(compare)):
            seen = bytearray(len(compare))
            for name in pl.pluginNames():
                row = self._plugin_row(pl, name, diagnostics_only=diagnostics_only, read_gaps=read_gaps)
                i = row['priority']
                if (type(i) is not int or not 0 <= i < len(seen) or seen[i] or row != compare[i]):
                    raise ConflictScanChanged('The plugin list changed during inspection')
                seen[i] = 1
            if 0 in seen:
                raise ConflictScanChanged('A plugin disappeared during inspection')
            return compare
        rows = [self._plugin_row(pl, name, diagnostics_only=diagnostics_only, read_gaps=read_gaps)
                for name in pl.pluginNames()]
        rows.sort(key=lambda item: item['priority'])
        return rows

    def _plugin_row(self, pl, name, *, diagnostics_only=False, read_gaps=None, native_details=False):
        state = pl.state(name)
        row = {'name': name, 'priority': pl.priority(name),
               'active': state == self.m.PluginState.ACTIVE,
               'masters': list(pl.masters(name))}
        if native_details:
            row.update(agent_reads.plugin_details(pl, name))
        suffix = name[-4:].lower()
        if suffix in ('.esm', '.esl') and not agent_reads.extension_confirmed(
                pl, name, suffix, row if native_details else None):
            row.update(header_unknown=True, light=None, master=None)
            if read_gaps is not None:
                read_gaps['unknown_header_count'] = read_gaps.get('unknown_header_count', 0) + 1
        elif not native_details:
            row['light'] = suffix == '.esl' or pl.isLightFlagged(name) or pl.hasLightExtension(name)
            if not diagnostics_only:
                row['master'] = suffix == '.esm' or pl.isMasterFlagged(name) or pl.hasMasterExtension(name)
        if not row['active'] and state != self.m.PluginState.INACTIVE:
            row['activation_unknown'] = True
            if read_gaps is not None:
                read_gaps['unknown_activation_count'] = read_gaps.get('unknown_activation_count', 0) + 1
        if not diagnostics_only:
            row.update(load_order=pl.loadOrder(name), origin=pl.origin(name))
        return row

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
            if self._model_refresh_required and action not in {
                    'status', 'api_capabilities', 'action_help', 'logs', 'backups',
                    'recovery_storage', 'search_recovery_history', 'downloads',
                    'nexus_files', 'nexus_find_archive', 'nexus_download_status'}:
                error = RuntimeError('MO2 models are unverified after a structural edit. '
                                     'Inspect the original job and restart MO2 before using the lists.')
                error.bridge_failure = {'reason': 'structural_refresh_unconfirmed'}
                raise error
            if self._priority_index_unverified and (action in _PRIORITY_INDEX_ACTIONS
                                                    or action == 'inventory' and p.get('kind') == 'plugins'):
                error = RuntimeError(_PRIORITY_INDEX_WARNING)
                error.bridge_failure = {'reason': 'priority_index_unverified'}
                raise error
            if mutating:
                if action == 'remove_mod':
                    self.check_removal_policy()
                if action not in _DOWNLOADS:
                    self.check_game()
                if action == 'write_config' and p.keys() & {'start_line', 'line_count', 'fragment', 'partial'}:
                    raise ValueError('Never submit a fragment to write_config. Read the full configuration first.')
                if action == 'remove_mod':
                    if p.get('acknowledge_shared_folder') is not True:
                        raise ValueError('Removing a mod affects every profile. Explicitly acknowledge_shared_folder=true.')
                    scope = p.get('expected_removal_scope')
                    if not isinstance(scope, str) or re.fullmatch(r'[0-9a-f]{64}', scope) is None:
                        raise ValueError('Read mod_profile_usage and supply its approved removal_scope.revision')
                # Never plan against a rebuilding index. An unrelated refresh
                # can also start while a worker or a deferred save is pending.
                if action in {'remove_mod', 'set_plugin_active', 'set_plugin_order', 'restore_order'}:
                    self._require_index_idle()
                # Download preflight needs the complete revision, not cached remote notices.
                if action in {'set_mod_active', 'set_mod_priority', 'place_mod', 'restore_order'}:
                    before = self.snapshot(require_all_mods=True)
                else:
                    before = (self.snapshot(include_version_notices=False)
                              if action in _DOWNLOADS else self.snapshot())
                if p.get('expected_profile') != before['profile'] or p.get('expected_revision') != before['revision']:
                    raise ValueError('Profile or state changed. Read snapshot again before making changes.')
                if self.running:
                    raise ValueError('Close the game or running MO2-launched tools before changing mods')
                if action in {'install_archive', 'update_archive'}:
                    # The profile snapshot omits some native names. Check the
                    # full inventory before reserving work or writing recovery.
                    p = {**p, 'name': available_mod_name(self, p.get('name'))}
                if action in _SAVED_PROFILE_WRITES or action in {
                        'resume_staged_update', 'restore_order', 'set_plugin_active', 'set_plugin_order'}:
                    require_lock_support(before)
                if action in _PRIORITY_STORAGE_WRITES:
                    self.disk_work.reserve(action)
                    disk_reserved = True
                    workers = self.disk_work.active_workers()
                    if any(workers.values()):
                        self._drain_disk_workers(before, workers)
                if action == 'write_config' and 'expected_sha256' in p:
                    # Reject an already stale edit before persisting a full recovery snapshot.
                    # Always read the current file again after backup and at publication.
                    check_config_hash(p, self.config_path(p))
                if action == 'unhide_file':
                    self._check_unhide_path(p['path'])
                if action in _DOWNLOADS:
                    def before_claim():
                        nonlocal phase, operation_entered
                        phase = 'operation'
                        operation_entered = True

                    return getattr(self, action)(p, None, before_claim=before_claim)
                if action == 'set_mod_active' and 'plan_token' not in p:
                    if self._matching_mod_activation(before, p):
                        return self.set_mod_active(p, None, approved=before, verify_only=True)
                    prepared = self._prepare_toggle(p, before, None, direct=True)
                elif action in self.mod_previews.builders:
                    if action == 'rename_mod':
                        preview_resources = ExitStack()
                    prepared = self.mod_previews.prepare_apply(action, p, before, resources=preview_resources)
                if action == 'set_plugin_active':
                    self._validate_plugin_activation_request(p, before)
                    locks = self._check_toggle_locks(before, p)
                    if any(row['name'] == p['plugin'] and row['active'] is p['active']
                           for row in before['plugins']):
                        return self._verify_plugin_noop(before, locks, plugin=p['plugin'], active=p['active'])
                elif action == 'set_plugin_order':
                    self._validate_plugin_order(p['plugins'], before)
                    if p['plugins'] == [row['name'] for row in before['plugins']]:
                        return self._verify_plugin_noop(before, {}, requested=p['plugins'],
                                                        actual=list(p['plugins']), exact_match=True)
                elif action in _SAVED_PROFILE_WRITES or action in {'restore_order', 'resume_staged_update'}:
                    require_known_activations(before['plugins'])
                elif action == 'select_profile':
                    p = {**p, '_target': self._validate_profile_selection(p['profile'])}
                if action in {'select_profile', 'hide_file', 'unhide_file'}:
                    # Capture these before backup, never accept an observation
                    # from the request. Recheck both sides after pumping Qt.
                    p = {**p, '_source': self._refresh_lists(before['profile_path'])}
                if action == 'restore_order':
                    # Reject impossible orders before creating any recovery
                    # files. The full planner revalidates the same checkpoint
                    # after the native save wait and before the first setter.
                    try:
                        checkpoint = read_order_backup(self.get_backup(p['backup_id']))
                        check_restore_reachability(checkpoint, before)
                    except Exception as error:
                        error.recovery_details = {'stage': 'restore-preflight', 'completed_steps': [],
                                                  'changes_may_have_occurred': False,
                                                  'automatic_rollback_attempted': False}
                        raise
                if prepared is None:
                    self._check_plugin_write(action, p, before, checkpoint if action == 'restore_order' else None)
                if action == 'set_mod_priority':
                    self._require_index_idle()
                    if (not self._priority_index_unverified and type(p.get('priority')) is int
                            and any(row['name'] == p.get('mod') and row['priority'] == p['priority']
                                    for row in before['mods'])):
                        return self.set_mod_priority(p, None, approved=before, verify_only=True)
                if action in {'install_archive', 'update_archive'}:
                    preflight_archive(self, p, before['paths']['downloads'], update=action == 'update_archive')
                if action in _SAVED_PROFILE_WRITES:
                    saved_profile, check_saved_profile = self._prepare_managed_profile_write(before)
                self.check_game(before)
                if prepared is None or not prepared.summary['no_op']:
                    phase = 'backup'
                    root = self.data / 'backups'
                    if root.is_symlink() or (hasattr(root, 'is_junction') and root.is_junction()):
                        raise ValueError('Linked recovery backup directory refused')
                    backup = contained_path(root, time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
                    backup_snapshot = snapshot_for_backup(before)
                    encoded = encode_backup_snapshot(backup_snapshot)
                    backup.mkdir(parents=True)
                    backup_created = True
                    atomic_write(backup / 'before.json', encoded)
                    del encoded
                    backup_revision = backup_snapshot['revision']
                    if self.link_job_backup is not None:
                        self.link_job_backup(backup)
                    if saved_profile is not None:
                        keep_profile_files(backup / 'saved-profile', saved_profile, file_limit=MAX_PROFILE_LIST_BYTES)
            phase = 'operation'
            operation_entered = True
            if mutating:
                # A write can change file origins without changing the saved revision.
                self.conflict_scans.invalidate()
            if prepared is not None:
                result = prepared.apply(backup)
            elif action == 'restore_order':
                result = self.restore_order(checkpoint, backup, current=before)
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
            if failure['changes_may_have_occurred'] and self._model_refresh_required:
                failure['model_refresh_required'] = True
                failure['next_step'] = ('Inspect the original job. Restart MO2 and verify affected '
                                        'folders and saved lists before any further changes.')
            elif failure['changes_may_have_occurred']:
                try:
                    observed = self.snapshot(include_version_notices=False)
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

    def _check_plugin_write(self, action, params, before, checkpoint):
        # MO2 rereads plugins.txt during a directory rebuild, even for
        # operations that never explicitly touch the plugin setter.
        if action == 'restore_config' or (action == 'write_config' and (
                params.get('scope') == 'profile' or params.get('expected_sha256') is not None)):
            return
        if action == 'set_mod_priority' and not self._priority_index_unverified:
            target = next((row for row in before['mods'] if row['name'] == params.get('mod')), None)
            priority = params.get('priority')
            if target and type(priority) is int and not priority_move_changes_precedence(
                    before['mods'], target, priority):
                return
        rows = before['plugins']
        deactivating = None
        if action == 'set_plugin_active':
            name = params['plugin']
            if not params['active']:
                deactivating = name
            require_safe_plugin_names(self.o, {r['name']: params['active'] if r['name'] == name else r['active']
                                               for r in rows})
        else:
            require_safe_plugin_names(self.o, rows)
        if checkpoint is not None:
            require_safe_plugin_names(self.o, checkpoint['plugins'])
        if action in _SAVED_PROFILE_WRITES or action in {
                'set_plugin_active', 'set_plugin_order', 'restore_order', 'resume_staged_update'}:
            # Reuse the snapshot. PluginPersistence still checks the native
            # model immediately before any actual save.
            primary = set(map(plugin_filename_key, self.o.managedGame().primaryPlugins()))
            # Only defer the decision for a possible disabled, plugin-free
            # ZIP. _install proves its actual layout before the native call.
            disabled_zip = (action in {'install_archive', 'update_archive'}
                            and not params.get('active') and not params.get('activate_update')
                            and 'priority' not in params and isinstance(params.get('archive'), str)
                            and Path(params['archive']).is_absolute() and params['archive'].lower().endswith('.zip'))
            if not has_save_anchor(rows, primary) and not disabled_zip:
                error = RuntimeError('No ordinary ESP available for a safe MO2 save signal; no plugin changes made')
                error.bridge_failure = {'reason': 'no_plugin_save_signal'}
                raise error
        # A previous reload may already have lost an activation. Compare the
        # saved marker separately. Routine writes also verify both files in
        # full before the setter, so keep ordinary ASCII profiles on that path.
        if action in {'select_profile', 'hide_file', 'unhide_file'}:
            return  # Both profiles were checked in _refresh_lists.
        if action in {'create_separator', 'remove_empty_separator', 'write_config'} or any(
                not row['name'].isascii() for row in rows):
            data = self._read_routine_profile_files(before, ('plugins.txt',))['plugins.txt']
            require_safe_saved_names(self.o, data, deactivating=deactivating)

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
        current = self.snapshot(include_version_notices=False)
        if (current['profile'], current['revision']) != (before['profile'], before['revision']):
            raise ValueError('Profile or state changed while waiting for storage. Read snapshot again before making changes.')

    def status(self, p, b):
        if p.keys() - {'include_launch_details', 'include_game_details'} or any(type(v) is not bool for v in p.values()):
            raise ValueError('Status flags include_launch_details and include_game_details must be boolean')
        result = {'bridge_version': VERSION, 'profile': self.o.profileName(),
                  'disk_work': self.disk_work.describe()}
        support = write_support(self.o, self.m)
        if not support['supported']:
            result['game_write_blocker'] = support['reason']
        if p.get('include_game_details'):
            result['game_details'] = agent_reads.game_details(self, support)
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
        if self._model_refresh_required:
            blockers.append('structural_refresh_unconfirmed')
        removal_blockers = list(blockers)
        if not support['supported']:
            removal_blockers.append('game_write_blocked')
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
        return report_profiles(self, p)

    def _refresh_lists(self, folder):
        # A newly created profile need not have both plugin files yet.
        folder = Path(folder)
        directory = _safe_stat(folder, directory=True)
        names = ['modlist.txt']
        for name in ('plugins.txt', 'loadorder.txt'):
            try:
                (folder / name).lstat()
            except FileNotFoundError:
                continue
            names.append(name)
        files = read_profile_files(folder, names, file_limit=MAX_PROFILE_LIST_BYTES)
        if 'plugins.txt' in files:
            require_safe_saved_names(self.o, files['plugins.txt'])
        # A name missing from the system-encoded list may still be present
        # in the UTF-8 order. Do not infer activation from loadorder.txt.
        order = files.get('loadorder.txt', b'')
        if not order.isascii():
            require_safe_plugin_names(self.o, {name: False for name in plugin_file_lines(order, 'loadorder.txt')})
        return folder, (directory.st_dev, directory.st_ino), files

    def _verify_refresh_lists(self, snapshot, files):
        self._verify_saved_mod_baseline(snapshot, snapshot['mods'], files, allow_single_list=True)

    def _prepare_passive_reload(self, before):
        # Even operations that never touch a plugin setter can reload a
        # stale plugins.txt. Prove the saved choices against the live model.
        self._require_index_idle()
        self._require_routine_profile(before)
        require_safe_plugin_names(self.o, before['plugins'])
        source = self._refresh_lists(before['profile_path'])
        if 'plugins.txt' not in source[2]:
            raise ValueError('Missing plugins.txt before MO2 refresh')
        self._verify_refresh_lists(before, source[2])
        locks = verified_locks(self, before)
        if locks and locks.saved != locks.keys():
            raise ValueError('Wait for MO2 to save pending plugin locks before refreshing')
        return source, locks

    def _check_passive_reload(self, before, proof, *, completed=None):
        source, locks = proof
        self._require_routine_profile(before)
        if completed is None:
            current = self.snapshot(include_version_notices=False, require_all_mods=True)
            if current['revision'] != before['revision']:
                raise ValueError('MO2 state changed before refresh')
        elif completed['plugins'] != before['plugins']:
            raise RuntimeError('Plugin state, order, index or provider changed during refresh')
        verify_retained_locks(self, locks)
        observed = self._refresh_lists(before['profile_path'])
        if observed != source or (completed is not None and completed['revision'] != before['revision']):
            if completed is None or observed[:2] != source[:2] or source[2].keys() - observed[2].keys():
                raise RuntimeError('Saved profile changed before or during refresh')
            # Only a separator row or an equivalent native rewrite may differ.
            self._verify_refresh_lists(completed, observed[2])
        self._require_routine_profile(before)
        self._require_index_idle()

    def _refresh_source(self, params):
        before = self._routine_write_snapshot(params)
        self._require_routine_profile(before)
        saved = params.get('_source') or self._refresh_lists(before['profile_path'])
        self._verify_refresh_lists(before, saved[2])
        if self.wait_for_native_idle is not None:
            self.wait_for_native_idle()
        elif callable(getattr(self.o, 'onNextRefresh', None)):
            raise RuntimeError('MO2 refresh verification is unavailable')
        return before, saved

    @contextmanager
    def _refresh_preflight(self):
        # A previous refresh can finish after we created the recovery record.
        # Distinguish refusals here from an uncertain post-mutation refresh.
        try:
            self.check_write_policy()
            yield
        except Exception as error:
            error.bridge_failure = {**getattr(error, 'bridge_failure', {}), 'phase': 'preflight',
                                    'changes_may_have_occurred': False}
            raise

    def _recheck_refresh_source(self, before, saved):
        self._require_routine_profile(before)
        if self.snapshot(include_version_notices=False, require_all_mods=True)['revision'] != before['revision']:
            raise RuntimeError('MO2 state changed during refresh verification')
        self.check_write_policy()
        if self._refresh_lists(before['profile_path']) != saved:
            raise RuntimeError('Saved profile changed during refresh verification')
        self._require_routine_profile(before)

    def _validate_profile_selection(self, profile):
        available = self.profile_selector is not None
        root = Path(self.o.profilePath()).parent
        found = available and isinstance(profile, str) and any(x.name == profile for x in root.iterdir())
        if found:
            folder = root / safe_existing_name(profile)
            _safe_stat(folder, directory=True)
            found = (folder / 'modlist.txt').is_file()
        if not found:
            error = ValueError('Unknown profile or profile selection unavailable')
            error.bridge_failure = {'reason': 'unknown_profile' if available else 'profile_selection_unavailable'}
            raise error
        return self._refresh_lists(folder)

    def select_profile(self, p, b):
        with self._refresh_preflight():
            profile = p['profile']
            target = p.get('_target') or self._validate_profile_selection(profile)
            before, saved = self._refresh_source(p)
            self._recheck_refresh_source(before, saved)
            if self._validate_profile_selection(profile) != target:
                raise RuntimeError('Target profile changed before selection')
            self._require_routine_profile(before)
            self.check_game(before)
        prior_uncertainty = self._priority_index_unverified
        self._priority_index_unverified = True
        try:
            self.profile_selector(profile)
        except ProfileSelectionRefused as error:
            # Only a pre-setter refusal from our adapter establishes no effect.
            # A setter exception, including ValueError, keeps the quarantine.
            self._priority_index_unverified = prior_uncertainty
            error.bridge_failure = {'phase': 'preflight', 'changes_may_have_occurred': False}
            raise
        # MainWindow::activateSelectedProfile calls setCurrentProfile and
        # refresh itself. Wait for its rebuild instead of requesting a second.
        if self.wait_for_native_idle is not None:
            self.wait_for_native_idle()
        current = self.snapshot(include_version_notices=False, require_all_mods=True)
        if (current['profile'] != profile or Path(current['profile_path']) != target[0]
                or current['paths'] != before['paths'] or current['recovery_identity'] != before['recovery_identity']):
            raise RuntimeError('MO2 did not switch profiles in the expected instance')
        changed = self._refresh_lists(current['profile_path'])
        if changed[:2] != target[:2] or target[2].keys() - changed[2].keys():
            raise RuntimeError('Target profile directory or saved lists changed during selection')
        # Compare with the ORIGINAL saved choices as well. A stale native
        # model written over the target must not become its own proof.
        self._verify_refresh_lists(current, target[2])
        if changed != target:
            self._verify_refresh_lists(current, changed[2])
        self._recheck_refresh_source(current, changed)
        self._priority_index_unverified = False
        return {'profile': profile}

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
            gaps.pop('unknown_header_count', None)
            gaps.update(priority_index_unverified=True, message=_PRIORITY_INDEX_WARNING)
        if gaps:
            snapshot.update(incomplete=True, **gaps)
        return snapshot

    def downloads(self, p, b):
        if p.keys() - {'name'}:
            return agent_reads.download_page(self, p)
        name = safe_existing_name(p['name']) if 'name' in p else None
        root = Path(self.o.downloadsPath())
        if os.name == 'nt' and name is not None and Path(name).suffix.lower() in INSTALLABLE_ARCHIVE_EXTENSIONS:
            result = agent_reads.exact_download(root, name)
            if result is not None:
                return result
        files = []
        with os.scandir(root) as entries:
            for entry in entries:
                if name is not None and entry.name != name:
                    continue
                leaf = Path(entry.name)
                if leaf.suffix.lower() not in INSTALLABLE_ARCHIVE_EXTENSIONS:
                    continue
                try:
                    info = entry.stat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    files.append((root / leaf, info.st_size))
                    if name is not None:
                        break  # Only the exact case-sensitive directory entry can match.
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
            current = self.snapshot(include_version_notices=False)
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
        grouped = 'paths' in p
        if grouped:
            paths = p['paths']
            if p.keys() != {'paths'} or not isinstance(paths, list) or not 1 <= len(paths) <= 8:
                raise ValueError('Use paths alone with 1 to 8 distinct relative Data paths')
        else:
            paths = [p.get('path')]
        paths = ['/'.join(relative_path_parts(path, existing=True)) for path in paths]
        if grouped and len(set(map(windows_name_key, paths))) != len(paths):
            raise ValueError('Use distinct relative Data paths')

        # Dispatch refuses uncertain indexes. The internal hide/unhide verifier
        # deliberately holds its existing latch until both provider checks pass.
        verifying_visibility = not grouped and self._priority_index_unverified
        page = _ConflictPage(self, exact=True)
        reports = []
        try:
            self._conflict_idle()
            context = self._conflict_context()
            for relative in paths:
                page.check_generation()
                report = None
                try:
                    report = self._file_conflict(relative)
                    page.check_generation()
                    self._check_conflict_winner(report, page)
                except ConflictScanChanged:
                    raise
                except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
                    if not grouped:
                        raise
                    if report is None:
                        report = self._unknown_conflict(relative)
                    report['reason'] = 'MO2 could not report current providers'
                reports.append(report)
            page.check_generation()
            # A single positive can expire in the same callbacks as a group.
            page.verify_providers()
            self._conflict_idle()
            if (context != self._conflict_context() or self._model_refresh_required
                    or self._priority_index_unverified != verifying_visibility):
                raise ConflictScanChanged('The profile or provider roots changed')
            page.verify_members(reports)
            page.check_generation()
            return {'conflicts': reports} if grouped else reports[0]
        except ConflictScanChanged:
            if grouped:
                reason = 'MO2 refreshed or the provider context changed. Repeat the group when idle.'
                return {'status': 'restart_required', 'reason': 'conflict_scan_changed',
                        'conflicts': [self._unknown_conflict(path, reason) for path in paths],
                        'next_read_only_check': {'action': 'file_conflict', 'params': {'paths': paths}}}
            return self._unknown_conflict(paths[0], 'MO2 refreshed or the provider context changed. Repeat the lookup when idle.')

    def _conflict_context(self):
        return self.o.profileName(), self.o.profilePath(), self._conflict_roots()

    @staticmethod
    def _unknown_conflict(relative, reason=None):
        return {'path': relative, 'origins_in_priority_order': [], 'current_winner': None,
                'winning_physical_path': None, 'winner_evidence': 'unknown', 'reason': reason}

    def _file_conflict(self, relative):
        origins = self.o.getFileOrigins(relative)
        if isinstance(origins, (str, bytes)) or origins is None:
            raise ValueError('MO2 reported an invalid file origin list')
        origins = list(origins)
        if any(not isinstance(origin, str) or not origin.strip() for origin in origins):
            raise ValueError('MO2 reported an invalid file origin')
        return {'path': relative, 'origins_in_priority_order': origins,
                'winning_physical_path': None, 'current_winner': None, 'winner_evidence': 'unknown',
                'scope': 'MO2 file index. First origin is primary, alternatives are not ranked. Excludes plugin records.'}

    def _conflict_provider(self, origin):
        provider = self.o.modList().getMod(origin)
        key = windows_name_key(origin)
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

    def _check_conflict_winner(self, report, page, *, checked_root=None):
        """MO2 derives origins and path from one index. Check loose files separately."""
        relative = report['path']
        origins = report['origins_in_priority_order']
        resolved = self.o.resolvePath(relative)
        page.check_generation()
        if not origins:
            if resolved != '':
                report['reason'] = 'MO2 reported a resolved path without an indexed origin'
            else:
                report['winner_evidence'] = 'not_indexed'
            return
        if not isinstance(resolved, str) or not Path(resolved).is_absolute():
            report['reason'] = _CONFLICT_WINNER_MISMATCH
            return
        origin = origins[0]
        folder, reason = page.provider(origin)
        if reason is not None:
            report['reason'] = reason
            return
        path = Path(resolved)
        if '..' in path.parts or windows_name_key(str(path)) != windows_name_key(str(folder / relative)):
            report['reason'] = _CONFLICT_WINNER_MISMATCH
            return
        try:
            loose = _check_conflict_provider_path(folder, path, checked_root=checked_root)
        except (OSError, ValueError):
            report['reason'] = _UNVERIFIED_CONFLICT_PATH
            return
        archive = None
        if (callable(getattr(self.o, 'findFileInfos', None)) and not self.running
                and self.disk_work.read_available()):
            if page.exact:
                self._conflict_idle()
            page.check_generation()
            archive = _indexed_archive(self.o, page.archives, relative, path, origins)
            page.check_generation()
        if archive and loose:
            report.update(archive=archive, reason='MO2 indexes an archive but a loose file now exists. '
                          'Recheck after MO2 refreshes.')
        elif loose:
            report.update(current_winner=origin, winning_physical_path=resolved, winner_evidence='loose')
            if archive is None:
                # The provider can still be established, but not the source type.
                report['winner_evidence'] = 'provider_only'
                report['winning_physical_path'] = None
        elif archive:
            report.update(current_winner=origin, winner_evidence='indexed_archive', archive=archive)
        else:
            report['reason'] = 'Loose file missing and indexed archive membership unconfirmed'

    def _conflict_roots(self):
        game = self.o.managedGame()
        roots = (Path(self.o.modsPath()), Path(self.o.overwritePath()))
        if hasattr(game, 'dataDirectory'):
            try:
                return (*roots, Path(game.dataDirectory().absolutePath()))
            except (OSError, RuntimeError, TypeError, AttributeError):
                return (*roots, None)
        return roots

    def _conflict_idle(self):
        if self.wait_for_native_idle is not None:
            try:
                self.wait_for_native_idle(wait=False)
            except RuntimeError as error:
                self.conflict_scans.invalidate()
                raise ConflictScanChanged('The MO2 index is refreshing') from error

    def mod_conflicts(self, p, b):
        name = p['mod']
        summary = p.get('summary', False)
        if type(summary) is not bool:
            raise ValueError('summary must be a boolean')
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
        name_key = windows_name_key(name)
        scan = None
        try:
            page = _ConflictPage(self)
            self._conflict_idle()
            page.check_generation()
            gaps = {}
            state = self._snapshot_state(False, False, gaps)
            # A new one-page result never exports a continuation. Both live
            # observations are still required, even when no digest is needed.
            revision = snapshot_revision(state) if cursor or token is not None else None
            roots = self._conflict_roots()
            scan = self.conflict_scans.get(name_key, root, revision, cursor, token, roots=roots)
            page.check_generation()
            paths, next_offset = scan.page(cursor, maximum)
            # Share the common prefix only inside a single watched page. Check
            # every component below Mods, including both mods and both leaves.
            storage = roots[0]
            watch = next((w for r, _, w in scan.rivals if r == storage), None)
            checked_root = None
            files = agent_reads.ConflictSummary() if summary else []
            uninspected = list(scan.warnings)
            for relative in paths:
                page.check_generation()
                if checked_root is not None:
                    try:
                        if not watch.current() or storage.resolve(strict=True) != storage:
                            raise ConflictScanChanged('The shared mod folder changed during inspection')
                    except (OSError, RuntimeError) as error:
                        raise ConflictScanChanged('Cannot confirm the shared mod folder') from error
                try:
                    path = root.joinpath(*relative_path_parts(relative, existing=True))
                    if not _check_conflict_provider_path(root, path, checked_root=checked_root):
                        raise ValueError('The inspected entry is no longer a regular file')
                    if watch is not None and root.parent == storage:
                        checked_root = storage
                except (OSError, ValueError):
                    uninspected.append({'path': relative, 'reason': 'File path is unsafe or unavailable'})
                    continue
                try:
                    report = self._mod_file_overlap(relative, name_key, active, foreign, page, checked_root)
                except ConflictScanChanged:
                    raise
                except (OSError, ValueError, RuntimeError):
                    uninspected.append({'path': relative, 'reason': 'MO2 could not report current providers'})
                    continue
                if report is not None:
                    files.append(report)
            if checked_root is not None:
                try:
                    _check_conflict_provider_path(storage, storage)
                except (OSError, ValueError) as error:
                    raise ConflictScanChanged('The shared mod folder became unsafe') from error
            final_gaps = {}
            final = self._snapshot_state(False, False, final_gaps, compare_mods=state['mods'],
                                         compare_plugins=state['plugins'])
            if final != state or final_gaps != gaps:
                raise ConflictScanChanged('The profile changed during inspection')
            page.verify_providers()
            self._conflict_idle()
            if roots != self._conflict_roots():
                raise ConflictScanChanged('A provider root changed during inspection')
            if gaps:
                scan.continuable = False
            if revision is None and next_offset is not None and scan.continuable and scan.watch is not None:
                scan.scope = revision = snapshot_revision(state)
            token = self.conflict_scans.finish(scan, revision, next_offset)
        except ConflictScanChanged:
            if scan is not None:
                self.conflict_scans.discard(scan)
            restart = {'mod': name, 'max_files': maximum}
            if summary:
                restart['summary'] = True
            return {'mod': name, 'status': 'restart_required', 'reason': 'conflict_scan_changed',
                    'message': 'The earlier conflict scan no longer matches the current files or profile. Restart at offset 0.',
                    'next_read_only_check': {'action': 'mod_conflicts', 'params': restart}}
        except BaseException:
            if scan is not None:
                self.conflict_scans.discard(scan)
            raise
        result = {'mod': name, 'mod_active': active, 'uninspected': uninspected,
                  'scanned': len(paths), 'next_offset': next_offset,
                  'scope': "Loose files in the inspected mod checked against MO2's current virtual file origins, "
                           'which may include archives'}
        if summary:
            result['summary'] = files.report()
            result['offset'] = cursor
        else:
            result['conflicts'] = files
        if gaps:
            result['profile_gaps'] = gaps
        if scan.warnings_truncated:
            result['uninspected_truncated'] = True
        if scan.entry_limit_reached:
            result.update(status='scan_limit_reached', reason='conflict_scan_entry_limit',
                          entry_limit=scan.walked_entries - 1,
                          message='Partial results. The mod tree exceeded the entry limit including folders. '
                                  'Use file_conflict for known paths. No continuation is available.')
        elif next_offset is not None:
            params = {'mod': name, 'max_files': maximum, 'offset': next_offset}
            if summary:
                params['summary'] = True
            if token is not None:
                result['scan_id'] = params['scan_id'] = token
            else:
                result.update(continuation='stateless_offset',
                              message='Complete change notifications are unavailable. '
                                      'The next page rescans from the beginning and may reflect a changed tree.')
            result['next_read_only_check'] = {
                'action': 'mod_conflicts', 'params': params,
            }
        return result

    def _mod_file_overlap(self, relative, name_key, active, foreign, page, checked_root):
        report = self._file_conflict(relative)
        page.check_generation()
        origins = report['origins_in_priority_order']
        providers = {}
        for origin in origins:
            providers.setdefault(windows_name_key(origin), origin)
        in_origins = name_key in providers
        # Foreign entries can share a physical root with the rest of game Data.
        if foreign and not in_origins:
            return None
        self._check_conflict_winner(report, page, checked_root=checked_root)
        inconsistent_winner = 'reason' in report
        if not origins and not active and not inconsistent_winner:
            return None
        other_providers = [origin for key, origin in providers.items() if key != name_key]
        if not other_providers and active == in_origins and not inconsistent_winner:
            return None
        winner = report['current_winner']
        if inconsistent_winner:
            relationship = 'unknown'
        elif active != in_origins:
            relationship = 'unknown'
            report['reason'] = ('Mod activation and current MO2 origins disagree' if origins
                                else 'Active loose file is absent from the MO2 index. It may be filtered.')
        elif not active:
            relationship = 'inactive_overlap'
        else:
            relationship = 'wins' if windows_name_key(winner) == name_key else 'loses'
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
            return profile_configuration_path(self.o, p.get('path'))
        if scope == 'overwrite':
            return contained_path(self.o.overwritePath(), p['path'], text_only=True)
        raise ValueError('Unknown configuration scope')

    def read_config(self, p, b):
        return read_configuration(self.config_path, p)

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

    def _require_index_idle(self):
        if self.wait_for_native_idle is not None:
            self.wait_for_native_idle(wait=False)
        elif callable(getattr(self.o, 'onNextRefresh', None)):
            raise RuntimeError('MO2 refresh verification is unavailable')

    def _priority_boundary(self, before, locks, *, transition=None):
        self._require_routine_profile(before)
        self.check_write_policy()
        verify_retained_locks(self, locks, transition=transition)
        self._require_index_idle()
        self._require_routine_profile(before)
        self.check_game(before)

    def _priority_handoff(self, before, files, locks):
        # No waiting while the lists are pinned. Release them before MO2 writes.
        self._require_index_idle()
        self._require_routine_profile(before)
        with ExitStack() as pins:
            self._require_routine_profile_files(before, files, pins=pins)
            self._priority_boundary(before, locks)

    def move_mod(self, name, priority, *, before_setter):
        self.mod(name, writable=True)
        ml = self.o.modList()
        maximum = len(ml.allModsByProfilePriority()) - 1  # backups/Overwrite are automatic
        if type(priority) is not int or not 0 <= priority <= maximum:
            raise ValueError('Priority must be an integer within the movable list')
        before_setter()
        self.check_game()
        accepted = ml.setPriority(name, priority)
        actual = ml.priority(name)
        if not accepted and actual != priority:
            raise RuntimeError('MO2 rejected this mod priority')
        return actual

    def set_mod_priority(self, p, b, *, approved=None, verify_only=False):
        persistence = self._change_modlist_entry(p, b, setting='priority', approved=approved, verify_only=verify_only)
        return {'name': p['mod'], 'priority': p['priority'], **persistence}

    def _prepare_toggle(self, params, before, issued, *, direct=False):
        if not direct and set(params) != {'mod', 'active'}:
            raise ValueError('A toggle preview requires mod and active')
        name, requested = params.get('mod'), params.get('active')
        if not isinstance(name, str) or not name:
            raise ValueError('Specify an exact mod name')
        if self.wait_for_native_idle is not None:
            self.wait_for_native_idle(wait=False)
        mod = self.mod(name, writable=True)
        if mod.isSeparator() or mod.name() != name or type(requested) is not bool:
            raise ValueError('Specify a regular mod and a boolean active value')
        unchanged = self._matching_mod_activation(before, params)
        if not unchanged:
            self._check_plugin_write('set_mod_active', params, before, None)
        files = None
        if not direct:
            files = self._read_routine_profile_files(before, PROFILE_FILES)
            self._verify_saved_mod_baseline(before, ordered_mods(before), files)
        plan = None if unchanged else plan_toggle(self, before, name, requested, saved=files)
        summary = (plan.summary if plan else
                   {'mod': name, 'active': requested, 'no_op': True, 'affected_count': 0, 'omitted': 0})
        evidence = {'files': profile_file_hashes(files) if files else None, 'toggle': plan.evidence if plan else None}

        def apply(backup):
            return self.set_mod_active(params, backup, approved=before, verify_only=unchanged,
                                       reviewed=plan, preview_files=files, issued=issued)

        return ModChangePlan(summary, evidence, apply)

    def set_mod_active(self, p, b, **proof):
        persistence = self._change_modlist_entry(p, b, setting='active', **proof)
        return {'mod': p['mod'], 'active': p['active'], **persistence}

    @staticmethod
    def _matching_mod_activation(before, params):
        return type(params.get('active')) is bool and any(
            row['name'] == params.get('mod') and row['active'] is params['active']
            and not (row['separator'] or row['foreign'] or row['overwrite']) for row in before['mods'])

    def _routine_write_snapshot(self, params):
        before = self.snapshot(include_version_notices=False, require_all_mods=True)
        if (params.get('expected_profile', before['profile']) != before['profile']
                or params.get('expected_revision', before['revision']) != before['revision']):
            raise ValueError('MO2 state changed before the profile-list operation')
        return before

    def _require_routine_profile(self, before):
        if (self.o.profileName(), self.o.profilePath()) != (before['profile'], before['profile_path']):
            raise RuntimeError('Profile changed during saved-list verification')
        if self.running:
            # A stopped bridge is also represented in the launch guard. Give
            # callers the actionable connection error when both checks fail.
            self.check_write_policy()
            raise RuntimeError('A game or MO2-launched tool is running')

    def _read_routine_profile_files(self, before, names, *, pins=None):
        return read_profile_files(before['profile_path'], names,
                                  [len(names) * MAX_PROFILE_LIST_BYTES], file_limit=MAX_PROFILE_LIST_BYTES,
                                  organizer=self.o, pins=pins)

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

    def _require_routine_profile_files(self, before, saved, *, check_revision=True, check_locks=None, pins=None):
        self._require_routine_profile(before)
        if check_revision:
            revision = require_same_context(self, before, include_version_notices=False)['revision']
            if revision != before['revision']:
                raise ValueError('MO2 state changed before the native profile-list change')
        self.check_write_policy()
        if check_locks is not None:
            check_locks()
        observed = self._read_routine_profile_files(before, saved, pins=pins)
        self._require_routine_profile(before)
        changed = [name for name, data in saved.items() if observed[name] != data]
        if changed:
            raise RuntimeError('Saved MO2 profile files changed before the native write: ' + ', '.join(changed))

    def _verify_saved_mod_baseline(self, before, mods, files, *, allow_single_list=False, unavailable=None):
        aliases = []
        comparable = comparison_mods(self, mods, aliases, saved_modlist=files['modlist.txt'])
        matches, reason = ModListPersistence.saved_matches(files['modlist.txt'], comparable)
        if not matches:
            raise ValueError(reason)
        if 'plugins.txt' in files or 'loadorder.txt' in files:
            inactive = check_saved_plugins(self.o, files, before['plugins'], allow_inactive_unavailable=True,
                                           allow_single_list=allow_single_list)
            if unavailable is not None:
                unavailable.update(inactive)
        return comparable, aliases

    def _prepare_managed_profile_write(self, before):
        def verify(files):
            return self._verify_saved_mod_baseline(before, before['mods'], files)

        try:
            saved, _ = self._prepare_routine_profile_files(before, None, PROFILE_FILES, verify)
        except (OSError, ValueError, RuntimeError) as error:
            self._saved_profile_preflight_failure(error, 'saved_profile_baseline_unverified')
            raise

        def check(*, before_read=None):
            in_handoff = False

            def handoff():
                nonlocal in_handoff
                in_handoff = True
                before_read()
                in_handoff = False

            try:
                if before_read is None:
                    self._require_routine_profile_files(before, saved)
                else:
                    self._require_routine_profile_files(before, saved, check_locks=handoff)
            except (OSError, ValueError, RuntimeError) as error:
                if not in_handoff:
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

    def _refresh_priority_index(self, before, check_live, read_verified_saved, locks, *,
                                mark_refresh_started=None, check_providers=None):
        # A rebuild in flight may consume MO2's next refresh notification.
        # Keep conflict evidence unavailable until the fresh rebuild and its
        # verification have both finished.
        self._priority_index_unverified = True
        if self.wait_for_native_idle is not None:
            self.wait_for_native_idle()
        check_live()
        with ExitStack() as pins:
            expected_saved = read_verified_saved(pins)
            self._priority_boundary(before, locks)
        if mark_refresh_started is not None:
            mark_refresh_started()
        self.refresh_profile(before)
        self._require_index_idle()
        self._require_routine_profile(before)
        with ExitStack() as pins:
            try:
                current_saved = read_verified_saved(pins)
            except (OSError, RuntimeError, ValueError) as error:
                raise RuntimeError('Saved profile changed during the priority refresh: ' + str(error)) from error
            if current_saved != expected_saved:
                raise RuntimeError('Saved profile changed during the priority refresh')
            # Read back lock intent after the last file sample. Keep the saved
            # generation pinned until native state and providers also agree.
            self._priority_boundary(before, locks)
            refreshed = check_live()
            provider_keys = check_providers(refreshed, pins) if check_providers is not None else None
            _verify_priority_plugin_refresh(before['plugins'], refreshed['plugins'], provider_keys)
            self._require_index_idle()
            self._require_routine_profile(before)
        self._priority_index_unverified = False

    def _change_modlist_entry(self, p, backup, *, setting, verify_only=False, approved=None,
                              reviewed=None, preview_files=None, issued=None):
        stage = 'preflight'
        attempted = False
        try:
            name, requested = p['mod'], p[setting]
            mod = self.mod(name, writable=True)
            before = approved or self._routine_write_snapshot(p)
            self.check_game(before)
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
                if mod.name() != name or target[setting] != requested or type(target[setting]) is not type(requested):
                    raise ValueError('Mod state changed before verification; inspect the current profile')
                self.check_write_policy()

            persistence = ModListPersistence(self.o, self.wait_until)
            stage = 'verify-saved-baseline'

            refresh_priority = False
            provider_plan = None
            if setting == 'priority':
                pending = self._pending_priority_plugins
                if pending and (name != pending[0] or target['priority'] != requested or not target['active']):
                    raise RuntimeError('Verify the moved mod at its current priority before further moves')
                refresh_priority = (self._priority_index_unverified
                                    or priority_move_changes_precedence(mods, target, requested))
            # Native refresh can update the plugin model and saved lists too.
            names = PROFILE_FILES if setting == 'active' or refresh_priority else ('modlist.txt',)
            unavailable = set()

            def verify_before(saved):
                return self._verify_saved_mod_baseline(before, mods, saved, unavailable=unavailable)

            if preview_files is None:
                files, (planned, aliases) = self._prepare_routine_profile_files(before, backup, names, verify_before)
            else:
                files = preview_files
                planned, aliases = verify_before(files)
                if backup is not None:
                    keep_profile_files(backup / 'saved-profile', files, file_limit=MAX_PROFILE_LIST_BYTES)
            if verify_only:
                if setting == 'priority':
                    if refresh_priority:
                        raise ValueError('Priority index needs a verified refresh')
                    self._priority_handoff(before, files, verified_locks(self, before))
                else:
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

            locks = verified_locks(self, before) if setting == 'priority' else None
            if setting == 'priority' and target['priority'] == requested:
                # A previous partial write still needs a verified index rebuild.
                self._priority_handoff(before, files, locks)
            if target[setting] != requested:
                # Pin the inspected plugins through the native setter only.
                # Close all handles before waiting for a refresh or profile save.
                with ExitStack() as held:
                    if setting == 'active':
                        stage = 'verify-toggle-plan'
                        current = plan_toggle(self, before, name, requested, saved=files, held=held)
                        if reviewed is None or current.evidence != reviewed.evidence or current.summary != reviewed.summary:
                            raise ValueError('Plugin evidence changed before mod activation. Inspect again.')
                        locks = reviewed.locks
                        if self.wait_for_native_idle is not None:
                            self.wait_for_native_idle(wait=False)
                        self._require_routine_profile_files(before, files,
                                                            check_locks=lambda: verify_retained_locks(self, locks))
                        self.check_write_policy()
                        self.check_game(before)
                        if issued is not None:
                            self.mod_previews.require_current(issued)
                    if setting == 'priority':
                        def before_move():
                            nonlocal attempted, stage, provider_plan
                            if refresh_priority and target['active']:
                                start, end = sorted((target['priority'], requested))
                                crossed = [row for row in mods[start:end + 1] if row['name'] != name]
                                if locks:
                                    stage = 'plugin-locks'
                                    placement_provider_evidence(self, before, target, crossed)
                                stage = 'verify-priority-providers'
                                provider_plan = priority_plugin_headers(
                                    self, before, name, held, planned=planned, crossed=crossed)
                                if provider_plan:
                                    projected = []
                                    for row in before['plugins']:
                                        proof = provider_plan.get(plugin_filename_key(row['name']))
                                        projected.append({**row, **proof[1]} if proof else row)
                                    _verify_priority_plugin_refresh(before['plugins'], projected, provider_plan)
                            stage = 'verify-saved-baseline'
                            self._priority_handoff(before, files, locks)
                            stage = 'set-mod-priority'
                            attempted = True
                            if refresh_priority:
                                self._priority_index_unverified = True
                                if provider_plan is not None:
                                    # Remember scope only. A later recovery must obtain fresh evidence.
                                    self._pending_priority_plugins = (name, frozenset(provider_plan))

                        self.move_mod(name, requested, before_setter=before_move)
                    else:
                        stage = 'set-mod-active'
                        attempted = True
                        self.o.modList().setActive(name, requested)
                if setting == 'active':
                    self._require_routine_profile(before)
                    self.check_write_policy()
                    if self.wait_for_native_idle is not None:
                        self.wait_for_native_idle()
                    self._require_routine_profile(before)
                    self.check_write_policy()
                    self.refresh_profile(before)
                    if self.wait_for_native_idle is not None:
                        self.wait_for_native_idle()

            def final_toggle(view):
                reviewed.verify(self, view, held=receipt_files)
                if self.wait_for_native_idle is not None:
                    self.wait_for_native_idle(wait=False)
                verify_retained_locks(self, locks)
                self._require_routine_profile(before)
                self.check_write_policy()

            def verify_plugins(view, observed, *, final):
                missing = check_saved_plugins(self.o, observed, view['plugins'], allow_inactive_unavailable=True)
                if missing - unavailable - reviewed.removed_keys:
                    raise ValueError('Unexpected inactive plugin rows appeared during the mod toggle')
                if final and missing:
                    # Preserve the spelling from disk even for pre-existing rows.
                    examples = []
                    for row in plugin_file_lines(observed['loadorder.txt'], 'loadorder.txt'):
                        if plugin_filename_key(row) in missing:
                            examples.append(row)
                            if len(examples) == 5:
                                break
                    residual.update(count=len(missing), examples=examples)
                return not missing

            stage = 'verify-mod-save'
            if reviewed:
                residual = {}
                # Acquired only on the final pass, through the combined list check.
                with ExitStack() as receipt_files:
                    result = persistence.verify(planned, check_live, plugin_check=verify_plugins, final_check=final_toggle)
                result['plugin_lists_verified'] = not residual
                result['verified_plugin_files'] = [] if residual else ['plugins.txt', 'loadorder.txt']
                if residual:
                    residual['omitted'] = residual['count'] - len(residual['examples'])
                    result['residual_inactive_plugins'] = residual
                    result['reason'] = 'saved_only_inactive_plugins'
                    result['warning'] = ('Inactive rows remained in plugins.txt and loadorder.txt but were absent '
                                         'from the live list. Recheck before retrying or restoring.')
                    result['next_read_only_check'] = {
                        'action': 'profile_state_diff',
                        'params': {'expected_profile': before['profile'], 'compact': True},
                    }
                return result
            if setting == 'priority' and not refresh_priority:
                with ExitStack() as pins:
                    result = persistence.verify(planned, check_live, final_pins=pins)
                    self._priority_boundary(before, locks)
                return result
            result = persistence.verify(planned, check_live)
            if refresh_priority:
                stage = 'refresh-priority-index'

                def read_verified_saved(pins):
                    observed = self._read_routine_profile_files(before, names, pins=pins)
                    matches, reason = ModListPersistence.saved_matches(observed['modlist.txt'], planned)
                    if not matches or any(observed[key] != files[key] for key in names if key != 'modlist.txt'):
                        raise RuntimeError('Saved profile changed before the priority refresh: ' +
                                           (reason if not matches else 'plugin lists differ'))
                    return observed

                def mark_refresh_started():
                    nonlocal attempted
                    attempted = True

                def check_providers(view, pins):
                    if provider_plan is None and not pending:
                        return {}
                    evidence = priority_plugin_headers(self, view, name, pins)
                    if ((provider_plan is not None and evidence != provider_plan)
                            or (pending and evidence.keys() != pending[1])):
                        raise RuntimeError('Active plugin provider evidence changed during priority refresh')
                    return evidence

                self._refresh_priority_index(before, check_live, read_verified_saved, locks,
                                             mark_refresh_started=mark_refresh_started,
                                             check_providers=check_providers)
                self._pending_priority_plugins = None
                result['priority_index_refreshed'] = True
            else:
                verify_retained_locks(self, locks)
            return result
        except Exception as error:
            error.recovery_details = {'stage': stage, 'changes_may_have_occurred': attempted,
                                      'automatic_rollback_attempted': False}
            raise

    def _plugin_write_boundary(self, before):
        # The idle adapter must return immediately. Recheck authority after
        # its callback, including on the separate native save signal.
        self._require_index_idle()
        self.check_write_policy()
        self._require_routine_profile(before)
        self.check_game(before)

    def _verify_plugin_noop(self, before, locks, **result):
        # An unchanged request is a verification, never an implicit repair.
        commit = PluginPersistence(self.o, self.m, self.wait_until, verify_only=True)
        states = {row['name']: row['active'] for row in before['plugins']}
        order = list(states)
        if result.get('active') is False and plugin_filename_key(result['plugin']) in commit.primary:
            raise ValueError('Primary game plugins cannot be disabled')
        validate_full_plugin_activations(before['plugins'], states)
        self.check_write_policy()
        files, _ = self._prepare_routine_profile_files(
            before, None, PROFILE_FILES[1:],
            lambda saved: check_saved_plugins(self.o, saved, before['plugins']))
        # A pending save can pump events. Check the revision and the same
        # lock intent even if there were no locks at entry.
        if 'requested' in result:
            self._validate_plugin_order(order, before)
        self._require_routine_profile_files(before, files, check_locks=lambda: verify_retained_locks(self, locks))
        commit.check_live(order, states, stage='during unchanged request')
        if (not commit.indexes_match(order, states)
                or any(commit.pl.priority(name) != i for i, name in enumerate(order))):
            raise RuntimeError('MO2 derived plugin indexes differ from the requested order')
        self._plugin_write_boundary(before)
        risks = plugin_name_risks(self.o, states)
        if risks:
            result.update(plugin_name_risks=risks, restart_verified=False)
        return {**result, 'persisted': True, 'no_op': True, 'changes_may_have_occurred': False,
                'verified_files': ['loadorder.txt', 'plugins.txt'],
                'commit_method': 'MO2 live and saved plugin lists already matched'}

    def _prepare_routine_plugin_write(self, before, backup):
        try:
            files, _ = self._prepare_routine_profile_files(
                before, backup, PROFILE_FILES[1:],
                lambda saved: check_saved_plugins(
                    self.o, saved, before['plugins'], allow_inactive_unavailable=True))
            self.check_write_policy()
        except Exception as error:
            error.recovery_details = {'stage': 'verify-saved-baseline', 'changes_may_have_occurred': False,
                                      'automatic_rollback_attempted': False}
            raise
        # Compare once immediately before the setter, then again before
        # requesting a save. Only the first comparison can use the old revision.
        def confirm(check_locks, *, before_setter=False):
            self._require_routine_profile_files(before, files, check_revision=before_setter,
                                                check_locks=check_locks)
            if not before_setter:
                self._plugin_write_boundary(before)

        return confirm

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
            def refuse(reason, message):
                error = ValueError(message)
                error.bridge_failure = {'reason': reason}
                raise error

            # MO2 2.5.2 syncLoadOrder walks priority order. The inactive
            # target's current loadOrder is -1 and setState checks no masters.
            priorities = [row.get('priority') for row in rows]
            if (any(type(value) is not int or value < 0 for value in priorities)
                    or len(set(priorities)) != len(rows)):
                refuse('invalid_plugin_priorities', 'Current plugin priorities are ambiguous')
            pending = [target]
            queued = {name}
            while pending:
                dependent = pending.pop()
                require_plugin_header(dependent)
                masters = dependent.get('masters')
                if not isinstance(masters, list) or any(not isinstance(m, str) or not m for m in masters):
                    refuse('invalid_plugin_master_information',
                           'Current plugin master information is unavailable: ' + dependent['name'])
                inactive = []
                for master in masters:
                    matched = names.get(plugin_filename_key(master))
                    if matched is dependent:
                        refuse_self_dependency(dependent['name'])
                    if matched is None or not matched['active']:
                        inactive.append(master)
                        continue
                    # Check every edge, including shared masters, but visit
                    # each reachable plugin only once. Strict order rules out cycles.
                    if matched['priority'] >= dependent['priority']:
                        refuse('master_loads_after_dependent', 'A master must load before its dependent: '
                               + dependent['name'] + ' -> ' + matched['name'])
                    if matched['name'] not in queued:
                        queued.add(matched['name'])
                        pending.append(matched)
                if inactive:
                    refuse('missing_or_disabled_master', 'Enable required masters first: '
                           + ', '.join(inactive) + ' (required by ' + dependent['name'] + ')')
        else:
            key = plugin_filename_key(name)
            dependents = [row['name'] for row in rows if row['active'] and row is not target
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
            commit.check_live(order, current_states, stage='before the native setter')
            locks = self._check_toggle_locks(before, p)
            before_save(lambda: verify_retained_locks(self, locks), before_setter=True)
            commit.check_live(order, current_states, stage='before the native setter')
            self._plugin_write_boundary(before)
        except (ValueError, RuntimeError) as error:
            error.recovery_details = {'stage': 'plugin-preflight', 'changes_may_have_occurred': False}
            raise

        def check_intent():
            # setState does not refresh the derived indexes. Compare lock intent
            # against the last committed view until the native save signal.
            latest = check_lock_plan(self, before, order, states)
            verify_retained_locks(self, locks, now=latest)

        pl.setState(name, self.m.PluginState.ACTIVE if p['active'] else self.m.PluginState.INACTIVE)
        persistence = commit.commit(order, states, before_write=lambda: before_save(check_intent),
                                    verify_locks=lambda: verify_retained_locks(self, locks))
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
            require_plugin_header(plugins[name])
            position = positions[plugin_filename_key(name)]
            for master in plugins[name]['masters']:
                parent = positions.get(plugin_filename_key(master), -1)
                if parent == position:
                    refuse_self_dependency(name)
                if parent > position:
                    raise ValueError('A master must load before its dependent: ' + name)
        forced_primary = list(self.o.managedGame().primaryPlugins()) if core_prefix_required() else []
        validate_core_plugin_prefix(order, forced_primary)
        require_lock_support(before)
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
        if check_locks:
            self._require_unlocked_order(before, native_names)

    def _require_unlocked_order(self, before, native_names=None):
        try:
            if native_names is None:
                native_names = list(self.o.pluginList().pluginNames())
            if ((self.o.profileName(), self.o.profilePath()) != (before['profile'], before['profile_path'])
                    or self.o.appVersion().displayString() != '2.5.2'):
                raise ValueError('The profile or native version changed')
            locked = live_locks_present(self.plugin_window, native_names) or saved_locks_present(before['profile_path'])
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
        def verify_locks():
            self._require_unlocked_order(before)

        def guard_save():
            before_save(verify_locks)

        try:
            self._validate_plugin_order(order, before)
            # Recheck original bytes after walking the source model, then
            # check locks again after the policy callback, before the setter.
            before_save(verify_locks, before_setter=True)
            commit.check_live(list(states), states, stage='before the native setter')
            self._plugin_write_boundary(before)
        except (ValueError, RuntimeError) as error:
            error.bridge_failure = {**getattr(error, 'bridge_failure', {}), 'phase': 'preflight',
                                    'changes_may_have_occurred': False}
            raise
        pl.setLoadOrder(order)
        persistence = commit.commit(order, states, before_write=guard_save, verify_locks=verify_locks)
        return {'requested': order, 'actual': sorted(pl.pluginNames(), key=pl.priority),
                'exact_match': True, **persistence}

    def archive(self, p):
        return validate_archive(p['archive'])

    def install_archive(self, p, b, *, check_saved_profile):
        return install_managed_archive(self, p, b, check_saved_profile=check_saved_profile)

    def update_archive(self, p, b, *, check_saved_profile, backup_revision):
        return update_managed_archive(self, p, b, check_saved_profile=check_saved_profile,
                                      backup_revision=backup_revision)

    def _visibility_paths(self, p, *, hide):
        mod = self.mod(p['mod'], writable=True)
        root = Path(mod.absolutePath())
        folder = _safe_stat(root, directory=True)
        path = contained_path(root, p['path'])
        if path.name.lower() == 'meta.ini' or path.suffix.lower() in {'.esp', '.esm', '.esl'}:
            raise ValueError('Use plugin tools for ESP/ESM/ESL files; mod metadata is protected')
        hidden = contained_path(root, p['path'] + '.mohidden', existing=True)
        source, destination = (path, hidden) if hide else (hidden, path)
        if not source.is_file() or destination.exists():
            raise ValueError('File missing or an existing hidden copy would be overwritten' if hide
                             else 'Hidden file missing or visible file already exists')
        identity = _safe_stat(source)
        if identity.st_nlink != 1 or not identity.st_ino:
            raise ValueError('File identity is ambiguous')
        return source, destination, (folder.st_dev, folder.st_ino), _signature(identity)

    def _visibility_index(self, p, before, *, visible):
        # A lower-priority provider can be present without winning. Inspect
        # the complete origin set as well as MO2's separately resolved path.
        report = self.file_conflict({'path': p['path']}, None)
        origins = report['origins_in_priority_order']
        present = p['mod'] in origins
        winner = report['current_winner']
        if (report.get('reason') or len(set(map(windows_name_key, origins))) != len(origins)
                or present != (visible and self.is_active(p['mod']))):
            raise RuntimeError('MO2 file origins do not match the requested visibility')
        if present and winner != p['mod']:
            # FileEntry::sortOrigins ranks a loose file above an archive.
            # Another regular origin may win, but not one below this loose
            # provider. Overwrite and foreign rows have special priorities.
            priorities = {row['name']: row['priority'] for row in before['mods']
                          if not row['foreign'] and not row['overwrite']}
            if winner in priorities and priorities[winner] < priorities[p['mod']]:
                raise RuntimeError('MO2 reports a stale lower-priority file winner')
        return set(origins) - {p['mod']}, winner

    def _change_visibility(self, p, *, hide):
        with self._refresh_preflight():
            original = self._visibility_paths(p, hide=hide)
            before, saved = self._refresh_source(p)
            if not any(row['name'] == p['mod'] for row in before['mods']):
                raise ValueError('Mod is missing from the approved snapshot')
            if self.wait_for_native_idle is not None:
                others, winner = self._visibility_index(p, before, visible=hide)
            self._recheck_refresh_source(before, saved)
            if self._visibility_paths(p, hide=hide) != original:
                raise RuntimeError('Shared mod file changed before rename')
            self.check_game(before)
        source, destination, folder, identity = original
        source.rename(destination)
        self._priority_index_unverified = True
        self.refresh_profile(before)
        if self.wait_for_native_idle is not None:
            remaining, current = self._visibility_index(p, before, visible=not hide)
            if others != remaining or (p['mod'] not in (winner, current) and winner != current):
                raise RuntimeError('MO2 file providers changed during refresh')
        self._recheck_refresh_source(before, saved)
        if self._visibility_paths(p, hide=not hide) != (destination, source, folder, identity):
            raise RuntimeError('Shared mod file changed during refresh')
        self._priority_index_unverified = False

    def hide_file(self, p, b):
        self._change_visibility(p, hide=True)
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
        self._change_visibility(p, hide=False)
        return {'unhidden': p['path'], 'mod': p['mod']}

    def backups(self, p, b):
        root = self.data / 'backups'
        if 'limit' not in p:
            return {'backup_ids': sorted((x.name for x in root.iterdir() if x.is_dir()), reverse=True) if root.exists() else []}
        limit = p['limit']
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError('Use an integer backup limit from 1 to 50')
        # Preserve the legacy ordering. Count once, retain only the requested IDs.
        from heapq import nlargest
        total = 0

        def ids():
            nonlocal total
            try:
                stream = os.scandir(root)
            except FileNotFoundError:
                return
            with stream:
                for entry in stream:
                    if entry.is_dir():
                        total += 1
                        yield entry.name

        selected = nlargest(limit, ids())
        return {'backup_ids': selected, 'total': total, 'truncated': total > limit}

    def _validate_restore_plugin_plan(self, plan, current):
        order = plan['order']
        order_changes = order != [row['name'] for row in current['plugins']]
        self._validate_plugin_order(order, current, check_locks=order_changes)
        if order_changes:
            return {}
        # A restore frees full slots before enabling replacements. Even when
        # the final count is identical a locked plugin can move in between.
        remaining = {row['name']: row['active'] and plan['states'][row['name']] for row in current['plugins']}
        return check_lock_plan(self, current, order, plan['states'], (order, remaining))

    def restore_order(self, before, b, *, current):
        progress = {'stage': 'restore-preflight', 'changes_may_have_occurred': False,
                    'completed_steps': []}
        try:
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
            require_safe_plugin_names(self.o, plan['states'])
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
                self.check_game(approved)

            def guarded_snapshot():
                current = self.snapshot(require_all_mods=True)
                guard_context(current)
                return current

            def require_saved(files, *, check_revision=True, check_locks=None):
                # Hold just the observed lists for this one comparison. Do
                # not carry a writer restriction into refresh or any setter.
                self._require_routine_profile(approved)
                with pin_saved_lists(Path(approved['profile_path']) / name for name in files):
                    self._require_routine_profile_files(approved, files, check_revision=check_revision,
                                                        check_locks=check_locks)
                    self._priority_boundary(approved, locks)

            def before_mod_setter(*, toggle=None):
                guard_context()
                if progress['changes_may_have_occurred']:
                    self._priority_boundary(approved, locks)
                else:
                    require_saved(saved)
                self.check_write_policy()
                guard_context()
                if toggle is not None and self.is_active(toggle[0]) == toggle[1]:
                    raise RuntimeError('Mod activation changed before the restore setter: ' + toggle[0])
                progress['changes_may_have_occurred'] = True
                self._priority_index_unverified = True

            change_mods = bool(plan['mod_moves'] or plan['mod_states'])
            for name, priority in plan['mod_moves']:
                progress['stage'] = 'restore-mod-priority'
                guard_context()
                if self.move_mod(name, priority, before_setter=before_mod_setter) != priority:
                    raise RuntimeError('MO2 did not confirm the requested mod priority: ' + name)
                progress['completed_steps'].append({'mod': name, 'priority': priority})
            for name, active in plan['mod_states']:
                progress['stage'] = 'restore-mod-state'
                guard_context()
                ml = self.o.modList()
                before_mod_setter(toggle=(name, active))
                ml.setActive(name, active)
                if self.is_active(name) != active:
                    raise RuntimeError('MO2 did not confirm the requested mod activation: ' + name)
                progress['completed_steps'].append({'mod': name, 'active': active})
            if change_mods:
                progress['stage'] = 'restore-mod-refresh'
                # An older refresh can swallow our request. Nothing below may
                # trust the index until our own rebuild and verification finish.
                if self.wait_for_native_idle is not None:
                    self.wait_for_native_idle()
                guard_context()
                require_saved(plugin_files, check_revision=False)
                self.refresh_profile(approved)
                self._require_index_idle()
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
                self._require_unlocked_order(current)
                commit.check_live(list(current_states), current_states, stage='before restoring plugin order')
                self._require_index_idle()
                self.check_write_policy()
                guard_context()
                progress['changes_may_have_occurred'] = True
                pl.setLoadOrder(plan['order'])
                progress['completed_steps'].append({'plugin_order_setter_returned': True})

            def restore_states(positions, expected, enable):
                # MO2 setState can silently skip a change. Reuse each lock
                # observation for subsequent setters, including untouched rows.
                transition = None
                state = self.m.PluginState.ACTIVE if enable else self.m.PluginState.INACTIVE
                for position in positions:
                    name = plan['order'][position]
                    if expected[name] == plan['states'][name] or plan['states'][name] != enable:
                        continue
                    guard_context()
                    self._priority_boundary(approved, locks, transition=transition)
                    if transition is None:
                        commit.check_live(plan['order'], expected, stage='before restoring plugin states')
                        transition = plan['order'], expected
                    if pl.priority(name) != position:
                        raise RuntimeError('Plugin priority changed before the native setter: ' + name)
                    commit.check_activations({name: expected[name]}, stage='before the native setter')
                    self._require_index_idle()
                    self.check_write_policy()
                    guard_context()
                    progress['changes_may_have_occurred'] = True
                    pl.setState(name, state)
                    expected[name] = enable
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
            def check_intent():
                latest = self._validate_restore_plugin_plan(plan, current)
                verify_retained_locks(self, locks, now=latest)

            def before_plugin_save():
                guard_context()
                require_saved(plugin_files, check_revision=False, check_locks=check_intent)
                self.check_write_policy()
                guard_context()
                progress['changes_may_have_occurred'] = True

            persistence = commit.commit(plan['order'], plan['states'], before_write=before_plugin_save,
                                        verify_locks=lambda: verify_retained_locks(self, locks))

            def check_final(*, pins=None):
                if pins is not None:
                    files = self._read_routine_profile_files(approved, PROFILE_FILES, pins=pins)
                    verify_retained_locks(self, locks)
                final = guarded_snapshot()
                verify_restore_result(plan, final,
                    plugin_origins=self.o.getFileOrigins,
                    primary_plugins=list(self.o.managedGame().primaryPlugins()))
                if pins is not None:
                    check_saved_plugins(self.o, files, final['plugins'])
                    matches, why = mod_save.saved_matches(files['modlist.txt'], plan['target_mods'].values())
                    if not matches:
                        raise RuntimeError('Saved mod order changed during final restore verification: ' + why)
                    return
                matches, why = commit.saved_matches(plan['order'], plan['states'])
                if not matches:
                    raise RuntimeError('Saved plugin files changed during final restore verification: ' + why)

            progress['stage'] = 'verify-mod-save'
            check_final()
            mod_persistence = mod_save.verify(plan['target_mods'].values(), check_final)
            with ExitStack() as pins:
                check_final(pins=pins)
                self._require_index_idle()
                guard_context()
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
        compact = p.get('compact', False)
        if type(compact) is not bool:
            raise ValueError('compact must be a boolean')
        budget = p.get('include_slot_budget', False)
        if type(budget) is not bool:
            raise ValueError('include_slot_budget must be a boolean')

        problems = []
        counts = {}

        def report(problem):
            # Bound memory as well as output on large missing-master sets.
            if compact:
                kind = problem['type']
                counts[kind] = counts.get(kind, 0) + 1
                if counts[kind] > 2:
                    return
            problems.append(problem)

        def finish(result):
            result['problems'] = problems
            if compact:
                total = sum(counts.values())
                result.update(compact=True, problem_counts=counts, problem_count=total,
                              problems_omitted=total - len(problems))
            return result

        if self._priority_index_unverified:
            report({'type': 'priority_index_unverified'})
            return finish({'profile': self.o.profileName(), 'priority_index_unverified': True, 'incomplete': True,
                           'full_plugins': None, 'light_plugins': None, **({'slot_budget': None} if budget else {}),
                           'message': _PRIORITY_INDEX_WARNING})
        if 'plugin' in p and (not isinstance(p['plugin'], str) or not p['plugin'].strip()
                              or len(p['plugin']) > 1024 or '\0' in p['plugin']):
            raise ValueError('Supply one exact plugin filename')

        def context():
            try:
                game = self.o.managedGame().gameShortName()
            except (AttributeError, RuntimeError, TypeError):
                game = None
            return self.o.profileName(), self.o.profilePath(), game, self.conflict_scans.generation

        observed = context()
        plugins = self._plugin_rows(diagnostics_only=True)
        positions = {}
        duplicates = {}
        unknown = set()
        unknown_count = 0
        header_count = full = light = 0
        ambiguous_masters = set()
        for plugin in plugins:
            key = plugin_filename_key(plugin['name'])
            if key in positions:
                duplicates[key] = plugin['name']
            if plugin.get('header_unknown'):
                header_count += 1
                report({'type': 'plugin_header_unknown', 'plugin': plugin['name']})
            elif plugin['active']:
                if plugin['light']:
                    light += 1
                else:
                    full += 1
            if plugin['active']:
                positions[key] = plugin['priority']
            else:
                positions.setdefault(key, None)
                if plugin.get('activation_unknown'):
                    unknown.add(key)
                    unknown_count += 1
                    report({'type': 'activation_unknown', 'plugin': plugin['name']})
        for plugin in plugins:
            if not plugin['active']:
                continue
            for master in plugin['masters']:
                key = plugin_filename_key(master)
                if key in duplicates:
                    ambiguous_masters.add(key)
                    report({'type': 'ambiguous_master', 'plugin': plugin['name'], 'master': master})
                elif positions.get(key) is None:
                    if key not in unknown:
                        report({'type': 'missing_or_disabled_master', 'plugin': plugin['name'], 'master': master})
                elif positions[key] == plugin['priority'] and key == plugin_filename_key(plugin['name']):
                    report({'type': 'self_dependency', 'plugin': plugin['name'], 'master': master})
                elif positions[key] > plugin['priority']:
                    report({'type': 'master_loads_after_dependent', 'plugin': plugin['name'], 'master': master})
        for key, name in duplicates.items():
            if key not in ambiguous_masters:
                report({'type': 'duplicate_plugin', 'plugin': name})
        if duplicates:
            full = light = None
        skyrim_se = is_skyrim_se(observed[2])
        if skyrim_se and not duplicates and full > SKYRIM_SE_FULL_PLUGIN_LIMIT:
            report({'type': 'full_plugin_limit', 'count': full})
        light_limit = 4096
        if skyrim_se and not duplicates and light > light_limit:
            report({'type': 'light_plugin_limit', 'count': light})
        result = {'profile': observed[0], 'full_plugins': full, 'light_plugins': light,
                  'limits': 'Checks plugin dependencies and budgets; cannot certify DLL, animation or ESP record compatibility'}
        if budget:
            # Counts describe the observed active plugins, never a write approval.
            result['slot_budget'] = None
            if skyrim_se and not (header_count or unknown_count or duplicates):
                result['slot_budget'] = {'full_remaining': SKYRIM_SE_FULL_PLUGIN_LIMIT - full,
                                         'light_remaining': light_limit - light}
        if 'plugin' in p:
            result['impact'] = agent_reads.plugin_impact(plugins, p['plugin'])
        if not skyrim_se:
            result.update(plugin_limits_checked=False,
                          limits='Checks dependencies only. Plugin budgets are supported for Skyrim SE only.')
        if unknown_count:
            result.update(incomplete=True, unknown_activation_count=unknown_count,
                          message='Counts and dependency checks cover confirmed active plugins only.')
        if header_count:
            result.update(incomplete=True, unknown_header_count=header_count,
                          message='Plugin counts exclude uncertain activation or headers. Check flagged files in MO2.')
        if duplicates:
            result.update(incomplete=True, duplicate_plugin_count=len(duplicates),
                          message='Duplicate plugin names prevent verified counts. Check the names in MO2.')
        if context() != observed or self._priority_index_unverified or self._model_refresh_required:
            raise ValueError('Profile, game or plugin index changed during diagnostics. Repeat when idle.')
        return finish(result)

    def logs(self, p, b):
        return read_diagnostic_log(p.get('lines', 50))


