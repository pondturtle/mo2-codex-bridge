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
from .common import VERSION, write_json
from .operations import Operations, WRITE_ACTIONS
from .session_file import acquire_bridge_owner, publish_session, remove_owned_session
from .transport import LocalTransport
from .job_store import JobStore, SubmissionQueueFull, WritePermissionDenied, public_job
from .running_apps import RunningApplications
from .nexus_downloads import NexusDownloads
from . import dialogs


class BridgePlugin(mobase.IPluginTool):
    def __init__(self):
        super().__init__()
        self.jobs = {}
        self.pending = queue.Queue(maxsize=64)
        self.busy = False
        self.active_staged_inspection = None
        self.active_cleanup_preview = None
        self.archive_native_active = False
        self.stopping = False
        self.server = None
        self.timer = None
        self.observation_timer = None
        self.token = ''
        self.owner_error = None
        self.connection_resources = None
        self.connection_label = None
        self.quit_connected = False
        self.start_retry_used = False
        self.start_retry_pending = False
        self.start_failed = False
        self.dialog = None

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
        value = self.organizer.pluginSetting(self.name(), 'enabled')
        return True if value is None else bool(value)

    def settings(self):
        return [mobase.PluginSetting('enabled', 'Enable the local Codex connection', True),
                mobase.PluginSetting('allow_changes', 'Allow Codex to change mods and configuration', True),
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
                              archive_prepare_rearm=self.deliver_pending_quit)
        self.ops.write_policy_guard = self.before_native_write
        self.ops.removal_policy_guard = lambda: organizer.pluginSetting(self.name(), 'allow_permanent_removal')
        self.ops.archive_installer = self.archive_installer
        self.jobs = JobStore(self.data)
        self.ops.link_job_backup = lambda backup: self.jobs.link_backup(self.active_job, backup)
        self.ops.recovery_job = lambda job_id: self.jobs.get(job_id)
        self.ops.report_job_phase = lambda phase: self.jobs.report_phase(getattr(self, 'active_job', None), phase)
        self.ops.staged_inspection_interruption = lambda: self.active_staged_inspection
        self.ops.cleanup_preview_interruption = lambda: self.active_cleanup_preview
        try:
            mo2_version = organizer.appVersion().displayString()
        except Exception:
            mo2_version = None
        self.ops.running = RunningApplications(on_skse_event=self.audit_skse_event, mo2_version=mo2_version)
        self.ops.running.managed_game = lambda: organizer.managedGame()
        self.ops.running.mods_path = lambda: organizer.modsPath()
        self.ops.running.game_data_path = lambda: organizer.managedGame().dataDirectory().absolutePath()
        self.ops.job_retention = self.jobs.describe
        try:
            about = organizer.onAboutToRun(self.before_run)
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
            label = QLabel('Codex can inspect and manage this MO2 while it stays open.\n'
                           'Configuration changes and ordering changes are backed up.\n'
                           'Close games and other MO2 tools before making changes.')
            label.setWordWrap(True)
            layout.addWidget(label)
            allowed = QCheckBox('Allow changes to mods and configuration')
            allowed.setChecked(self.organizer.pluginSetting(self.name(), 'allow_changes') is True)
            if self.owner_error is None:
                allowed.toggled.connect(lambda checked: self.organizer.setPluginSetting(self.name(), 'allow_changes', checked))
            else:
                allowed.setEnabled(False)
            layout.addWidget(allowed)
            removal = QCheckBox('Allow permanent mod removal')
            removal.setToolTip('Removal requires both settings. Restoring removed files requires your own backup.')
            removal.setChecked(self.organizer.pluginSetting(self.name(), 'allow_permanent_removal') is True)
            if self.owner_error is None:
                removal.toggled.connect(lambda checked: self.organizer.setPluginSetting(
                    self.name(), 'allow_permanent_removal', checked))
            else:
                removal.setEnabled(False)
            layout.addWidget(removal)
            self.connection_label = QLabel()
            layout.addWidget(self.connection_label)
            close = QPushButton('Close')
            close.clicked.connect(self.dialog.close)
            layout.addWidget(close)
        self.update_connection_label()
        self.dialog.show()
        self.dialog.raise_()

    def update_connection_label(self):
        if self.connection_label is None:
            return
        if self.owner_error is not None:
            status = 'Connection unavailable. ' + self.owner_error
        elif self.server is not None:
            status = 'Connection ready'
        elif self.start_retry_pending:
            status = 'Connection unavailable. Retrying once.'
        elif self.start_failed:
            status = 'Connection unavailable. Check startup-error.json in the bridge data folder.'
        else:
            status = 'Connection unavailable'
        self.connection_label.setText(status)

    def before_run(self, executable, *args):
        # A nested native dialog/event loop must not launch a game in the
        # middle of a bridge mutation. Read-only verification can yield.
        inspection = getattr(self, 'active_staged_inspection', None) if self.busy else None
        preview = getattr(self, 'active_cleanup_preview', None) if self.busy else None
        if self.busy:
            active_job = getattr(self, 'active_job', None) or {}
            nexus_read_wait = (active_job.get('action') in {'nexus_find_archive', 'nexus_download_status'}
                               and getattr(getattr(self.ops, 'disk_work', None), 'recheck_active', False))
            if getattr(self, 'stopping', False) or (inspection is None and preview is None and not nexus_read_wait):
                return False
        if self.ops.nexus is not None:
            self.ops.nexus.cancel_archive_reads()
        self.ops.running.starting(str(executable))
        if inspection is not None:
            inspection.set()
        if preview is not None:
            preview.set()
        return True

    def finished_run(self, executable, *args):
        self.ops.running.finished(str(executable), args[0] if args else None)

    def select_profile(self, name):
        combo = self.main_window.findChild(QComboBox, 'profileBox')
        if combo is None or combo.findText(name) < 0:
            raise ValueError('MO2 profile selector does not contain this profile')
        combo.setCurrentIndex(combo.findText(name))

    def before_native_write(self):
        if self.stopping or not self.isActive():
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
        self.archive_native_active = True
        try:
            yield
        finally:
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
        loop = QEventLoop()
        done = [False]
        timeout = QTimer()
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        self.organizer.refresh(True)

        def completed():
            done[0] = True
            loop.quit()

        self.organizer.onNextRefresh(completed, True)
        if not done[0]:
            timeout.start(15000)
            loop.exec()
        timeout.stop()
        if not done[0]:
            raise RuntimeError('MO2 refresh timed out. Inspect live state before retrying.')

    def start(self, main_window):
        if self.owner_error is not None or self.stopping or self.server is not None or self.start_retry_pending:
            return
        try:
            if not self.quit_connected:
                QApplication.instance().aboutToQuit.connect(self.stop)
                self.quit_connected = True
            if not self.isActive():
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
        return public_job(job, clock=self.jobs.clock) if job else None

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
            if isinstance(self.jobs, JobStore):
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
            mutation = action in WRITE_ACTIONS or action == 'installer_choose'
            if mutation and self.organizer.pluginSetting(self.name(), 'allow_changes') is not True:
                raise WritePermissionDenied('Changes are disabled in MO2 Codex Bridge settings. Nothing was submitted.')
            if action == 'remove_mod' and self.organizer.pluginSetting(self.name(), 'allow_permanent_removal') is not True:
                raise WritePermissionDenied('Permanent mod removal is disabled in MO2 Codex Bridge settings. Nothing was submitted.')
            immediate = action in {'installer_state', 'installer_choose'}
            if not immediate and self.pending.full():
                raise SubmissionQueueFull('Bridge request queue is full. Nothing was submitted. Wait for the queue to drain before retrying.')
            job = {'job_id': job_id, 'action': action, 'params': params,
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
        if self.busy and self.archive_native_active:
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
            if job['action'] == 'inspect_staged_update':
                self.active_staged_inspection = Event()
            elif job['action'] == 'preview_recovery_cleanup':
                self.active_cleanup_preview = Event()
            if not self.isActive():
                raise RuntimeError('The connection is disabled in MO2 settings')
            if job['action'] in WRITE_ACTIONS:
                if self.organizer.pluginSetting(self.name(), 'allow_changes') is not True:
                    raise RuntimeError('Changes are disabled in MO2 Codex Bridge settings')
                if QApplication.activeModalWidget() is not None:
                    raise RuntimeError('Close the current MO2 dialog before modifying mods')
            operation_started = True
            result = self.ops.dispatch(job['action'], job['params'])
            if job['action'] == 'update_archive':
                result['job_id'] = job['job_id']
            finish_phase(job)
            job.update(status='done', result=result)
        except Exception as error:
            finish_phase(job)
            self.fail_job(job, error, phase='operation' if operation_started else 'preflight',
                          changes_may_have_occurred=operation_started and job['action'] in WRITE_ACTIONS)
        finally:
            self.active_staged_inspection = None
            self.active_cleanup_preview = None
            self.busy = False
            self.active_job = None
            self.audit_job(job)

    def stop(self):
        if self.stopping:
            return
        self.stopping = True
        self.archive_native_active = False
        self.start_retry_pending = False
        self.ops.nexus, self.server, self.timer, self.token = None, None, None, ''
        self.observation_timer = None
        resources, self.connection_resources = self.connection_resources, None
        try:
            with ExitStack() as cleanup:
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
