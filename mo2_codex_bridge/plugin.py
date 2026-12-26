"""MO2 tool plugin: authenticated localhost jobs, dispatched on the Qt GUI thread."""
import json
import os
import queue
import secrets
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event

import mobase
from PyQt6.QtCore import QEvent, QEventLoop, QTimer
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication, QCheckBox, QComboBox, QDialog, QLabel, QPushButton, QVBoxLayout

from .audit_log import append_audit
from .common import VERSION, RemovedActionError, removed_action_message, write_json
from .operations import Operations, ProfileSelectionRefused, READ_ACTIONS, WRITE_ACTIONS
from .session_file import acquire_bridge_owner, publish_session, remove_owned_session
from .transport import LocalTransport
from .job_store import JobStore, SubmissionQueueFull, WritePermissionDenied, public_job
from .running_apps import RunningApplications
from .nexus_downloads import NexusDownloads
from . import dialogs


# All new actions wait by default. These controls do not depend on MO2's
# refreshed mod, profile or provider lists. Installer controls bypass tick.
_REFRESH_INDEPENDENT = frozenset({
    'status', 'api_capabilities', 'action_help', 'logs', 'backups',
    'recovery_storage', 'search_recovery_history', 'downloads',
    'nexus_files', 'nexus_find_archive', 'nexus_download_status',
})


class BridgePlugin(mobase.IPluginTool):
    def __init__(self):
        super().__init__()
        self.jobs = {}
        self.pending = queue.Queue(maxsize=64)
        self.busy = False
        self.active_staged_inspection = None
        self.archive_native_active = False
        self._archive_install_evidence = None
        self.stopping = False
        self.server = None
        self.timer = None
        self.observation_timer = None
        self.token = ''
        self.owner_error = None
        self.connection_resources = None
        self.connection_label = None
        self.run_veto_label = None
        self.last_run_veto = ''
        self.quit_connected = False
        self.start_disabled = False
        self.start_retry_used = False
        self.start_retry_pending = False
        self.start_failed = False
        self.dialog = None
        self.disable_epoch = 0
        self.disabled_seen = False

    def name(self):
        return 'MO2 Codex Bridge'

    def localizedName(self):
        return self.name()

    def author(self):
        return 'Independent fork based on the MIT-licensed bridge by shadowpendant69'

    def description(self):
        return 'Connects Codex to the running MO2 for mod management and troubleshooting.'

    def version(self):
        numeric, _, suffix = VERSION.partition('-')
        major, minor, patch, *extra = (int(part) for part in numeric.split('.'))
        version = mobase.VersionInfo(major, minor, patch, extra[0] if extra else 0, mobase.ReleaseType.FINAL)
        if suffix.startswith('rc.'):
            version.parse(numeric + 'rc' + suffix.removeprefix('rc.'))
        return version

    def isActive(self):
        # MO2 migrates the reserved "enabled" preference out of pluginSetting.
        # Query the container on the GUI thread even when a signal was received.
        try:
            enabled = self.organizer.isPluginEnabled(self.name())
        except Exception:
            enabled = None
        if enabled is not True:
            self.invalidate_connection()
            if type(enabled) is not bool:
                raise RuntimeError('MO2 plugin state unavailable')
            return False
        self.disabled_seen = False
        return True

    def invalidate_connection(self):
        if self.disabled_seen or self.stopping:
            return
        self.disabled_seen = True
        self.disable_epoch += 1
        # MO2 suppresses launch callbacks while disabled. A quick off/on
        # cycle must never revive old requests or certify unseen tools.
        self.ops.restart_after_plugin_disable = True
        if getattr(self.ops, "conflict_scans", None) is not None:
            self.ops.conflict_scans.invalidate()
        if not self.ops.running.global_uncertainty:
            self.ops.running.global_uncertainty = (
                'Bridge tracking was interrupted. Close games and tools and restart MO2 before making changes.')
        if self.active_staged_inspection is not None:
            self.active_staged_inspection.set()
        if self.ops.nexus is not None:
            for cancel in (self.ops.nexus.cancel_archive_reads, self.ops.nexus.cancel_catalog_reads):
                try:
                    cancel()
                except Exception:
                    # Interruption is best effort. Never lift the write guard.
                    self.record_connection_error('cancel', RuntimeError('Could not interrupt a background read'))

    def plugin_disabled(self):
        self.invalidate_connection()
        self.update_connection_label()

    def connection_allows_write(self):
        try:
            return not self.stopping and self.isActive() and not self.disable_epoch
        except RuntimeError:
            return False

    def settings(self):
        # Keep the legacy declaration for MO2's migration of existing preferences.
        return [mobase.PluginSetting('enabled', 'Enable the local Codex connection. Restart MO2 after changing this setting.', True),
                mobase.PluginSetting('allow_changes', 'Allow Codex to change mods and configuration', False),
                mobase.PluginSetting('allow_permanent_removal', 'Allow permanent mod removal', False)]

    def init(self, organizer):
        self.organizer = organizer
        try:
            self.audit_data = Path(__file__).resolve().parents[1] / 'data' / 'mo2_codex_bridge'
            self.data = self.audit_data.resolve()
            self.data.mkdir(parents=True, exist_ok=True)
            self.data_owner = acquire_bridge_owner(self.data)
        except (OSError, RuntimeError, ValueError) as error:
            # Keep diagnostics in this instance's UI. The owner might be
            # actively publishing its session or committing job receipts.
            self.owner_error = str(error)
            return True
        self.ops = Operations(organizer, mobase, self.data, self.refresh_sync, self.select_profile, self.wait_until,
                              archive_wait_until=self.wait_until,
                              archive_prepare_rearm=self.deliver_pending_quit,
                              wait_for_native_idle=self.wait_for_native_idle)
        self.ops.write_policy_guard = self.before_native_write
        self.ops.permission_probe = lambda: (organizer.pluginSetting(self.name(), 'allow_changes'),
                                             QApplication.activeModalWidget() is not None, self.stopping)
        self.ops.removal_policy_guard = lambda: organizer.pluginSetting(self.name(), 'allow_permanent_removal')
        self.ops.archive_installer = self.archive_installer
        self.jobs = JobStore(self.data)
        self.ops.link_job_backup = lambda backup: self.jobs.link_backup(self.active_job, backup)
        self.ops.recovery_job = lambda job_id: self.jobs.cached_for_recovery(job_id)
        self.ops.report_job_phase = lambda phase: self.jobs.report_phase(getattr(self, 'active_job', None), phase)
        self.ops.staged_inspection_interruption = lambda: self.active_staged_inspection
        try:
            mo2_version = organizer.appVersion().displayString()
        except Exception:
            mo2_version = None
        self.ops.running = RunningApplications(on_skse_event=self.audit_skse_event, mo2_version=mo2_version)
        self.ops.running.managed_game = lambda: organizer.managedGame()
        if hasattr(organizer, 'gameFeatures') and hasattr(mobase, 'ScriptExtender'):
            self.ops.running.script_extender = lambda: organizer.gameFeatures().gameFeature(mobase.ScriptExtender)
        self.ops.running.mods_path = lambda: organizer.modsPath()
        self.ops.running.game_data_path = lambda: organizer.managedGame().dataDirectory().absolutePath()
        self.ops.job_retention = lambda: self.jobs.describe()
        observe = getattr(getattr(self.ops, 'conflict_scans', None), 'observe', None)
        if observe is not None:
            observe(organizer)
        try:
            if organizer.onPluginDisabled(self.name(), self.plugin_disabled) is False:
                raise RuntimeError('Disable notification unavailable')
        except Exception:
            # Without this signal we cannot detect an off/on cycle between requests.
            self.owner_error = 'Cannot monitor MO2 plugin disabling. Check the MO2 version and restart MO2.'
            return True
        try:
            organizer.onPluginEnabled(self.name(), self.update_connection_label)
        except Exception:
            # Cosmetic only. Reopening the panel also refreshes it.
            pass
        try:
            # Accept both native overloads. Never forward or record arguments.
            # The older callback supplies no working-directory evidence.
            about = organizer.onAboutToRun(
                lambda executable, directory=None, arguments=None: self.before_run(executable, directory))
            finished = organizer.onFinishedRun(self.finished_run)
            if about is False or finished is False:
                self.ops.running.global_uncertainty = 'Required MO2 launch callback registration failed'
        except Exception as error:
            self.ops.running.global_uncertainty = 'MO2 launch callbacks unavailable: ' + str(error)
        organizer.onUserInterfaceInitialized(self.start)
        return True

    def displayName(self):
        return self.name()

    def tooltip(self):
        return 'Show the local connection and control whether Codex can make changes'

    def icon(self):
        return QIcon()

    def display(self):
        if self.dialog is None:
            self.dialog = QDialog(self._parentWidget())
            self.dialog.setWindowTitle(self.name())
            layout = QVBoxLayout(self.dialog)
            label = QLabel('When connected, Codex can inspect and manage this MO2.\n'
                           'Configuration changes and ordering changes are backed up.\n'
                           'Close games and other MO2 tools before making changes.')
            label.setWordWrap(True)
            layout.addWidget(label)
            self.allow_changes_box = allowed = QCheckBox('Allow changes to mods and configuration')
            layout.addWidget(allowed)
            self.permanent_removal_box = removal = QCheckBox('Allow permanent mod removal')
            removal.setToolTip('Removal requires both settings. Restoring removed files requires your own backup.')
            if self.owner_error is None:
                allowed.clicked.connect(lambda checked: self.organizer.setPluginSetting(
                    self.name(), 'allow_changes', checked))
                allowed.clicked.connect(removal.setEnabled)
                removal.clicked.connect(lambda checked: self.organizer.setPluginSetting(
                    self.name(), 'allow_permanent_removal', checked))
            else:
                allowed.setEnabled(False)
            layout.addWidget(removal)
            self.connection_label = QLabel()
            self.connection_label.setWordWrap(True)
            layout.addWidget(self.connection_label)
            self.run_veto_label = QLabel()
            self.run_veto_label.setWordWrap(True)
            layout.addWidget(self.run_veto_label)
            close = QPushButton('Close')
            close.clicked.connect(self.dialog.close)
            layout.addWidget(close)
        # MO2's generic plugin settings can change while this dialog is closed.
        # setChecked does not emit clicked, so refreshing never writes either preference.
        allow_changes = self.organizer.pluginSetting(self.name(), 'allow_changes') is True
        self.allow_changes_box.setChecked(allow_changes)
        self.permanent_removal_box.setChecked(
            self.organizer.pluginSetting(self.name(), 'allow_permanent_removal') is True)
        self.permanent_removal_box.setEnabled(self.owner_error is None and allow_changes)
        self.update_connection_label()
        notice = getattr(self, 'last_run_veto', '')
        self.run_veto_label.setText(notice)
        self.run_veto_label.setVisible(bool(notice))
        self.dialog.show()
        self.dialog.raise_()

    def update_connection_label(self):
        if self.connection_label is None:
            return
        if self.stopping:
            status = 'Connection stopped.'
        elif self.owner_error is not None:
            status = 'Connection unavailable. ' + self.owner_error
        elif self.start_retry_pending:
            status = 'Connection unavailable. Retrying once.'
        elif self.start_failed:
            status = 'Connection unavailable. Check startup-error.json in the bridge data folder.'
        else:
            # Inspect local Qt state only when presenting the connection. A
            # listener created at startup can outlive the enabled preference.
            status = 'Connection unavailable. Check bridge settings and restart MO2.'
            try:
                enabled = self.isActive()
                if not enabled:
                    status = 'Connection disabled. To connect, enable it in settings and restart MO2.'
                ready = (self.server is not None and self.connection_resources is not None and self.token
                         and (not hasattr(self.server, 'server') or self.server.server.isListening())
                         and self.timer.isActive() and self.observation_timer.isActive())
                if ready and not enabled:
                    status = ('New requests disabled. Existing job results remain available. '
                              'To close the listener, restart MO2.')
                elif ready and self.disable_epoch:
                    status = ('Connected for reads. Launch tracking was interrupted. '
                              'Close games and tools and restart MO2 before making changes.')
                elif ready:
                    status = 'Connection ready'
                elif enabled and self.start_disabled:
                    status = 'Connection enabled. To start the listener, restart MO2.'
            except Exception:
                # The settings or native objects may already be unavailable.
                pass
        try:
            self.connection_label.setText(status)
        except RuntimeError:
            # The dialog may have been destroyed before aboutToQuit.
            self.connection_label = None

    def show_run_veto(self, action):
        # The supplied command line, parameters and unknown action names are private.
        if self.stopping:
            message = 'Run blocked by Codex while MO2 is closing. Wait for MO2 to exit before reopening it.'
        elif self.archive_native_active:
            message = 'Run blocked by Codex. Wait for the MO2 installer to finish, then try again.'
        else:
            step = action.replace('_', ' ') if action in READ_ACTIONS or action in WRITE_ACTIONS else 'bridge operation'
            message = f'Run blocked by Codex ({step}). Wait for the operation to finish, then try again.'
        self.last_run_veto = 'Last blocked launch\n' + message
        if self.run_veto_label is not None:
            try:
                self.run_veto_label.setText(self.last_run_veto)
                self.run_veto_label.setVisible(True)
            except RuntimeError:
                self.run_veto_label = None
        self.main_window.statusBar().showMessage(message, 8000)

    def before_run(self, executable, *args):
        if getattr(self.ops.running, 'on_owner_thread', lambda: True)() is False:
            return False
        # A nested native dialog/event loop must not launch a game in the
        # middle of a bridge mutation. Read-only verification can yield.
        inspection = getattr(self, 'active_staged_inspection', None) if self.busy else None
        if self.busy:
            active_job = getattr(self, 'active_job', None) or {}
            nexus_read_wait = (active_job.get('action') in {'nexus_find_archive', 'nexus_download_status'}
                               and getattr(getattr(self.ops, 'disk_work', None), 'recheck_active', False))
            if getattr(self, 'stopping', False) or (inspection is None and not nexus_read_wait):
                try:
                    self.show_run_veto(active_job.get('action'))
                except Exception:
                    # Missing or destroyed Qt controls must never lift the veto.
                    pass
                return False
        if self.ops.nexus is not None:
            self.ops.nexus.cancel_archive_reads()
        self.ops.running.starting(executable, *args[:1])
        if inspection is not None:
            inspection.set()
        return True

    def finished_run(self, executable, *args):
        # OrganizerCore::afterRun requests a rebuild before notifying us.
        # Its finish signal proves neither exit nor refreshed profile state.
        self._tool_refresh = object()
        self.ops.running.finished(executable, args[0] if len(args) == 1 else None)

    def select_profile(self, name):
        combo = self.main_window.findChild(QComboBox, 'profileBox')
        # MainWindow::on_profileBox_currentIndexChanged ignores disabled
        # controls and uses row zero to open the profile manager.
        index = combo.findText(name) if combo is not None and combo.isEnabled() else -1
        if index <= 0 or combo.itemText(index) != name:
            raise ProfileSelectionRefused('MO2 profile selector does not contain this profile')
        combo.setCurrentIndex(index)

    def before_native_write(self):
        if not self.connection_allows_write():
            raise RuntimeError('The bridge connection stopped before the write')
        if self.organizer.pluginSetting(self.name(), 'allow_changes') is not True:
            raise RuntimeError('Changes are disabled in MO2 Codex Bridge settings')
        if QApplication.activeModalWidget() is not None:
            raise RuntimeError('Close the current MO2 dialog before modifying mods')

    @contextmanager
    def archive_installer(self):
        self.before_native_write()
        if self.archive_native_active:
            raise RuntimeError('The bridge already owns an active installer')
        # Keep a dialog acknowledgement local to this one native call. A
        # subsequent job, an exception or even a reused window cannot inherit it.
        parent = getattr(self, 'active_job', None) or {}
        name = parent.get('params', {}).get('name')
        expected = (parent.get('job_id'), name)
        evidence = self._archive_install_evidence = {}
        self.archive_native_active = True
        approved = False
        try:
            yield evidence
            approved = (parent is getattr(self, 'active_job', None) and expected[0] and name
                        and parent.get('action') in ('install_archive', 'update_archive')
                        and (parent.get('job_id'), parent['params'].get('name')) == expected
                        and evidence.get('fomod_accepted') == expected)
        finally:
            evidence.clear()
            if approved:
                evidence['fomod_approved_name'] = name
            self._archive_install_evidence = None
            self.archive_native_active = False
            self.installer_dialog = None
            self.installer_controls = {}

    def deliver_pending_quit(self):
        # A new nested event loop can drop an application Quit event.
        # Let the application handle just that event before an archive rearm.
        app = QApplication.instance()
        if app is not None:
            QApplication.sendPostedEvents(app, QEvent.Type.Quit)

    def wait_until(self, predicate, timeout_ms):
        """Pump Qt events while the current bridge operation remains busy."""
        if predicate():
            return True
        loop = QEventLoop()
        poll = QTimer()
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        result, errors = [False], []

        def check():
            try:
                result[0] = bool(predicate())
            except Exception as error:
                errors.append(error)
            if result[0] or errors:
                loop.quit()

        poll.timeout.connect(check)
        try:
            poll.start(50)
            deadline.start(timeout_ms)
            loop.exec()
        finally:
            poll.stop()
            deadline.stop()
        if errors:
            raise errors[0]
        return result[0]

    def refresh_sync(self):
        """Wait for MO2's documented asynchronous refresh without blocking Qt events."""
        import time

        # Do not pump an unrelated Qt event loop between a caller's final
        # authorization and refresh(True), which can itself save profile data.
        phase = 'before_request'
        try:
            started = time.monotonic()
            self.wait_for_native_idle(wait=False, started=started)
            authorize = getattr(getattr(self, 'ops', None), 'refresh_authority', None)
            if authorize is not None:
                authorize()
            if time.monotonic() >= started + 15:
                raise RuntimeError('MO2 refresh preflight timed out before the request.')
            phase = 'request'
            self._refresh_pending = True
            try:
                self.organizer.refresh(True)
                phase = 'completion'
                self.wait_for_native_refresh(require_rebuild=True, started=started)
            finally:
                self._refresh_pending = False
            phase = 'after_completion'
            self.wait_for_native_idle(wait=False, started=started)
        except Exception as error:
            error.bridge_failure = {**getattr(error, 'bridge_failure', {}), 'refresh_phase': phase}
            raise

    def wait_for_native_idle(self, *, wait=True, started=None):
        import time

        # OrganizerCore::refreshDirectoryStructure discards overlapping work.
        # A queued callback can itself start another rebuild. Require an
        # immediate callback, not just a disconnected subscription.
        # Core clears its busy flag before callbacks and refreshLists.
        # Keep nested reads and refreshes out until the native stack returns.
        if getattr(self, '_refresh_pending', False):
            raise RuntimeError('A bridge refresh is still in progress.')
        if started is None:
            started = time.monotonic()
        if wait:
            self._refresh_pending = True
            try:
                if not self.wait_for_native_refresh(started=started):
                    return
            finally:
                self._refresh_pending = False
        idle = []
        queued = self.organizer.onNextRefresh(lambda: idle.append(True), True)
        if queued is not False or idle != [True]:
            raise RuntimeError('MO2 started another refresh. Inspect live state before retrying.')
        now = time.monotonic()
        if now >= started + 15:
            error = RuntimeError('MO2 refresh timed out during idle confirmation. Inspect the job before retrying.')
            error.bridge_failure = {'refresh_wait': {'outcome': 'timeout', 'budget_ms': 15000,
                'elapsed_ms': int((now - started) * 1000), 'queued': False,
                'callback_observed': True, 'timer_fired': False, 'early_wakes': 0}}
            raise error

    def wait_for_native_refresh(self, *, require_rebuild=False, started=None):
        from math import ceil
        import time

        if started is None:
            started = time.monotonic()
        limit = started + 15
        loop = queued = None
        callback_at = first_wake = None
        early_wakes = 0
        expired = stalled = False

        def check_time():
            nonlocal outcome
            now = time.monotonic()
            if expired or now >= limit:
                outcome = 'timeout'
                raise RuntimeError('MO2 refresh timed out. Inspect live state before retrying.')
            if getattr(self, 'stopping', False):
                outcome = 'stopping'
                raise RuntimeError('MO2 stopped during refresh. Inspect the job before retrying.')
            return now

        def completed():
            nonlocal callback_at
            if callback_at is not None:
                return
            callback_at = time.monotonic()
            if loop is not None and not expired and not stalled:
                loop.quit()

        def wake():
            # A Qt timeout is a wakeup, not elapsed-time evidence. Rearm
            # inside the same loop. Never re-enter it after an outside quit.
            nonlocal first_wake, early_wakes, expired, stalled
            if loop is None or callback_at is not None or expired or stalled:
                return
            now = time.monotonic()
            if first_wake is None:
                first_wake = now
            if now >= limit:
                expired = True
            elif early_wakes < 32:
                early_wakes += 1
                try:
                    timeout.start(ceil((limit - now) * 1000))
                    return
                except Exception:
                    # Do not let a Python exception escape a Qt slot.
                    stalled = True
            else:
                stalled = True
            loop.quit()

        outcome = 'subscription_failed'
        try:
            check_time()
            queued = bool(self.organizer.onNextRefresh(completed, True))
            check_time()
            if callback_at is not None:
                if queued:
                    outcome = 'inconsistent_callback'
                    raise RuntimeError('MO2 reported an inconsistent refresh callback.')
                if require_rebuild:
                    outcome = 'immediate_idle'
                    raise RuntimeError('Could not observe the requested MO2 rebuild. Inspect the job before retrying.')
                return False
            if not queued:
                outcome = 'callback_unavailable'
                raise RuntimeError('MO2 refresh callback is unavailable. Inspect live state before retrying.')
            outcome = 'wait_failed'
            loop = QEventLoop()
            timeout = QTimer()
            timeout.setSingleShot(True)
            timeout.timeout.connect(wake)
            exit_code = None
            try:
                timeout.start(ceil((limit - check_time()) * 1000))
                check_time()
                if callback_at is None and not stalled:
                    exit_code = loop.exec()
            finally:
                # A late callback must not hold or signal a completed event loop.
                loop = None
                timeout.stop()
                timeout = None
            # A callback runs before refreshLists on the native stack. It
            # and the return to Python both have to beat the same deadline.
            check_time()
            if stalled:
                outcome = 'timer_unreliable'
                raise RuntimeError('MO2 refresh timer could not sustain the wait. Inspect the job before retrying.')
            if callback_at is None or (type(exit_code) is int and exit_code != 0):
                outcome = 'loop_exited'
                raise RuntimeError('MO2 refresh wait ended before confirmation. Inspect the job before retrying.')
            return True
        except Exception as error:
            loop = None
            details = {'outcome': outcome, 'elapsed_ms': int((time.monotonic() - started) * 1000),
                       'budget_ms': 15000, 'queued': queued, 'callback_observed': callback_at is not None,
                       'timer_fired': first_wake is not None, 'early_wakes': early_wakes}
            if callback_at is not None:
                details['callback_ms'] = int((callback_at - started) * 1000)
            if first_wake is not None:
                details['first_timer_ms'] = int((first_wake - started) * 1000)
            error.bridge_failure = {**getattr(error, 'bridge_failure', {}), 'refresh_wait': details}
            raise

    def start(self, main_window):
        if (self.owner_error is not None or self.stopping or self.server is not None
                or self.start_retry_pending or self.start_disabled):
            return
        try:
            if not self.quit_connected:
                QApplication.instance().aboutToQuit.connect(self.stop)
                self.quit_connected = True
            if not self.isActive():
                self.start_disabled = True
                self.start_failed = False
                self.update_connection_label()
                return
            self.start_connection(main_window)
        except Exception as error:
            self.start_failed = True
            self.record_connection_error('startup', error)
            if not self.start_retry_used:
                self.start_retry_used = True
                self.start_retry_pending = True
                try:
                    QTimer.singleShot(500, lambda: self.retry_start(main_window))
                except Exception as retry_error:
                    self.start_retry_pending = False
                    self.record_connection_error('startup', retry_error)
        else:
            self.start_failed = False
        self.update_connection_label()

    def retry_start(self, main_window):
        self.start_retry_pending = False
        self.start(main_window)

    def record_connection_error(self, phase, error):
        try:
            write_json(self.data / (phase + '-error.json'), {
                'error': f'{type(error).__name__}: {error}', 'time': time.time(),
            })
        except OSError:
            # A failed diagnostic write must not mask a startup or shutdown error.
            pass

    def retire_session(self, token):
        try:
            remove_owned_session(self.data, token)
        except (OSError, RuntimeError, ValueError) as error:
            # If ownership cannot be checked, preserve the publication.
            self.record_connection_error('shutdown', error)

    def start_connection(self, main_window):
        self.token = secrets.token_urlsafe(48)
        self.main_window = main_window
        self.ops.plugin_window = main_window
        try:
            with ExitStack() as pending:
                nexus = NexusDownloads(self.organizer, self.data, window=main_window,
                                       wait_until=self.wait_until, read_blocked=lambda: bool(self.ops.running))
                pending.callback(nexus.close)
                nexus.report_job_phase = lambda phase: self.jobs.report_phase(getattr(self, 'active_job', None), phase)
                nexus.disk_work = getattr(self.ops, 'disk_work', None)
                server = LocalTransport(self, main_window)
                pending.callback(server.close)
                timers = []
                for purpose, callback in (('dispatch', self.tick), ('observation', self.service_active_work)):
                    timer = QTimer(main_window)
                    pending.callback(timer.deleteLater)
                    pending.callback(timer.stop)
                    timer.timeout.connect(callback)
                    timer.start(100)
                    if not timer.isActive():
                        raise RuntimeError(f'Bridge {purpose} timer did not start')
                    timers.append(timer)
                if self.stopping or not self.isActive():
                    raise RuntimeError('Bridge disabled during startup')
                self.ops.nexus, self.server = nexus, server
                self.timer, self.observation_timer = timers
                pending.callback(self.retire_session, self.token)
                publish_session(self.data, {
                    'version': VERSION, 'host': '127.0.0.1', 'port': server.server_port, 'token': self.token,
                    'mo2_path': str(Path(__file__).resolve().parents[2]),
                })
                self.connection_resources = pending.pop_all()
        except BaseException:
            self.ops.nexus, self.server, self.timer, self.token = None, None, None, ''
            self.observation_timer = None
            raise

    def get_job(self, job_id):
        if not isinstance(self.jobs, JobStore):
            self.jobs = JobStore(self.data, self.jobs)
        job = self.jobs.get(job_id)
        if not job:
            return None
        result = public_job(job, clock=self.jobs.clock)
        # This is a live capability, never a persisted claim. If it disappears
        # the caller can immediately resume its legacy installer helper.
        if (result.get('status') == 'running' and result.get('action') in ('install_archive', 'update_archive')
                and job is getattr(self, 'active_job', None) and self.busy and not self.stopping):
            try:
                timer = getattr(self, 'observation_timer', None)
                if timer is not None and timer.isActive() is True:
                    result['quick_install_observer'] = True
            except RuntimeError:
                pass  # The Qt timer has already been destroyed.
        return result

    def fail_job(self, job, error, *, phase, changes_may_have_occurred=False):
        details = getattr(error, 'bridge_failure', None)
        failure = dict(details) if isinstance(details, dict) else {}
        failure.setdefault('message', str(error))
        failure.setdefault('error_type', type(error).__name__)
        failure.setdefault('phase', phase)
        failure.setdefault('changes_may_have_occurred', changes_may_have_occurred)
        failure.update(job_id=job['job_id'], pending=False)
        recovery = failure.get('recovery_details')
        if (isinstance(recovery, dict) and recovery.get('stage') == 'verify-installed-archive'
                and failure['changes_may_have_occurred']):
            failure['next_read_only_check'] = {'tool': 'mo2_job', 'params': {'job_id': job['job_id']}}
        job.update(status='failed', error=f'{type(error).__name__}: {error}', failure=failure)

    def audit_skse_event(self, event):
        # Use the existing diagnostic stream. These bounded records are
        # historical evidence only and are never read back into the guard.
        append_audit(getattr(self, 'audit_data', self.data), {
            'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'job_id': None, 'action': 'skse_launch_tracking',
            'status': event['event'], 'backup_id': None, 'error': None, 'failure': None,
            'process_id': os.getpid(), 'monotonic_ns': time.monotonic_ns(), 'tracking': event,
        })

    def audit_job(self, job):
        # Completion can turn an oversized read into a failure. Only omit
        # successful reads after applying the store's retention limits.
        completed_read = job.get('_mutation') is False and job['status'] == 'done'
        if completed_read:
            self.jobs.complete(job)
            if job['status'] == 'done':
                return
        failure = job.get('failure', {})
        try:
            append_audit(getattr(self, 'audit_data', self.data), {
                'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'job_id': job['job_id'],
                'action': job['action'], 'status': job['status'], 'error': job.get('error'),
                'backup_id': failure.get('backup_id') or job.get('result', {}).get('backup_id'),
                'failure': failure or None,
            })
            job['audit_recorded'] = True
        except Exception as error:
            # Logging must not replace an already completed operation's outcome.
            warning = {'audit_recorded': False, 'audit_error': f'{type(error).__name__}: {error}'}
            job.update(warning)
            if failure:
                failure.update(warning)
            if job['status'] == 'done' and isinstance(job.get('result'), dict):
                job['result'] = dict(job['result'], **warning)
        finally:
            if completed_read:
                # A retention refusal gained audit fields after completion.
                with self.jobs.lock:
                    job.pop('_retained_size', None)
                    self.jobs.prune()
            elif isinstance(self.jobs, JobStore):
                self.jobs.complete(job)

    def enqueue(self, request):
        if not isinstance(request, dict):
            raise ValueError('Request must be a JSON object')
        action, params = request.get('action'), request.get('params', {})
        job_id = request.get('request_id', uuid.uuid4().hex)
        if (not isinstance(job_id, str) or not 1 <= len(job_id) <= 80
                or not job_id.replace('-', '').isascii() or not job_id.replace('-', '').isalnum()):
            raise ValueError('Invalid request ID')
        if not isinstance(action, str) or not isinstance(params, dict):
            raise ValueError('Invalid request structure')
        if message := removed_action_message(action):
            raise RemovedActionError(message)
        params = json.loads(json.dumps(params, ensure_ascii=False, allow_nan=False))
        if not isinstance(self.jobs, JobStore):
            self.jobs = JobStore(self.data, self.jobs)
        with self.jobs.lock:
            previous = self.jobs.lookup(job_id, action, params)
            if previous is not None:
                receipt = {'job_id': job_id, 'status': previous['status']}
                if previous.get('recovery_required'):
                    receipt.update(recovery_required=True, message=previous['message'])
                return receipt
            # Keep exact replay and receipt lookup available to existing
            # clients. Refuse even immediate installer actions before reserve.
            try:
                enabled = not getattr(self, 'stopping', False) and self.isActive()
            except Exception:
                raise WritePermissionDenied('Could not verify the bridge setting. Nothing was submitted.') from None
            if not enabled:
                raise WritePermissionDenied('The bridge connection is disabled or stopping. Nothing was submitted.')
            mutation = action in WRITE_ACTIONS or action == 'installer_choose'
            if mutation and self.disable_epoch:
                raise WritePermissionDenied('Launch tracking was interrupted. Close games and tools and restart MO2. '
                                            'Nothing was submitted.')
            if mutation and self.organizer.pluginSetting(self.name(), 'allow_changes') is not True:
                raise WritePermissionDenied('Changes are disabled in MO2 Codex Bridge settings. Nothing was submitted.')
            if action == 'remove_mod' and self.organizer.pluginSetting(self.name(), 'allow_permanent_removal') is not True:
                raise WritePermissionDenied('Permanent mod removal is disabled in MO2 Codex Bridge settings. Nothing was submitted.')
            immediate = action in {'installer_state', 'installer_choose'}
            if not immediate and self.pending.full():
                raise SubmissionQueueFull('Bridge request queue is full. Nothing was submitted. Wait for the queue to drain before retrying.')
            job = {'job_id': job_id, 'action': action, 'params': params, '_epoch': self.disable_epoch,
                   'created': time.monotonic(), 'status': 'running' if immediate else 'queued'}
            # A persisted mutation claim precedes any native action or enqueue.
            self.jobs.reserve(job, mutation=mutation)
            if immediate:
                try:
                    result = dialogs.state(self) if action == 'installer_state' else dialogs.choose(self, params)
                    job.update(status='done', result=result)
                except Exception as error:
                    self.fail_job(job, error, phase='installer_control',
                                  changes_may_have_occurred=action == 'installer_choose')
                self.audit_job(job)
                return {'job_id': job_id, 'status': job['status']}
            try:
                self.pending.put_nowait(job_id)
            except queue.Full:
                self.fail_job(job, RuntimeError('Bridge queue filled before execution'), phase='queued')
                self.audit_job(job)
                raise
            return {'job_id': job_id, 'status': 'queued'}

    def service_active_work(self):
        # Qt cannot recursively deliver the dispatch timer while its own
        # slot waits in a nested MO2 event loop. This timer never runs jobs.
        if self.stopping:
            return
        self.ops.running.poll()
        listings = getattr(self.ops, 'recovery_history_listings', None)
        if listings is not None:
            listings.prune()
        # A nested Qt loop can deliver this timer during a page. Do not close
        # its iterator while dispatch still owns it.
        if not self.busy:
            scans = getattr(self.ops, 'conflict_scans', None)
            if scans is not None:
                scans.prune()
        if self.busy and self.archive_native_active and self.connection_allows_write():
            dialogs.accept_quick_install(self)

    def tick(self):
        if self.busy or getattr(self, 'stopping', False):
            return
        try:
            job_id = self.pending.get_nowait()
        except queue.Empty:
            return
        job = self.jobs[job_id]
        if time.monotonic() - job['created'] > 60:
            self.fail_job(job, RuntimeError('Queued request expired without execution'), phase='queued')
            self.audit_job(job)
            return
        operation_started = False
        job['status'] = 'running'
        self.busy = True
        self.active_job = job
        finish_phase = getattr(self.jobs, 'finish_phase', lambda job: None)
        try:
            refresh = getattr(self, '_tool_refresh', None)
            if refresh is not None and job['action'] not in _REFRESH_INDEPENDENT:
                # Core can show a modal error while rebuilding an empty
                # plugin list, after its directory busy flag has cleared.
                # Preserve the pending observation through that nested loop.
                if QApplication.activeModalWidget() is not None:
                    raise RuntimeError('Close the MO2 dialog before checking refreshed lists after tool exit.')
                # A nonmodal Qt event loop can also run this timer inside
                # the core callbacks or the subsequent refreshLists pass.
                # MO2 normally dispatches from QApplication.exec (level 1).
                timer = getattr(self, 'timer', None)
                if timer is not None and timer.thread().loopLevel() > 1:
                    raise RuntimeError('MO2 is still processing events after tool exit. '
                                       'Check the refreshed lists when MO2 returns to its main window.')
                # The first list-dependent read can guide the next change.
                # Wait once even if the caller never requests a snapshot.
                self.wait_for_native_idle()
                if self.stopping or self._tool_refresh is not refresh:
                    raise RuntimeError('MO2 changed during the post-tool refresh. Inspect state before retrying.')
                self._tool_refresh = None
            if job['action'] == 'inspect_staged_update':
                self.active_staged_inspection = Event()
            if not self.isActive():
                raise RuntimeError('The connection is disabled in MO2 settings')
            if job.get('_epoch', 0) != self.disable_epoch:
                raise RuntimeError('The bridge was disabled while this request was queued. Nothing was executed.')
            if job['action'] in WRITE_ACTIONS:
                if self.disable_epoch:
                    raise RuntimeError('Close games and tools and restart MO2 after re-enabling the bridge')
                if self.organizer.pluginSetting(self.name(), 'allow_changes') is not True:
                    raise RuntimeError('Changes are disabled in MO2 Codex Bridge settings')
                if QApplication.activeModalWidget() is not None:
                    raise RuntimeError('Close the current MO2 dialog before modifying mods')
            elif (job['action'] == 'read_config' and job['params'].get('scope') == 'profile'
                  and QApplication.activeModalWidget() is not None):
                raise RuntimeError('Close the current MO2 dialog before inspecting saved profile settings')
            operation_started = True
            result = self.ops.dispatch(job['action'], job['params'])
            if (job['action'] == 'update_archive' or
                    (job['action'] == 'set_mod_active' and result.get('plugin_lists_verified') is False)):
                result['job_id'] = job['job_id']
            finish_phase(job)
            job.update(status='done', result=result)
        except Exception as error:
            finish_phase(job)
            self.fail_job(job, error, phase='operation' if operation_started else 'preflight',
                          changes_may_have_occurred=operation_started and job['action'] in WRITE_ACTIONS)
        finally:
            self.active_staged_inspection = None
            self.busy = False
            self.active_job = None
            self.audit_job(job)

    def finish_revoked_queue(self):
        # A normal disable drains via tick. If MO2 closes first, preserve
        # definite refusals for durable queued writes, never the active job.
        while True:
            try:
                job_id = self.pending.get_nowait()
            except queue.Empty:
                return
            job = self.jobs.get(job_id)
            if job and job['status'] == 'queued' and job.get('_mutation'):
                self.fail_job(job, RuntimeError('Bridge disabled before execution'), phase='queued')
                self.audit_job(job)

    def stop(self):
        if self.stopping:
            return
        self.stopping = True
        self.update_connection_label()
        self.archive_native_active = False
        self.start_retry_pending = False
        self.ops.nexus, self.server, self.timer, self.token = None, None, None, ''
        self.observation_timer = None
        resources, self.connection_resources = self.connection_resources, None
        try:
            with ExitStack() as cleanup:
                if self.disable_epoch:
                    cleanup.callback(self.finish_revoked_queue)
                if resources is not None:
                    cleanup.callback(resources.close)
                scans = getattr(self.ops, 'conflict_scans', None)
                if scans is not None:
                    cleanup.callback(scans.close)
                listings = getattr(self.ops, 'recovery_history_listings', None)
                if listings is not None:
                    cleanup.callback(listings.close)
                cleanup.callback(self.ops.archive_verifier.close)
        except Exception as error:
            self.record_connection_error('shutdown', error)
