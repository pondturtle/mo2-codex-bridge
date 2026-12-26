"""Install the MO2 component and its permanent, rollback-capable connector."""
import argparse
import ast
import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
import zipfile
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

# Separate release pins so setup need not import code it has not checked.
# They detect mixed extractions, not replacement of the installer itself.
VERSION = '0.5.4'
COMPONENT_SHA256 = '3a0cab7f2cfa7dde8bfcb4defe817687d27a91364270b45312dce18484835f47'
CONNECTOR_SHA256 = 'e03e25be8efce7bee318668ab67565610c5804daa91748d9433df3d1b086900d'
RECORD = '.bridge-install.json'
CONNECTOR = 'mo2_bridge.pyz'
CONNECTOR_RECORD = '.bridge-connector.json'
MAX_CONNECTOR_BYTES = 16 * 1024 * 1024
_UNSPECIFIED = object()
REQUIRED = {'__init__.py', 'common.py', 'dialogs.py', 'operations.py', 'persistence.py', 'plugin.py', 'transport.py',
            'session_file.py', 'conflict_scan.py',
            'config_recovery.py', 'mod_persistence.py', 'order_recovery.py', 'configuration_encoding.py',
            'managed_operations.py', 'removal_target.py', 'job_store.py', 'running_apps.py', 'steam_bootstrap.py', 'launch_command.py',
            'archive_worker.py', 'log_diagnostics.py',
            'native_backups.py', 'profile_usage.py', 'optional_plugin_preview.py', 'replacement_preview.py', 'nexus_links.py', 'nexus_catalog.py',
            'nexus_native.py', 'nexus_archive.py', 'nexus_downloads.py', 'nexus_file_identity.py',
            'mod_change_previews.py', 'mod_toggle.py', 'mod_placement.py', 'planned_profile_state.py',
            'mod_rename.py', 'native_rename_model.py', 'staged_payload.py', 'staged_recovery.py',
            'staged_resume.py', 'recovery_history.py', 'recovery_storage.py', 'audit_log.py',
            'mo2_settings.py', 'prospective_plugins.py', 'plugin_identity.py', 'nexus_archive_hashes.py', 'plugin_order_locks.py',
            'profile_state_diff.py', 'disk_work.py', 'agent_reads.py', 'game_capabilities.py'}


class SetupInstallError(RuntimeError):
    def __init__(self, message, details=None):
        self.details = dict(details or {}, message=message)
        super().__init__(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def unique_settings(items):
    settings = dict(items)
    if len(settings) != len(items):
        raise ValueError('Duplicate JSON key in bridge settings or manifest')
    return settings


def release_digest(files):
    """Bind each source name to its content. Only Git line endings may vary."""
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode('ascii') + b'\0')
        digest.update(hashlib.sha256(files[name].replace(b'\r\n', b'\n')).digest())
    return digest.hexdigest()


def verify_component(payload):
    component = dict(payload)
    if (component.keys() != REQUIRED or any(type(raw) is not bytes for raw in component.values())
            or release_digest(component) != COMPONENT_SHA256):
        raise ValueError('Component files do not match this release. Extract a clean copy into an empty directory.')
    return component


def linked(path):
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def safe_path(path, root):
    path, root = Path(path), Path(root).resolve()
    if not path.resolve().is_relative_to(root):
        raise ValueError('Setup path escapes its selected root')
    current = path
    while current != root:
        if linked(current):
            raise ValueError('Linked setup paths are refused')
        if current.parent == current:
            raise ValueError('Invalid setup path')
        current = current.parent
    if linked(root):
        raise ValueError('Linked setup roots are refused')
    return path


def validate_mo2(path):
    supplied = Path(path).expanduser().absolute()
    if linked(supplied) or linked(supplied / 'plugins'):
        raise ValueError('Linked MO2 installations are refused')
    mo2 = supplied.resolve()
    if not (mo2 / 'ModOrganizer.exe').is_file() or not (mo2 / 'plugins/plugin_python').is_dir():
        raise ValueError('Select an MO2 installation with ModOrganizer.exe and Python plugin support')
    return mo2


def ensure_mo2_closed():
    if os.name != 'nt':
        raise ValueError('The MO2 component requires Windows')
    try:
        # tasklist emits Windows OEM text, which can differ from Python's
        # default ANSI/UTF-8 encoding. Never discard undecodable bytes.
        result = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'], capture_output=True,
                                text=True, encoding='oem', errors='strict',
                                timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
        raise ValueError('Cannot verify that MO2 is closed: process query failed') from error
    if result.returncode != 0:
        raise ValueError('Cannot verify that MO2 is closed: process query failed')
    try:
        if not isinstance(result.stdout, str):
            raise ValueError('Process query did not return decoded text')
        rows = [row for row in csv.reader(io.StringIO(result.stdout), strict=True) if row]
        if not rows or any(
                len(row) != 5 or not row[0] or row[0] != row[0].strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in ''.join(row))
                or any(char in row[0] for char in '\\/:*<>|"')
                or re.fullmatch(r'[0-9]+', row[1]) is None
                or not row[2].strip()
                or re.fullmatch(r'[0-9]+', row[3]) is None
                or not row[4].strip()
                for row in rows):
            raise ValueError('Invalid process rows')
    except (csv.Error, ValueError) as error:
        raise ValueError('Cannot verify that MO2 is closed: invalid process query output') from error
    if any(row[0].casefold() == 'modorganizer.exe' for row in rows):
        raise ValueError('Close MO2 before installing or upgrading its bridge')


def inventory(root, *, collect_source=None):
    root = Path(root)
    if not root.exists():
        return None
    safe_path(root, root.parent)
    if not root.is_dir():
        raise ValueError('Bridge component must be a directory')
    result = {}
    for path in sorted(root.rglob('*')):
        safe_path(path, root)
        if path.is_dir():
            if path.relative_to(root).as_posix() != '__pycache__':
                raise ValueError('Unexpected subdirectory in bridge component')
            continue
        relative = path.relative_to(root).as_posix()
        valid = (path.parent == root and (path.suffix == '.py' or path.name == RECORD)) or (
            path.parent == root / '__pycache__' and path.suffix == '.pyc')
        if not valid or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError('Unexpected file in bridge component; preserve and inspect it: ' + relative)
        raw = path.read_bytes()
        result[relative] = {'sha256': digest(raw), 'bytes': len(raw)}
        if collect_source is not None and relative in REQUIRED:
            collect_source[relative] = raw
    return result


def code_inventory(files):
    return {name: data['sha256'] for name, data in files.items() if '/' not in name and name.endswith('.py')}


def component_identity(path, mo2):
    safe_path(path, mo2)
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    if (not stat.S_ISDIR(info.st_mode) or not info.st_ino
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('Cannot verify an ordinary setup directory identity: ' + path.name)
    return info.st_dev, info.st_ino, getattr(info, 'st_birthtime_ns', None)


def component_state(path, mo2):
    identity = component_identity(path, mo2)
    if identity is None:
        return None
    files = inventory(path)
    if files is None or component_identity(path, mo2) != identity:
        raise ValueError('Setup directory changed during verification: ' + path.name)
    return identity, files


def declared_version(raw):
    common = ast.parse(raw)
    versions = [ast.literal_eval(n.value) for n in common.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == 'VERSION' for t in n.targets)]
    if not versions:
        return None
    if len(versions) != 1 or not isinstance(versions[0], str):
        raise ValueError('Bridge has ambiguous code version metadata')
    return versions[0]


def source_payload(source):
    root = Path(source) / 'mo2_codex_bridge'
    # Use the exact bytes hashed on the first pass. Still independently
    # inventory the complete tree after parsing and check the release pin.
    payload = {}
    files = inventory(root, collect_source=payload)
    if files is None or not REQUIRED <= set(files):
        raise ValueError('Bridge release is missing required modules')
    members = code_inventory(files)
    if members.keys() - REQUIRED:
        raise ValueError('Bridge release contains unexpected Python modules. Extract it into an empty directory.')
    for name, raw in payload.items():
        for node in ast.walk(ast.parse(raw, filename=name)):
            if isinstance(node, ast.ImportFrom) and node.level:
                if node.level != 1:
                    raise ValueError('Component uses an unsupported parent-package import: ' + name)
                needed = [node.module.split('.')[0]] if node.module else [alias.name for alias in node.names]
                if any(module + '.py' not in payload for module in needed):
                    raise ValueError('Bridge release is missing a required imported module: ' + name)
    if {n: digest(raw) for n, raw in payload.items()} != code_inventory(files) or inventory(root) != files:
        raise ValueError('Release component changed while it was being staged')
    if declared_version(payload['common.py']) != VERSION:
        raise ValueError('Setup and component versions do not match')
    return verify_component(payload)


def expected_record(value):
    if not isinstance(value, dict) or not isinstance(value.get('version'), str) or not isinstance(value.get('files'), dict):
        raise ValueError('Invalid installed-component manifest')
    files = value['files']
    if not files or any(not isinstance(n, str) or '/' in n or '\\' in n or not n.endswith('.py')
                        or not isinstance(h, str) or not re.fullmatch('[0-9a-f]{64}', h) for n, h in files.items()):
        raise ValueError('Invalid installed-component hashes')
    return value


def version_order(version):
    match = re.fullmatch(r'([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})'
                         r'(?:\.([0-9]{1,9}))?'
                         r'(?:-local\.([0-9]{1,9})(?:-candidate\.([0-9]{1,9}))?'
                         r'|-rc\.([1-9][0-9]{0,8}))?', version)
    if match is None:
        raise ValueError('Cannot verify the ordering of bridge version ' + repr(version))
    major, minor, patch, revision, local, candidate, release_candidate = match.groups()
    base = (int(major), int(minor), int(patch), int(revision or 0))
    if release_candidate is not None:
        return (*base, -2, False, int(release_candidate))
    local_number = -1 if local is None else int(local)
    return (*base, local_number, candidate is None, int(candidate or 0))


def refuse_downgrade(old, artifact):
    if version_order(old) > version_order(VERSION):
        raise ValueError(f'Refusing an implicit downgrade of the {artifact} from {old} to {VERSION}. '
                         'For an intentional rollback, restore the verified previous component and connector together.')


def authorize_existing(destination, current, payload, expected_current=None):
    if current is None:
        return
    actual = code_inventory(current)
    wanted = {name: digest(raw) for name, raw in payload.items()}
    recorded = None
    if RECORD in current:
        raw = (destination / RECORD).read_bytes()
        if digest(raw) != current[RECORD]['sha256']:
            raise ValueError('Installed component manifest changed during preflight')
        recorded = expected_record(json.loads(raw, object_pairs_hook=unique_settings))
    if expected_current is not None:
        record = expected_record(expected_current)
        if recorded is not None and record['version'] != recorded['version']:
            raise ValueError('The reviewed manifest conflicts with the installed component version')
    elif recorded is not None:
        record = recorded
    elif actual == wanted:
        return  # Idempotent reconciliation does not discard any existing code.
    else:
        raise ValueError('Existing bridge has no trusted installation manifest. Preserve local repairs; supply an explicitly reviewed --expected-current-manifest before upgrading.')
    if record['files'] != actual:
        raise ValueError('Installed bridge contains local changes; upgrade refused to preserve them')
    old = record['version']
    if 'common.py' in actual:
        raw = (destination / 'common.py').read_bytes()
        if digest(raw) != actual['common.py']:
            raise ValueError('Installed bridge version evidence changed during preflight')
        embedded = declared_version(raw)
        if embedded is not None and embedded != old:
            raise ValueError('Installed component version does not match its code')
    if '-local.' in old and '-local.' not in VERSION and expected_current is None:
        raise ValueError('A local repaired build cannot be replaced by a public release without an explicitly reviewed manifest')
    refuse_downgrade(old, 'MO2 component')


def atomic_bytes(path, raw, *, before):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.bridge-setup-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        current = digest(path.read_bytes()) if path.exists() else None
        if current != before:
            raise ValueError('Setup metadata changed while staging; newer work preserved')
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def atomic_json(path, value):
    path = Path(path)
    before = digest(path.read_bytes()) if path.exists() else None
    atomic_bytes(path, _json_bytes(value), before=before)


def _discard_spent_stage(mo2, root, staged):
    # Only the flat tree created for this transaction is disposable. Never
    # walk or remove an unfamiliar child, even an empty cache directory.
    def file_identity(path):
        info = path.stat(follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError('Unfamiliar staged file')
        return info.st_dev, info.st_ino, getattr(info, 'st_birthtime_ns', None), info.st_size, info.st_mtime_ns

    try:
        identity, expected = staged
        if (expected.keys() != REQUIRED | {RECORD} or component_state(root, mo2) != staged
                or {p.name for p in root.iterdir()} != expected.keys()):
            return
        identities = {name: file_identity(root / name) for name in expected}
        for name, metadata in expected.items():
            path = safe_path(root / name, mo2)
            if (file_identity(path) != identities[name] or path.stat().st_size != metadata['bytes']
                    or digest(path.read_bytes()) != metadata['sha256'] or file_identity(path) != identities[name]
                    or component_identity(root, mo2) != identity):
                return
            path.unlink()
        if component_identity(root, mo2) == identity:
            root.rmdir()
    except (OSError, ValueError):
        pass  # Cleanup cannot invalidate recovery or mask the setup error.


def move_for_recovery(source, destination, expected, mo2, check_closed):
    if component_state(source, mo2) != expected or component_identity(destination, mo2) is not None:
        raise ValueError('Recovery source or destination changed; files preserved')
    check_closed()
    try:
        os.replace(source, destination)
    except BaseException:
        # A rename can take effect before Windows or Python reports an error.
        if component_identity(source, mo2) is not None or component_state(destination, mo2) != expected:
            raise
    if component_state(destination, mo2) != expected or component_identity(source, mo2) is not None:
        raise ValueError('Recovery move could not be verified')


def recover_component(mo2, destination, stage, retired, original, staged, activation_attempted, check_closed):
    current = component_state(destination, mo2)
    retired_state = component_state(retired, mo2)
    if current == original and retired_state is None:
        return 'no component changes'
    if retired_state != original:
        raise ValueError('The retired original could not be verified; automatic recovery stopped')
    if current is not None:
        if (not activation_attempted or staged is None or current != staged
                or component_identity(stage, mo2) is not None):
            raise ValueError('Unrecognized installed component preserved; automatic recovery stopped')
        move_for_recovery(destination, retired.parent / 'failed-component', staged, mo2, check_closed)
    if original is not None:
        move_for_recovery(retired, destination, original, mo2, check_closed)
    if component_state(destination, mo2) != original:
        raise ValueError('Recovery verification failed; keep MO2 closed')
    return 'original component restored and verified'


def _swap_paths(mo2, transaction):
    data = mo2 / 'plugins/data/mo2_codex_bridge'
    return (safe_path(data / 'setup-backups' / transaction, mo2),
            safe_path(data / 'setup-staging' / transaction, mo2))


def _stage_component(mo2, destination, backup, stage, original, payload, check_closed):
    stage.mkdir(parents=True)
    for name, raw in payload.items():
        with (stage / name).open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    hashes = {n: digest(raw) for n, raw in payload.items()}
    manifest = {'version': VERSION, 'files': hashes}
    atomic_json(stage / RECORD, manifest)
    staged = component_state(stage, mo2)
    if (staged is None or code_inventory(staged[1]) != hashes
            or staged[1].get(RECORD, {}).get('sha256') != digest(_json_bytes(manifest))):
        raise ValueError('Staged component bytes do not match the release')
    check_closed()
    if component_state(destination, mo2) != original:
        raise ValueError('Installed component changed during staging; newer work preserved')
    backup.mkdir(parents=True)
    if original is not None:
        shutil.copytree(destination, backup / 'component')
        if inventory(backup / 'component') != original[1]:
            raise ValueError('Component recovery copy failed verification')
    return staged


def _pending_setup(mo2):
    return safe_path(mo2 / 'plugins/data/mo2_codex_bridge/setup-pending.json', mo2)


def _remove_pending(pending, raw, marker):
    """Retire only the verified Windows file, even if its name is contested."""
    import _winapi
    import ctypes

    before = pending.lstat()
    marker.close()
    # DELETE | GENERIC_READ, share reads only, open the reparse point itself.
    handle = _winapi.CreateFile(str(pending), 0x10000 | _winapi.GENERIC_READ, 1, 0,
                                _winapi.OPEN_EXISTING, 0x00200000, 0)
    try:
        # Re-opened with delete access. Check identity and bytes across the
        # handoff, then retire by this handle without resolving the name again.
        after = pending.lstat()
        if (not after.st_ino or not os.path.samestat(before, after)
                or after.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or after.st_size != len(raw) or _winapi.ReadFile(handle, len(raw) + 1) != (raw, 0)):
            raise ValueError('Pending setup record changed before retirement; keep MO2 closed')
        dispose = ctypes.WinDLL('kernel32', use_last_error=True).SetFileInformationByHandle
        dispose.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
        dispose.restype = ctypes.c_int
        flag = ctypes.c_ubyte(1)
        if not dispose(handle, 4, ctypes.byref(flag), ctypes.sizeof(flag)):  # FileDispositionInfo
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _winapi.CloseHandle(handle)


class _PendingRemovalError(OSError):
    """Verified files, but the setup marker could not be retired."""


class _SetupLocks(ExitStack):
    """Keep the Windows files used in one decision stable through commit."""

    def __init__(self):
        super().__init__()
        self.members = {}
        self.absent = set()

    def pin(self, path, *, directory=False, claim=False):
        if os.name == 'nt':
            import _winapi

            # FILE_SHARE_READ denies existing and new writers and replacement.
            # Open reparse points themselves, never their targets.
            flags = 0x00200000 | (0x02000000 if directory else 0)
            # Only one setup may claim an already pending transaction. Request
            # write access on its marker so another claimant cannot share it.
            access = _winapi.GENERIC_READ | (_winapi.GENERIC_WRITE if claim else 0)
            handle = _winapi.CreateFile(str(path), access, 1, 0, _winapi.OPEN_EXISTING, flags, 0)
            self.callback(_winapi.CloseHandle, handle)
        info = path.lstat()
        ordinary = stat.S_ISDIR if directory else stat.S_ISREG
        if not ordinary(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Unverifiable setup path: ' + path.name)

    def component(self, root, state, *, active=False):
        if state is None:
            self.absent.add(root)
            return
        self.pin(root, directory=True)
        files = state[1]
        self.members[root] = {name for name in files if '/' not in name}
        cache = root / '__pycache__'
        cached = {name.split('/', 1)[1] for name in files if '/' in name}
        if cached or (not active and cache.exists()):
            self.pin(cache, directory=True)
            self.members[root].add(cache.name)
            self.members[cache] = cached
        for name in files:
            self.pin(root / name)

    def check_members(self):
        # A directory handle prevents renaming, but not adding a new child.
        # Recheck names only. The files are still held from before hashing.
        for path, names in self.members.items():
            if set(os.listdir(path)) != names:
                raise ValueError('Component membership changed during setup; keep MO2 closed')
        for path in self.absent:
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise ValueError('Unexpected setup path appeared; keep MO2 closed: ' + path.name)

    def retire(self, pending, raw):
        self.check_members()
        try:
            try:
                _remove_pending(pending, raw, self.marker)
            except OSError as error:
                self.check_members()
                raise _PendingRemovalError(str(error)) from error
            self.check_members()
            if pending.exists():
                raise ValueError('Pending setup record reappeared; keep MO2 closed')
        except BaseException:
            # A late addition during marker retirement must remain recoverable.
            # Never replace a different writer's record.
            try:
                pending.lstat()
            except FileNotFoundError:
                with pending.open('xb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
            raise


def _verify_active_component(mo2, destination, staged):
    if component_state(destination, mo2) != staged:
        raise ValueError('Installed component changed during setup; keep MO2 closed')


def install(mo2, source, *, expected_current=None, check_closed=None, payload=None, expected_state=_UNSPECIFIED,
            prepared=None, pair_locks=None):
    """Install only the plugin component. Never register a client as a side effect."""
    mo2, source = validate_mo2(mo2), Path(source).resolve()
    check_closed = check_closed or ensure_mo2_closed
    check_closed()
    payload = source_payload(source) if payload is None else verify_component(payload)
    if prepared is None:
        return _run_setup(mo2, source, payload, expected_current, check_closed, expected_state=expected_state)
    destination = safe_path(mo2 / 'plugins/mo2_codex_bridge', mo2)
    current = component_state(destination, mo2)
    if expected_state is not _UNSPECIFIED and current != expected_state:
        raise ValueError('Installed component changed after paired preflight; files preserved')
    return _activate_component(mo2, destination, current, prepared, check_closed, pair_locks)


def _component_journal(destination, prepared):
    backup, stage, original, staged = prepared
    return {'version': VERSION, 'destination': str(destination), 'installed': False,
            'status': 'prepared; original recovery copy verified', 'backup': str(backup),
            'original_component': original[1] if original is not None else None,
            'registration': 'not attempted by component installer', 'staging_path': str(stage),
            'retired_component': str(backup / 'retired-component'), 'staged_component': staged[1]}


def _check_component_receipt(mo2, destination, current, prepared):
    # A kill can precede the first journal write, but neither move can.
    backup, _, original, staged = prepared
    prior, checksum = read_settings(backup / 'setup-journal.json', mo2)
    if checksum is None and current == original:
        return
    expected = _component_journal(destination, prepared)
    if prior.get('status') == 'installed and verified' and current == staged:
        expected.update(installed=True, status=prior['status'])
    elif prior.get('status') in ('installation failed', 'component installation unverified'):
        expected.update(status=prior['status'])
        fields = ('error', 'recovery') if prior['status'] == 'installation failed' else ('error',)
        if not all(isinstance(prior.get(field), str) for field in fields):
            raise ValueError('Incomplete component setup journal; preserve the original receipt')
        expected.update({field: prior[field] for field in fields})
    if prior != expected or checksum != digest(_json_bytes(expected)):
        raise ValueError('Unrecognized component setup journal; preserve the original receipt')


def _activate_component(mo2, destination, current, prepared, check_closed, pair_locks=None):
    backup, stage, original, staged = prepared
    journal = _component_journal(destination, prepared)
    activation_attempted = False
    retired = backup / 'retired-component'
    try:
        if current != staged:
            atomic_json(backup / 'setup-journal.json', journal)
        check_closed()
        if component_state(destination, mo2) != current:
            raise ValueError('Installed component changed before commit; newer work preserved')
        if original is not None and current == original:
            if component_identity(retired, mo2) is not None:
                raise ValueError('Retirement path already exists; files preserved')
            os.replace(destination, retired)
        # Also recheck the retired identity when resuming after this move.
        if pair_locks is not None:
            pair_locks.component(retired, original)
        if original is not None and component_state(retired, mo2) != original:
            raise ValueError('The retired original changed before activation; files preserved')
        check_closed()
        if current != staged:
            if component_identity(destination, mo2) is not None:
                raise ValueError('Component destination appeared before commit; preserve it')
            if component_state(stage, mo2) != staged:
                raise ValueError('The staged component changed before activation; files preserved')
            activation_attempted = True
            os.replace(stage, destination)
        if component_state(destination, mo2) != staged:
            raise ValueError('Installed component failed readback verification')
        check_closed()
        journal.update(installed=True, status='installed and verified')
        try:
            atomic_json(backup / 'setup-journal.json', journal)
        except Exception as error:
            if current != staged:
                raise
            # A previous invocation already activated this verified component.
            # Keep its recovery marker and never undo it for a receipt error.
            return dict(journal, installed_plugin=str(destination),
                        error=str(error) or 'Could not save the resumed setup receipt')
        # The retired original is itself retained beside the verified portable
        # recovery copy. Neither is under MO2's discoverable plugin directory.
        return dict(journal, installed_plugin=str(destination))
    except BaseException as error:
        if pair_locks is not None:
            pair_locks.close()  # Recovery may need to move the retired folder.
        try:
            check_closed()
            recovery = recover_component(mo2, destination, stage, retired, original, staged,
                                         activation_attempted, check_closed)
        except BaseException as recovery_error:
            recovery = 'manual recovery required; keep MO2 closed: ' + str(recovery_error)
        message = str(error) or type(error).__name__
        journal.update(installed=False, status='installation failed', error=message, recovery=recovery)
        if backup.exists():
            try:
                atomic_json(backup / 'setup-journal.json', journal)
            except Exception:
                pass
        raise SetupInstallError(message, journal) from error


CONNECTOR_INPUTS = {'mcp_server.py': '__main__.py', 'client.py': 'client.py', 'LICENSE': 'LICENSE'}
CONNECTOR_SHARED = ('__init__.py', 'common.py')


def connector_payload(mo2, source, component):
    # Verify the complete MO2 package before selecting the connector's two imports.
    component = verify_component(component)
    files = {'mo2_codex_bridge/' + name: component[name] for name in CONNECTOR_SHARED}
    inputs = {}
    for filename, member in CONNECTOR_INPUTS.items():
        path = safe_path(source / filename, source)
        if not path.is_file() or path.stat().st_size > MAX_CONNECTOR_BYTES:
            raise ValueError('Connector release is missing a valid ' + filename)
        inputs[filename] = files[member] = path.read_bytes()
        if member.endswith('.py'):
            ast.parse(files[member], filename=filename)
    if release_digest(inputs) != CONNECTOR_SHA256:
        raise ValueError('Connector files do not match this release. Extract a clean copy into an empty directory.')
    record = {'format': 1, 'version': VERSION, 'mo2': str(mo2),
              'files': {name: digest(raw) for name, raw in files.items()}}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as out:
        for name, raw in sorted(files.items()):
            out.writestr(zipfile.ZipInfo(name), raw, compress_type=zipfile.ZIP_DEFLATED)
        out.writestr(zipfile.ZipInfo(CONNECTOR_RECORD), json.dumps(record).encode('utf-8'))
    return archive.getvalue()


def connector_version(blob, mo2, *, component=None):
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            entries = archive.infolist()
            names = {entry.filename for entry in entries}
            if (len(entries) != len(names) or len(entries) > 256
                    or sum(entry.file_size for entry in entries) > MAX_CONNECTOR_BYTES):
                raise ValueError('Unexpected connector archive entries or size')
            record = json.loads(archive.read(CONNECTOR_RECORD), object_pairs_hook=unique_settings)
            if (type(record['format']) is not int or record['format'] != 1 or not isinstance(record['version'], str)
                    or not isinstance(record['mo2'], str)):
                raise ValueError('Unknown connector format')
            # Keep format 1 readable by older installers. Earlier releases also
            # carried plugin modules, which varied between versions.
            if version_order(record['version']) >= version_order('0.4.7'):
                expected = {CONNECTOR_RECORD, *CONNECTOR_INPUTS.values()}
                expected.update('mo2_codex_bridge/' + name for name in CONNECTOR_SHARED)
                if names != expected:
                    raise ValueError('Unexpected connector modules')
            files = {name: digest(archive.read(name)) for name in names - {CONNECTOR_RECORD}}
            if files != record['files'] or not {'__main__.py', 'client.py', 'LICENSE',
                                                 'mo2_codex_bridge/common.py'} <= files.keys():
                raise ValueError('Connector package failed verification')
            if declared_version(archive.read('mo2_codex_bridge/common.py')) != record['version']:
                raise ValueError('Connector record and code versions differ')
            # A same-release reinstall can check beyond the archive's own hashes,
            # including when switching between LF and CRLF source checkouts.
            if record['version'] == VERSION:
                inputs = {source: archive.read(name) for source, name in CONNECTOR_INPUTS.items()}
                if release_digest(inputs) != CONNECTOR_SHA256:
                    raise ValueError('Connector sources do not match this release')
                if component is not None and any(
                        archive.read('mo2_codex_bridge/' + name).replace(b'\r\n', b'\n')
                        != component[name].replace(b'\r\n', b'\n') for name in CONNECTOR_SHARED):
                    raise ValueError('Connector shared modules do not match this release')
    except (OSError, RuntimeError, TypeError, KeyError, ValueError, SyntaxError, zipfile.BadZipFile) as error:
        raise ValueError('Permanent connector contains unfamiliar or modified files; it was preserved') from error
    if Path(record['mo2']) != mo2:
        raise ValueError('The permanent connector belongs to a different MO2 installation')
    return record['version']


def read_connector(path, root):
    safe_path(path, root)
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > MAX_CONNECTOR_BYTES:
        raise ValueError('Permanent connector file is invalid; it was preserved')
    return path.read_bytes()


@contextmanager
def connector_install_lock(root):
    import msvcrt

    lock = safe_path(root / 'connector-setup.lock', root)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('a+b') as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise ValueError('Another connector setup is running or the installation lock is unavailable') from error
        yield  # Closing the handle releases the lock, including on interruption.


def read_settings(path, root, *, utf8=False):
    safe_path(path, root)
    try:
        info = path.stat()
    except FileNotFoundError:
        return {}, None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONNECTOR_BYTES:
        raise ValueError('Unexpected configuration file: ' + path.name)
    raw = path.read_bytes()
    try:
        # The connector reads config.json as UTF-8. Match it before any upgrade.
        data = json.loads(raw.decode('utf-8-sig') if utf8 else raw, object_pairs_hook=unique_settings)
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, RecursionError):
        encoding = ' UTF-8' if utf8 else ''
        raise ValueError(f'Expected a{encoding} JSON object with unique keys in {path.name}. '
                         'Keep the original file and registration. Check and repair the settings before setup.') from None
    return data, digest(raw)


def _connector_suffix(args, server, mo2):
    return (isinstance(args, list) and len(args) >= 3 and all(isinstance(value, str) for value in args)
            and Path(args[-3]) == server and args[-2] == '--mo2' and Path(args[-1]) == mo2)


def _launcher_status(transport, *, added=False):
    executable = check_registered_interpreter(transport)
    # A wrapper may legitimately handle other flags. Do not execute it, or
    # infer that a trailing .pyz argument is the program it will run.
    prefix = transport['args'][:-3]
    if (re.fullmatch(r'python(?:3(?:\.[0-9]+)?)?(?:\.exe)?', executable.name.casefold())
            and all(flag in ('-B', '-s', '-S', '-I', '-P', '-E', '-u') for flag in prefix)
            and (not added or Path(transport['command']) == Path(sys.executable))):
        return 'preserved'
    return 'preserved; unverified'


def connector_configuration(mo2, source, config_path):
    config, config_hash = read_settings(config_path, config_path.parent, utf8=True)
    previous_mo2 = config.get('mo2_path')
    if config_hash is not None:
        if not isinstance(previous_mo2, str) or '\0' in previous_mo2 or not Path(previous_mo2).is_absolute():
            raise ValueError('Invalid or missing mo2_path in config.json. Preserve the file and registration. '
                             'Verify the intended absolute MO2 folder and repair the file before setup.')
        if Path(previous_mo2) != mo2:
            raise ValueError('Existing connector settings belong to a different MO2 installation')
    config['mo2_path'] = str(mo2)

    mcp_path = source / '.mcp.json'
    mcp, mcp_hash = read_settings(mcp_path, source)
    servers = mcp.setdefault('mcpServers', {})
    if not isinstance(servers, dict):
        raise ValueError('Existing MCP server configuration is not an object')
    server = source / CONNECTOR
    manual = None
    if 'mo2_bridge' in servers:
        entry = servers['mo2_bridge']
        if not isinstance(entry, dict) or not _connector_suffix(entry.get('args'), server, mo2):
            raise ValueError('Existing connector configuration uses another path; preserve it and migrate separately')
        manual = ('preserved; disabled' if entry.get('enabled') is False or entry.get('disabled') is True
                  else _launcher_status(entry))
    else:
        servers['mo2_bridge'] = {'command': sys.executable, 'args': [str(server), '--mo2', str(mo2)]}

    plugin_path = source / '.codex-plugin/plugin.json'
    plugin, plugin_hash = read_settings(plugin_path, source)
    plugin.update(name='mo2-codex-bridge', version=VERSION,
                  description='Manage a running local Mod Organizer 2 through its plugin interface.',
                  author={'name': 'Project contributors'}, mcpServers='./.mcp.json',
                  interface={'displayName': 'MO2 Codex Bridge', 'shortDescription': 'Manage the running MO2',
                             'category': 'Productivity', 'capabilities': ['Read', 'Write', 'Interactive']})
    # A preserved setting can parse but fail UTF-8 output. Encode all three
    # before replacing the connector, component or first settings file.
    prepared = []
    for path, data, before in ((config_path, config, config_hash), (mcp_path, mcp, mcp_hash),
                               (plugin_path, plugin, plugin_hash)):
        try:
            raw = (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
        except (ValueError, RecursionError):
            raise ValueError(f'Cannot encode {path.name} as UTF-8 JSON. Preserve the file and registration. '
                             'Check and repair the settings before setup.') from None
        # An existing launch command needs no rewrite, even for formatting.
        prepared.append((path, None if path == mcp_path and manual else raw, before))
    return prepared, manual


def _component_stamp(state):
    if state is None:
        return None
    identity, files = state
    return [list(identity), digest(json.dumps(files, sort_keys=True).encode('ascii'))]


def _intent_bytes(mo2, server, before, wanted, prepared, saved_identity, connector_backup):
    backup, _, original, staged = prepared
    record = {
        'format': 1, 'transaction': backup.name, 'version': VERSION, 'mo2': str(mo2),
        'backup': str(backup), 'original': _component_stamp(original),
        'staged': _component_stamp(staged), 'saved_identity': saved_identity,
    }
    if server is None:
        record['mode'] = 'component-only'
    else:
        # Preserve the exact format of existing paired records.
        record.update(connector=str(server), connector_backup=str(connector_backup) if connector_backup else None,
                      previous_connector=digest(before) if before is not None else None,
                      target_connector=digest(wanted))
    return json.dumps(record, sort_keys=True, indent=2).encode('ascii')


def _recovery_record(mo2, folder, server):
    return safe_path(folder / ('component-recovery.json' if server is None else 'paired-recovery.json'), mo2)


def _check_records(mo2, folder, server, raw):
    for path in (_pending_setup(mo2), _recovery_record(mo2, folder, server)):
        if path.stat().st_size != len(raw) or path.read_bytes() != raw:
            raise ValueError('Setup recovery record changed; keep MO2 closed')


def _pin_intent(mo2, folder, server, raw, locks):
    locks.marker = locks.enter_context(_SetupLocks())
    locks.marker.pin(_pending_setup(mo2), claim=True)
    locks.pin(_recovery_record(mo2, folder, server))
    _check_records(mo2, folder, server, raw)


def _check_backups(mo2, root, server, before, wanted, prepared, backup, raw, locks):
    folder, _, original, _ = prepared
    locks.component(safe_path(folder / 'component', mo2), original)
    if backup is not None:
        locks.pin(safe_path(backup, root))
    if backup is not None and read_connector(backup, root) != before:
        raise ValueError('Connector backup changed during setup; keep MO2 closed')
    saved = component_state(folder / 'component', mo2)
    if ((saved is None) != (original is None) or (saved and saved[1] != original[1])
            or _intent_bytes(mo2, server, before, wanted, prepared, saved[0] if saved else None, backup) != raw):
        raise ValueError('Component backup changed during setup; keep MO2 closed')


def _resume_setup(mo2, root, server, observed, wanted, current, component, expected_current, record):
    backup, stage = _swap_paths(mo2, record['transaction'])
    if component_identity(backup / 'failed-component', mo2) is not None:
        raise ValueError('Rollback interrupted. Preserve the pending record and failed-component. '
                         'Inspect the original component and retired-component in the indicated backup '
                         'before manual recovery. Do not retry activation.')
    saved = component_state(backup / 'component', mo2)
    retired = component_state(backup / 'retired-component', mo2)
    staged = component_state(stage, mo2)
    # A kill can occur on either side of either rename. Directory identity
    # distinguishes a same-version reinstall from an already activated copy.
    if saved is not None and retired is None:
        original = current
    else:
        original = retired
        if current is not None:
            if staged is not None:
                raise ValueError('An unexpected component appeared during interrupted setup')
            staged = current
    if (staged is None or code_inventory(staged[1]) != {n: digest(raw) for n, raw in component.items()}
            or (saved is None) != (original is None) or (saved and saved[1] != original[1])):
        raise ValueError('Component or rollback copy does not match the interrupted upgrade')
    connector_backup = None
    if server is None:
        before = None
    elif record.get('connector_backup') is not None:
        connector_backup = safe_path(root / 'connector-backups' / backup.name / CONNECTOR, root)
        before = read_connector(connector_backup, root)
        if before is None:
            raise ValueError('Missing connector rollback copy')
    else:
        before = wanted if record.get('previous_connector') is not None else None
    prepared = backup, stage, original, staged
    raw = _intent_bytes(mo2, server, before, wanted, prepared, saved[0] if saved else None, connector_backup)
    recorded = record.get('target_connector')
    if (server is not None and isinstance(recorded, str) and re.fullmatch('[a-f0-9]{64}', recorded)
            and recorded != digest(wanted)):
        # ZIP compression may differ between Python builds. Diagnose this
        # only if both records match all other reconstructed evidence.
        expected = json.loads(raw)
        expected['target_connector'] = recorded
        if connector_backup is None and before is not None:
            expected['previous_connector'] = recorded
        _check_records(mo2, backup, server, json.dumps(expected, sort_keys=True, indent=2).encode('ascii'))
        raise ValueError('Rebuilt connector bytes differ from the recorded target. '
                         'Retry with the same release package and Python interpreter used to start setup.')
    _check_records(mo2, backup, server, raw)
    if observed != wanted and (observed != before or current != original):
        raise ValueError('Unexpected connector or component during interrupted setup')
    authorize_existing(backup / 'component', saved[1] if saved else None, component, expected_current)
    return prepared, before, connector_backup, raw


def install_with_connector(mo2, source, config_path, *, expected_current=None, register_codex=False):
    mo2, source, config_path = validate_mo2(mo2), Path(source).resolve(), Path(config_path)
    component = source_payload(source)
    wanted = connector_payload(mo2, source, component)
    if connector_version(wanted, mo2) != VERSION:
        raise ValueError('Connector and MO2 component versions differ')
    ensure_mo2_closed()
    return _run_setup(mo2, source, component, expected_current, ensure_mo2_closed,
                      config_path=config_path, wanted=wanted, register_codex=register_codex)


def _read_intent(mo2, pending, paired):
    details = {'pending_setup': str(pending), 'registration': 'not attempted', 'configuration': 'not attempted'}
    try:
        record, _ = read_settings(pending, mo2)
        # Never follow paths recorded in a journal or infer an interrupted
        # transaction from the contents of the historical backup directory.
        ticket = record.get('transaction')
        if not isinstance(ticket, str) or not re.fullmatch('[a-f0-9]{32}', ticket):
            raise ValueError('Unrecognized setup record')
        details['backup'] = str(_swap_paths(mo2, ticket)[0])
    except (ValueError, OSError) as error:
        raise SetupInstallError('Invalid interrupted setup record; keep MO2 closed: ' + str(error), details) from error
    if record.get('mode') == 'component-only':
        if paired:
            raise SetupInstallError('Interrupted component-only setup requires --component-only; keep MO2 closed', details)
    elif not paired:
        raise ValueError('An interrupted paired setup requires the matching full installer; keep MO2 closed. '
                         'Inspect ' + str(pending))
    return record, details


def _run_setup(mo2, source, component, expected_current, check_closed, *, expected_state=_UNSPECIFIED,
               config_path=None, wanted=None, register_codex=False):
    paired = config_path is not None
    pending = _pending_setup(mo2)
    resumed = pending.exists()
    if resumed:
        record, details = _read_intent(mo2, pending, paired)
    root = safe_path(config_path.parent, config_path.parent.parent) if paired else None
    server = root / 'connector' / CONNECTOR if paired else None
    with connector_install_lock(root) if paired else nullcontext(), _SetupLocks() as locks:
        observed_connector = read_connector(server, root) if paired else None
        if observed_connector is not None:
            refuse_downgrade(connector_version(observed_connector, mo2, component=component), 'permanent connector')
        if paired:
            settings = connector_configuration(mo2, server.parent, config_path)
        destination = safe_path(mo2 / 'plugins/mo2_codex_bridge', mo2)
        try:
            current = component_state(destination, mo2)
            if expected_state is not _UNSPECIFIED and current != expected_state:
                raise ValueError('Installed component changed after paired preflight; files preserved')
            if resumed:
                prepared, before, backup, raw = _resume_setup(
                    mo2, root, server, observed_connector, wanted, current, component, expected_current, record)
        except (ValueError, OSError) as error:
            if not resumed:
                raise
            raise SetupInstallError('Interrupted setup could not be verified; keep MO2 closed: ' + str(error),
                                    details) from error
        if resumed:
            register_codex = False
        else:
            before = observed_connector
            authorize_existing(destination, current[1] if current is not None else None, component, expected_current)
            ticket = uuid.uuid4().hex
            folder, stage = _swap_paths(mo2, ticket)
            backup = None
            if before is not None and before != wanted:
                backup = safe_path(root / 'connector-backups' / ticket / CONNECTOR, root)
                atomic_bytes(backup, before, before=None)
                if read_connector(backup, root) != before:
                    raise ValueError('Connector recovery copy failed verification')
            try:
                staged = _stage_component(mo2, destination, folder, stage, current, component, check_closed)
            except BaseException as error:
                details = {'backup': str(folder), 'recovery': 'no component changes'}
                if paired:
                    details.update(connector_recovery='connector unchanged',
                                   connector_backup=str(backup) if backup else None)
                raise SetupInstallError(str(error) or type(error).__name__, details) from error
            prepared = folder, stage, current, staged
            saved_identity = component_identity(folder / 'component', mo2)
            raw = _intent_bytes(mo2, server, before, wanted, prepared, saved_identity, backup)
            atomic_bytes(_recovery_record(mo2, folder, server), raw, before=None)
            atomic_bytes(pending, raw, before=None)
        try:
            _pin_intent(mo2, prepared[0], server, raw, locks)
            if resumed and not paired:
                _check_component_receipt(mo2, destination, current, prepared)
        except (OSError, ValueError) as error:
            raise SetupInstallError('Cannot claim or verify the pending setup; keep MO2 closed: ' + str(error),
                                    {'pending_setup': str(pending), 'backup': str(prepared[0]),
                                     'registration': 'not attempted', 'configuration': 'not attempted'}) from error
        original_component = prepared[2]
        try:
            if paired:
                check_closed()
                if observed_connector != wanted:
                    atomic_bytes(server, wanted, before=None if before is None else digest(before))
                if read_connector(server, root) != wanted:
                    raise ValueError('Permanent connector failed readback verification')
                report = install(mo2, source, expected_current=expected_current, payload=component,
                                 expected_state=current, prepared=prepared, pair_locks=locks)
            else:
                report = _activate_component(mo2, destination, current, prepared, check_closed)
        except BaseException as error:
            locks.close()
            recovery = 'connector unchanged'
            component_recovery = getattr(error, 'details', {}).get('recovery', '')
            try:
                original_component_verified = component_state(destination, mo2) == original_component
            except (OSError, ValueError):
                original_component_verified = False
            component_uncertain = (component_recovery.startswith('manual recovery required')
                                   or not original_component_verified)
            if component_uncertain:
                recovery = 'Connector and any rollback copy preserved while MO2 component state is uncertain'
            elif before != wanted:
                try:
                    observed = read_connector(server, root)
                    if observed == wanted:
                        check_closed()
                        if before is None:
                            if read_connector(server, root) != wanted:
                                raise ValueError('Connector changed before recovery; preserved')
                            server.unlink()
                        else:
                            atomic_bytes(server, before, before=digest(wanted))
                    if read_connector(server, root) != before:
                        raise ValueError('Connector changed after staging')
                    recovery = 'previous connector state verified'
                except Exception as recovery_error:
                    details = dict(getattr(error, 'details', {}), connector=str(server), backup=str(prepared[0]),
                                   connector_backup=str(backup) if backup else None,
                                   connector_recovery='Manual recovery required: ' + str(recovery_error))
                    raise SetupInstallError(str(error), details) from error
            if not component_uncertain:
                try:
                    with _SetupLocks() as recovery_locks:
                        _pin_intent(mo2, prepared[0], server, raw, recovery_locks)
                        _check_backups(mo2, root, server, before, wanted, prepared, backup, raw, recovery_locks)
                        recovery_locks.component(destination, original_component)
                        if paired:
                            if before is None:
                                recovery_locks.absent.add(server)
                            else:
                                recovery_locks.pin(server)
                        if (component_state(destination, mo2) != original_component
                                or (paired and read_connector(server, root) != before)):
                            raise ValueError('Rollback changed during verification')
                        recovery_locks.retire(pending, raw)
                    if not pending.exists():
                        _discard_spent_stage(mo2, prepared[1], prepared[3])
                except (ValueError, OSError):
                    recovery += '; verify the pending pair before retrying'
            if not paired:
                if isinstance(error, SetupInstallError) and pending.exists():
                    error.details.update(pending_setup=str(pending),
                                         next_step='Keep MO2 closed. Inspect the original backup and pending setup '
                                                   'before retrying with the same package and --component-only.')
                raise
            if isinstance(error, SetupInstallError):
                error.details.update(connector=str(server), backup=str(prepared[0]),
                                     connector_backup=str(backup) if backup else None,
                                     connector_recovery=recovery)
            elif component_uncertain:
                message = str(error) or type(error).__name__
                raise SetupInstallError(message, {'status': 'component state uncertain', 'connector': str(server),
                                                  'backup': str(prepared[0]),
                                                  'connector_backup': str(backup) if backup else None,
                                                  'connector_recovery': recovery}) from error
            raise
        connector_info = dict(connector=str(server), connector_backup=str(backup) if backup else None) if paired else {}
        incomplete = 'paired setup incomplete' if paired else 'component-only setup incomplete'
        try:
            _check_backups(mo2, root, server, before, wanted, prepared, backup, raw, locks)
            if paired:
                locks.pin(safe_path(server, root))
                if read_connector(server, root) != wanted:
                    raise ValueError('Permanent connector changed during setup; inspect it before reopening MO2')
            else:
                retired = prepared[0] / 'retired-component'
                locks.component(retired, original_component)
                if component_state(retired, mo2) != original_component:
                    raise ValueError('Retired component changed during setup; keep MO2 closed')
            # Recheck the active directory identity and every staged hash
            # after the final process query, receipt write and rollback reads.
            try:
                if not report.get('error'):
                    journal = safe_path(prepared[0] / 'setup-journal.json', mo2)
                    locks.pin(journal)
                    expected = _json_bytes({k: v for k, v in report.items() if k != 'installed_plugin'})
                    if journal.stat().st_size != len(expected) or journal.read_bytes() != expected:
                        raise ValueError('Component journal changed during setup; keep MO2 closed')
                locks.component(destination, prepared[3], active=True)
                _verify_active_component(mo2, destination, prepared[3])
                if report.get('error'):
                    return dict(report, **connector_info,
                                pending_setup=str(pending), registration='not attempted', configuration='not attempted',
                                status=incomplete)
                locks.retire(pending, raw)
            except _PendingRemovalError:
                raise
            except Exception as error:
                locks.close()
                report.pop('installed_plugin', None)
                previous = digest(_json_bytes(report))
                report.update(installed=False, status='component installation unverified',
                              error=str(error) or 'Could not verify the installed component')
                try:
                    journal = safe_path(prepared[0] / 'setup-journal.json', mo2)
                    atomic_bytes(journal, _json_bytes(report), before=previous)
                except (OSError, ValueError):
                    report['journal_update'] = 'unverified; inspect the pending setup'
                raise
        except Exception as error:
            if not paired:
                report['recovery'] = 'manual recovery required; keep MO2 closed'
            return dict(report, **connector_info,
                        pending_setup=str(pending), registration='not attempted', configuration='not attempted',
                        status=incomplete if report['installed'] else report['status'],
                        error=str(error) or 'Could not verify setup; keep MO2 closed')
        if resumed:
            report['interrupted_setup_resumed'] = True
        if not paired:
            return report
        report.update(connector_info)
        # The component has committed. A subsequent client failure must retain
        # its installed status and recovery paths, without rerunning setup.
        try:
            report.update(configure(mo2, server.parent, config_path, register_codex=register_codex, settings=settings))
        except Exception as error:
            report.update(configuration='unverified', registration='unverified' if register_codex else 'not requested',
                          error=str(error) or type(error).__name__)
        if report.get('interrupted_setup_resumed'):
            report['registration'] = 'not attempted during interrupted setup recovery'
        return report


def check_registered_interpreter(transport):
    command = transport.get('command')
    if not isinstance(command, str) or not command or '\0' in command:
        raise ValueError('Registered Python executable could not be verified; existing registration was preserved')
    executable = Path(command)
    if not executable.is_absolute():
        cwd = transport.get('cwd')
        working_directory = Path(cwd) if isinstance(cwd, str) and cwd else None
        if command != executable.name or executable.drive:
            if working_directory is None or not working_directory.is_absolute() or executable.drive:
                raise ValueError('Relative registered Python path could not be verified; existing registration was preserved')
            executable = working_directory / executable
        else:
            environment = transport.get('env')
            if not isinstance(environment, dict):
                environment = {}
            search_path = next((value for name, value in environment.items()
                                if name.upper() == 'PATH' and isinstance(value, str)), None)
            found = shutil.which(command, path=search_path)
            executable = Path(found) if found else None
    if executable is None or not executable.is_file():
        raise ValueError('Registered Python executable is missing; existing registration was preserved')
    return executable


def codex_registration(codex, server, mo2):
    command = [codex, 'mcp', 'get', 'mo2_bridge', '--json']
    options = {'capture_output': True, 'text': True, 'encoding': 'utf-8', 'timeout': 30, 'cwd': server.parent,
               'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)}

    def lookup(*, added=False):
        result = subprocess.run(command, **options)
        if result.returncode != 0:
            error = re.sub(r'\x1b\[[0-9;]*m', '', result.stderr or '')
            if result.returncode == 1 and error.strip() in {"No MCP server named 'mo2_bridge' found.",
                                                           "Error: No MCP server named 'mo2_bridge' found."}:
                return None
            raise ValueError('Codex registration could not be checked; existing settings were preserved')
        entry = json.loads(result.stdout, object_pairs_hook=unique_settings)
        if not isinstance(entry, dict) or entry.get('name') != 'mo2_bridge':
            raise ValueError('Unexpected response while checking Codex registration')
        transport = entry.get('transport')
        if not isinstance(transport, dict):
            raise ValueError('Unexpected response while checking Codex registration')
        if transport.get('type') != 'stdio' or not _connector_suffix(transport.get('args'), server, mo2):
            raise ValueError('Existing Codex registration uses another path; preserve it and migrate separately')
        if entry.get('enabled') is False:
            return 'preserved; disabled'
        return _launcher_status(transport, added=added)

    existing = lookup()
    if existing is not None:
        return existing
    add = [codex, 'mcp', 'add', 'mo2_bridge', '--', sys.executable, str(server), '--mo2', str(mo2)]
    try:
        subprocess.run(add, **options)
    except (OSError, subprocess.TimeoutExpired):
        pass  # Read back the registration before treating an ambiguous command as failed.
    if lookup(added=True) != 'preserved':
        raise ValueError('Codex registration could not be verified; inspect it before retrying')
    return 'registered'


def configure(mo2, source, config_path, *, register_codex=False, settings=None):
    result = {'configuration': 'in progress', 'registration': 'not requested', 'files_written': []}
    try:
        source, config_path = Path(source).resolve(), Path(config_path)
        server = source / CONNECTOR
        if not server.is_file():
            raise ValueError('Client server file is missing; component remains installed')
        if settings is None:
            settings = connector_configuration(mo2, source, config_path)
        prepared, manual = settings
        if manual:
            result['manual_launcher'] = manual
        for path, raw, before in prepared:
            root = config_path.parent if path == config_path else source
            safe_path(path, root)
            if raw is None:
                if read_settings(path, root)[1] != before:
                    raise ValueError('Manual connector settings changed during setup; newer work preserved')
                continue
            atomic_bytes(path, raw, before=before)
            result['files_written'].append(str(path))
        result['configuration'] = 'written'
        if register_codex:
            result['registration'] = 'in progress'
            codex = shutil.which('codex')
            if codex is None:
                raise ValueError('Codex CLI is not on PATH; use the generated .mcp.json to register')
            result['registration'] = codex_registration(codex, server, mo2)
    except Exception as error:
        if result['configuration'] != 'written':
            result['configuration'] = 'failed'
        if register_codex:
            result['registration'] = 'failed' if result['registration'] == 'in progress' else 'not attempted'
        result['error'] = str(error) or type(error).__name__
    if 'preserved; unverified' in (result.get('manual_launcher'), result['registration']):
        result['launcher_check'] = ('Check the preserved command and arguments before using the connector. '
                                    'After reconnecting, verify the connector version and intended MO2 installation.')
    return result


def _emit(report, code, *, diagnostic=False):
    # Escaping preserves exact Unicode paths even on redirected legacy consoles.
    # Output failure is separate from transaction failure.
    line = json.dumps(report, ensure_ascii=True)
    for stream in ((sys.stderr,) if diagnostic else (sys.stdout, sys.stderr)):
        if stream is None:
            continue
        try:
            print(line, file=stream, flush=True)
            return code
        except Exception:
            continue
    return code or (2 if report.get('installed') else 1)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mo2', required=True)
    parser.add_argument('--register-codex', action='store_true')
    parser.add_argument('--component-only', action='store_true', help='Install only the MO2 component; leave all client settings and registration untouched')
    parser.add_argument('--dry-run', action='store_true', help='Check the MO2 path and display target paths only')
    parser.add_argument('--expected-current-manifest', type=Path,
                        help='Explicitly reviewed version/files hashes for a legacy or locally repaired component')
    args = parser.parse_args(argv)
    if args.component_only and args.register_codex:
        parser.error('--component-only cannot be combined with --register-codex')
    mo2 = validate_mo2(args.mo2)
    source = Path(__file__).resolve().parent
    config_path = Path.home() / '.mo2-codex-bridge/config.json'
    if args.dry_run:
        return _emit({'version': VERSION, 'mo2': str(mo2), 'configuration': str(config_path),
                      'server': str(config_path.parent / 'connector' / CONNECTOR), 'changes_made': False,
                      'scope': 'paths_only',
                      'limits': 'Checks MO2 and shows paths only. No package, upgrade or relocation checks.'}, 0)
    expected = None
    if args.expected_current_manifest:
        with args.expected_current_manifest.open('rb') as stream:
            raw = stream.read(MAX_CONNECTOR_BYTES + 1)
        if len(raw) > MAX_CONNECTOR_BYTES:
            raise ValueError('Reviewed component manifest is too large')
        expected = expected_record(json.loads(raw.decode('utf-8'), object_pairs_hook=unique_settings))
        version_order(expected['version'])
    try:
        if args.component_only:
            report = install(mo2, source, expected_current=expected)
        else:
            report = install_with_connector(mo2, source, config_path, expected_current=expected,
                                            register_codex=args.register_codex)
    except SetupInstallError as error:
        if error.details.get('installed') is not True:
            return _emit(error.details, 1)
        report = dict(error.details, error=str(error) or type(error).__name__)
    if report.get('installed'):
        report['installed_version'] = VERSION
    if args.component_only:
        report.update(configuration='not attempted; component-only', registration='not attempted; component-only')
        if report.get('pending_setup'):
            report['next_step'] = ('Keep MO2 closed. Inspect the original backup and pending setup before '
                                   'retrying with the same package and --component-only.')
    elif report.get('pending_setup'):
        report['next_step'] = 'Keep MO2 closed. Check the pending setup and both recovery paths before continuing.'
    elif report.get('registration') == 'preserved; disabled' and not report.get('error'):
        report['next_step'] = 'The Codex connector remains disabled. Enable mo2_bridge in Codex only if you want to connect.'
    elif report.get('interrupted_setup_resumed') and args.register_codex and not report.get('error'):
        report['next_step'] = 'Setup recovered without registering Codex. Check the registration separately.'
    elif report.get('launcher_check') and not report.get('error'):
        report['next_step'] = report['launcher_check']
    else:
        report['next_step'] = ('Open MO2 and start a fresh bridge client' if not report.get('error') else
                               'Component is installed. Check the connector, configuration and registration before opening MO2.')
    return _emit(report, 2 if report.get('error') else 0)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        raise SystemExit(_emit({'installed': False, 'version': VERSION, 'error': str(error) or type(error).__name__},
                               1, diagnostic=True))
