"""Command-line and reusable client for an already-running MO2."""
import argparse
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from mo2_codex_bridge.common import MAX_REQUEST_BYTES, WRITE_ACTION_NAMES, removed_action_message, unique_settings


MUTATING_ACTIONS = frozenset(WRITE_ACTION_NAMES)
_QUICK_INSTALL_PROBE_INTERVAL = 0.75


class BridgeOperationError(RuntimeError):
    """A failed or uncertain operation with enough information to recover it."""
    def __init__(self, failure):
        self.failure = dict(failure)
        self.bridge_failure = self.failure
        self.job_id = self.failure.get('job_id')
        self.backup_id = self.failure.get('backup_id')
        message = self.failure['message']
        references = [f'{key}={self.failure[key]}' for key in ('job_id', 'backup_id') if self.failure.get(key)]
        if references:
            message += ' (' + ', '.join(references) + ')'
        if self.failure.get('pending'):
            message += '. Query this job ID; do not submit a duplicate operation.'
        super().__init__(message)


class BridgePendingError(BridgeOperationError):
    """A submission or receipt is uncertain and the original job may still run."""


class BridgeJobNotFoundError(BridgeOperationError):
    """The bridge has no status record for this job ID."""


class BridgePreSendError(RuntimeError):
    """No request bytes were sent on this attempt."""


class _BridgeConnectRefusedError(BridgePreSendError):
    """The local TCP connection was refused before the request was sent."""


class _LocalHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        try:
            super().connect()
        except OSError as error:
            if isinstance(error, ConnectionRefusedError) or getattr(error, 'winerror', None) == 10061:
                raise _BridgeConnectRefusedError(
                    'MO2 bridge refused the local connection. Nothing was submitted on this attempt.'
                ) from None
            raise


class _LocalHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, request):
        return self.do_open(_LocalHTTPConnection, request)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # A redirect follows an HTTP response. A refusal at its target would
        # say nothing about whether the original bridge received the job.
        return None


class BridgeHTTPError(RuntimeError):
    def __init__(self, message, status, *, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


def failure_details(error):
    details = getattr(error, 'bridge_failure', None)
    result = dict(details) if isinstance(details, dict) else {}
    result.setdefault('message', str(error))
    result.setdefault('error_type', type(error).__name__)
    return result


def _check_action(action):
    if message := removed_action_message(action):
        raise BridgeOperationError({'message': message, 'error_code': 'action_removed', 'action': action,
                                    'phase': 'preflight', 'attempt_sent': False, 'attempt_submitted': False,
                                    'pending': False, 'changes_may_have_occurred': False})


def valid_request_id(value):
    return (isinstance(value, str) and 1 <= len(value) <= 80
            and value.isascii() and value.replace('-', '').isalnum())


def checked_job(job, job_id, action=None):
    """Bind the public envelope before using any payload, including installer hints."""
    def invalid():
        # Never pass another job's data, backup or error text through to the caller.
        raise BridgePendingError(dict(
            message='Invalid job response. The original outcome is unknown. Do not resubmit.',
            error_type='InvalidJobResponse', phase='poll', outcome='unknown',
            job_id=job_id, pending=True, changes_may_have_occurred=action is None or action in MUTATING_ACTIONS))

    if not isinstance(job, dict) or job.get('job_id') != job_id:
        invalid()
    # Older records may omit action or completion. A supplied identity must agree.
    reported = job.get('action', action)
    if ('action' in job and (not isinstance(reported, str) or not reported.strip())
            or action is not None and reported != action):
        invalid()
    status = job.get('status')
    if 'completion' in job:
        summary = job['completion']
        if (status not in ('done', 'failed') or not isinstance(summary, dict)
                or reported is not None and summary.get('requested', reported) != reported):
            invalid()
    recovery = job.get('recovery_required', False)
    expected_pending = status not in ('done', 'failed')
    if type(recovery) is not bool or job.get('pending', expected_pending) is not expected_pending:
        invalid()
    if status == 'done':
        result = job.get('result')
        # Staged inspection and resume can legitimately refer to a different
        # job in their payload. Only bind IDs the plugin sets on its own result.
        if (recovery or not isinstance(result, dict) or 'failure' in job or 'error' in job
                or reported in ('set_mod_active', 'update_archive') and result.get('job_id', job_id) != job_id):
            invalid()
    elif status == 'failed':
        failure = job.get('failure', {})
        if (recovery or 'result' in job or not isinstance(failure, dict)
                or not isinstance(job.get('error', ''), str)
                or failure.get('job_id', job_id) != job_id or failure.get('pending', False) is not False
                or not isinstance(failure.get('message', job.get('error')), str)):
            invalid()
    else:
        if 'result' in job or 'error' in job or 'failure' in job:
            invalid()
        if recovery:
            if status not in ('unknown', 'running') or not isinstance(job.get('message', ''), str):
                invalid()
            if status == 'running' or 'pending' not in job:
                # Legacy interrupted jobs may still say running. Surface their
                # recovery warning, but never treat them as live installer work.
                if action is None and reported is not None:
                    invalid()
                raise BridgePendingError(dict(
                    job_id=job_id, pending=True, outcome='unknown', recovery_required=True,
                    backup_id=job.get('backup_id'), error_type='RecoveryRequired', phase='receipt_recovery',
                    message=job.get('message', 'Inspect the original receipt. Do not resubmit.'),
                    changes_may_have_occurred=True))
        elif status not in ('queued', 'running'):
            invalid()
    return job


def _matches_installation(selected, declared):
    # The plugin publishes its resolved installation path. Never resolve an
    # arbitrary path from the session or treat a matching profile as proof.
    if declared == str(selected):
        return True
    if not isinstance(declared, str) or '\0' in declared:
        return False
    folder = Path(declared)
    if folder != selected:
        return False
    # Windows path equality alone can conflate case-sensitive directories.
    try:
        return folder.samefile(selected)
    except (OSError, ValueError):
        return False


class BridgeClient:
    def __init__(self, mo2_path=None):
        self.mo2 = None
        use_config = mo2_path is None
        try:
            if use_config:
                mo2_path = os.environ.get('MO2_PATH') or None
            if mo2_path is None:
                config = Path.home() / '.mo2-codex-bridge' / 'config.json'
                try:
                    raw = config.read_text(encoding='utf-8-sig')
                except FileNotFoundError:
                    self._config_error = ('Bridge config.json is missing. Verify the absolute MO2 folder. '
                                          'Use setup.py --mo2 <MO2-folder> or supply --mo2 / MO2_PATH.')
                    return
                settings = json.loads(raw, object_pairs_hook=unique_settings)
                mo2_path = settings.get('mo2_path') if isinstance(settings, dict) else None
            # Never resolve an inherited installation against a chat's directory.
            if use_config and (not isinstance(mo2_path, str) or '\0' in mo2_path
                               or not Path(mo2_path).expanduser().is_absolute()):
                raise ValueError('Invalid mo2_path')
            # A blank explicit override must not fall through to another installation.
            if isinstance(mo2_path, str) and (not mo2_path.strip() or '\0' in mo2_path):
                raise ValueError('Invalid MO2 folder')
            selected = Path(mo2_path).expanduser()
            if selected.is_symlink() or (hasattr(selected, 'is_junction') and selected.is_junction()):
                self._config_error = 'Linked MO2 installations are unsupported. Verify the actual MO2 folder.'
                return
            self.mo2 = selected.resolve()
        except (OSError, ValueError, RuntimeError):
            # MCP initialization and tool discovery work even with broken local settings.
            self._config_error = ('Invalid or unreadable bridge configuration. Check --mo2, MO2_PATH or mo2_path '
                                  'in config.json. Verify the absolute MO2 folder. Preserve the file and '
                                  'registration and repair damaged settings before setup.')

    def request(self, endpoint, body=None):
        if self.mo2 is None:
            raise BridgePreSendError(self._config_error)
        session_path = self.mo2 / 'plugins/data/mo2_codex_bridge/session.json'
        try:
            session = json.loads(session_path.read_text(encoding='utf-8'), object_pairs_hook=unique_settings)
        except FileNotFoundError:
            raise BridgePreSendError('MO2 bridge is offline. Open MO2 with the bridge plugin installed.') from None
        except OSError:
            raise BridgePreSendError('Could not read the local bridge session.') from None
        except (ValueError, RecursionError):
            raise BridgePreSendError('Invalid local bridge session') from None
        if not isinstance(session, dict):
            raise BridgePreSendError('Invalid local bridge session')
        port, token = session.get('port'), session.get('token')
        if (session.get('host') != '127.0.0.1' or type(port) is not int or not 1 <= port <= 65535
                or not isinstance(token, str) or not token or not token.isascii()
                or not token.isprintable() or ' ' in token):
            raise BridgePreSendError('Invalid local bridge session')
        if not _matches_installation(self.mo2, session.get('mo2_path')):
            error = BridgePreSendError(
                'Cannot verify this session belongs to the selected MO2 installation. '
                'Check the MO2 folder and restart the intended instance with a compatible bridge.')
            error.bridge_failure = {'error_code': 'session_installation_unverified'}
            raise error
        try:
            payload = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
            if payload is not None and len(payload) > MAX_REQUEST_BYTES:
                error = BridgePreSendError(
                    f'The encoded JSON request is {len(payload)} bytes. The local bridge limit is '
                    f'{MAX_REQUEST_BYTES} bytes including JSON escaping and request fields.')
                error.bridge_failure = {'error_code': 'request_too_large', 'request_bytes': len(payload),
                                        'limit_bytes': MAX_REQUEST_BYTES}
                raise error
            request = urllib.request.Request(f"http://127.0.0.1:{port}{endpoint}", data=payload,
                                             headers={'Authorization': 'Bearer ' + token,
                                                      'Content-Type': 'application/json'})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalHTTPHandler(), _NoRedirect())
        except BridgePreSendError:
            raise
        except Exception:
            raise BridgePreSendError('Could not prepare the local bridge request.') from None

        # A transport failure can happen after the request reached MO2.
        try:
            with opener.open(request, timeout=10) as response:
                return json.load(response, object_pairs_hook=unique_settings)
        except urllib.error.HTTPError as error:
            try:
                payload = json.load(error, object_pairs_hook=unique_settings)
            except ValueError:
                payload = None
            finally:
                error.close()
            message = payload.get('error', str(error)) if isinstance(payload, dict) else str(error)
            raise BridgeHTTPError(message, error.code, payload=payload) from None
        except urllib.error.URLError:
            raise RuntimeError('Cannot reach MO2 bridge. Check its connection before retrying.') from None
        except TimeoutError:
            raise TimeoutError('MO2 is not answering yet; an installer may still be open') from None

    def _pending_error(self, error, job_id, action, phase):
        details = failure_details(error)
        related_id = details.get('job_id')
        if related_id and related_id != job_id:
            details['related_job_id'] = related_id
            if isinstance(error, BridgeJobNotFoundError):
                details['related_error_code'] = details.pop('error_code')
                details['related_http_status'] = details.pop('http_status')
                details.pop('outcome')
                details['message'] = 'The installer helper job status is unavailable. The original installation may still be running.'
        details.update(job_id=job_id, action=action, phase=phase, pending=True,
                       changes_may_have_occurred=action in MUTATING_ACTIONS)
        if isinstance(error, BridgeHTTPError):
            details['http_status'] = error.status
        return BridgePendingError(details)

    def _not_submitted_error(self, error, request_id, action, *, sent, refusal=None):
        details = failure_details(error)
        details.update(action=action, phase='submit' if sent else 'preflight',
                       attempt_sent=sent, attempt_submitted=False, pending=request_id is not None,
                       changes_may_have_occurred=request_id is not None and action in MUTATING_ACTIONS)
        if isinstance(error, BridgeHTTPError):
            details['http_status'] = error.status
        if refusal:
            details['error_code'] = refusal
        if request_id is None:
            return BridgeOperationError(details)
        details.update(
            job_id=request_id, outcome='unknown',
            message=(details['message'] + ' This attempt did not submit the operation. '
                     'The outcome of an earlier submission under this ID is unknown.'),
            next_read_only_check={'tool': 'mo2_job', 'params': {'job_id': request_id}},
        )
        return BridgePendingError(details)

    def submit(self, action, params=None, request_id=None):
        _check_action(action)
        if request_id is not None and not valid_request_id(request_id):
            error = ValueError('Invalid request ID. Use 1 to 80 ASCII letters, digits or hyphens, with at least one letter or digit.')
            raise self._not_submitted_error(error, None, action, sent=False)
        job_id = uuid.uuid4().hex if request_id is None else request_id
        try:
            receipt = self.request('/rpc', {'action': action, 'params': params or {}, 'request_id': job_id})
        except BridgePreSendError as error:
            raise self._not_submitted_error(error, request_id, action, sent=False) from None
        except BridgeHTTPError as error:
            payload = error.payload
            refusal = {403: 'write_permission_denied', 410: 'action_removed', 503: 'queue_full'}.get(error.status)
            if (refusal and isinstance(payload, dict) and payload.get('error_code') == refusal
                    and payload.get('request_id') == job_id and payload.get('submitted') is False):
                raise self._not_submitted_error(error, request_id, action, sent=True, refusal=refusal) from None
            if error.status == 403 and payload == {'error': 'Unauthorized local request'}:
                raise self._not_submitted_error(error, request_id, action, sent=True) from None
            # Unrecognized HTTP failures may occur after enqueue, or reference an existing ID.
            raise self._pending_error(error, job_id, action, 'submit') from None
        except Exception as error:
            raise self._pending_error(error, job_id, action, 'submit') from None
        if not isinstance(receipt, dict) or receipt.get('job_id') != job_id:
            raise self._pending_error(ValueError('Invalid submission receipt'), job_id, action, 'submit')
        return receipt

    def job(self, job_id):
        if not isinstance(job_id, str) or not job_id.replace('-', '').isalnum():
            raise ValueError('Invalid job ID')
        try:
            job = self.request('/jobs/' + job_id)
        except Exception as error:
            details = failure_details(error)
            if isinstance(error, BridgeHTTPError) and error.status == 404 and isinstance(error.payload, dict):
                code = error.payload.get('error_code')
                if code == 'job_not_found' or (code is None and error.payload.get('error') == 'Unknown job ID'):
                    details.update(
                        job_id=job_id, phase='poll', error_code='job_not_found', http_status=404,
                        outcome='unknown', pending=False, changes_may_have_occurred=True,
                        message='No job status is available for this ID. Its original outcome is unknown. '
                                'Check the original operation and its recovery records before retrying.',
                    )
                    raise BridgeJobNotFoundError(details) from None
            details.update(job_id=job_id, phase='poll', pending=True)
            if isinstance(error, BridgeHTTPError):
                details['http_status'] = error.status
            # A job query does not reveal whether the original operation changed files.
            details.setdefault('changes_may_have_occurred', True)
            raise BridgePendingError(details) from None
        return checked_job(job, job_id)

    def _failed_job(self, job, action):
        details = job.get('failure')
        details = dict(details) if isinstance(details, dict) else {}
        details.setdefault('message', job.get('error', 'Bridge operation failed'))
        details.setdefault('error_type', 'BridgeJobError')
        details.setdefault('changes_may_have_occurred', action in MUTATING_ACTIONS)
        details.setdefault('phase', 'operation')
        details.update(job_id=job['job_id'], action=action, pending=False)
        return BridgeOperationError(details)

    def call(self, action, params=None, timeout=30, request_id=None):
        receipt = self.submit(action, params, request_id)
        job_id = receipt['job_id']
        started = time.monotonic()
        deadline = started + timeout
        archive = action in {'install_archive', 'update_archive'}
        next_installer_probe = started
        while time.monotonic() < deadline:
            try:
                job = checked_job(self.job(job_id), job_id, action)
                if job.get('recovery_required'):
                    details = {key: job[key] for key in ('backup_id', 'recovery_required') if key in job}
                    details.update(message=job.get('message', 'Inspect the preserved mutation receipt and recovery backups; do not resubmit.'),
                                   error_type='RecoveryRequired', job_id=job_id, action=action,
                                   phase='receipt_recovery', pending=True, changes_may_have_occurred=action in MUTATING_ACTIONS)
                    raise BridgePendingError(details)
                status = job['status']
                if status == 'done':
                    result = job['result']
            except BridgeJobNotFoundError as error:
                details = dict(error.failure, action=action, changes_may_have_occurred=action in MUTATING_ACTIONS)
                raise BridgeJobNotFoundError(details) from None
            except Exception as error:
                raise self._pending_error(error, job_id, action, 'poll') from None
            if status == 'done':
                return result
            if status == 'failed':
                raise self._failed_job(job, action)
            if not archive:
                # The queued job already has an ID. Reduce long-running polls
                # without delaying interactive installer handoffs or retrying.
                now = time.monotonic()
                delay = 0.15 if now - started < 3 or action.startswith('installer_') else 0.5
                if now < deadline:
                    time.sleep(min(delay, deadline - now))
                continue
            now = time.monotonic()
            observed = job.get('action') == action and job.get('quick_install_observer') is True
            fallback = status == 'running' and not observed
            if fallback and now < deadline:
                if now >= next_installer_probe:
                    # The native observer stays independent. The client fallback
                    # need not enumerate and audit the dialog at every status poll.
                    next_installer_probe = now + _QUICK_INSTALL_PROBE_INTERVAL
                    try:
                        self.advance_quick_install((params or {}).get('name'), install_job_id=job_id)
                    except Exception as error:
                        raise self._pending_error(error, job_id, action, 'installer_helper') from None
            # Keep short handoffs responsive. Long jobs need no more status
            # polls than the helper cadence. Don't skip a due legacy probe.
            now = time.monotonic()
            delay = 0.15 if now - started < 3.0 else _QUICK_INSTALL_PROBE_INTERVAL
            if fallback:
                delay = min(delay, max(0.001, next_installer_probe - now))
            if now < deadline:
                time.sleep(min(delay, deadline - now))
        return {'pending': True, 'job_id': job_id,
                'message': 'Operation may still run. Query this job ID; do not submit a duplicate.'}

    def advance_quick_install(self, expected_name, *, install_job_id=None):
        receipt = self.submit('installer_state')
        job = checked_job(self.job(receipt['job_id']), receipt['job_id'], 'installer_state')
        if job['status'] == 'failed':
            raise self._failed_job(job, 'installer_state')
        if job['status'] != 'done':
            return
        dialog = job['result']
        if not dialog.get('installer_open') or dialog.get('title') != 'Quick Install':
            return
        if install_job_id is not None and dialog.get('install_job_id') != install_job_id:
            return
        controls = dialog['controls']
        target = next((x for x in controls if x.get('name') == 'nameCombo'), None)
        button = next((x for x in controls if x.get('name') == 'okBtn' and x.get('enabled')), None)
        if target and button and target.get('value') == expected_name:
            selection = self.submit('installer_choose', {'dialog_id': dialog['dialog_id'],
                         'dialog_revision': dialog['dialog_revision'], 'control_id': button['id']})
            completed = checked_job(self.job(selection['job_id']), selection['job_id'], 'installer_choose')
            if completed['status'] == 'failed':
                error = self._failed_job(completed, 'installer_choose')
                failure = error.failure
                if (failure.get('phase') == 'installer_control'
                        and failure.get('error_code') == 'installer_changed'
                        and failure['changes_may_have_occurred'] is False):
                    # The exact dialog may have been accepted by MO2's timer or by the user.
                    # This optional choice did not act. Keep polling the original install.
                    return
                raise error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mo2', default=None)
    parser.add_argument('action')
    parser.add_argument('--params-file')
    parser.add_argument('--timeout', type=float, default=30)
    parser.add_argument('--request-id')
    args = parser.parse_args()
    try:
        _check_action(args.action)
        params = json.loads(Path(args.params_file).read_text(encoding='utf-8-sig')) if args.params_file else {}
        client = BridgeClient(args.mo2)
        result = client.job(params['job_id']) if args.action == 'job' else client.call(args.action, params, args.timeout, args.request_id)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except Exception as error:
        result = {'error': str(error)}
        if isinstance(getattr(error, 'bridge_failure', None), dict):
            result['failure'] = error.bridge_failure
        print(json.dumps(result, ensure_ascii=False))
        return 1
    return 0


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    raise SystemExit(main())
