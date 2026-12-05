"""Preserve a mod's files before calling MO2's native removal API."""

from contextlib import contextmanager, ExitStack
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from time import monotonic

from .archive_worker import _parents
from .common import safe_existing_name
from .conflict_scan import _TreeWatch
from .nexus_archive import _ARCHIVE_CHUNK, _file_info, _fingerprint, _linked, _read_handle
from .nexus_file_identity import (
    file_handle_signature, open_windows_file, path_change_signature, supports_archive_hash_reuse, windows_files,
)


_COPY_FILE_FAIL_IF_EXISTS = 0x1
_COPY_FILE_COPY_SYMLINK = 0x800  # Never follow a substituted leaf.
_PROGRESS_CONTINUE = 0
_PROGRESS_CANCEL = 1
_FILE_LIST_DIRECTORY = 1
_FILE_SHARE_READ_WRITE = 3  # Prevent rename/deletion while writing under a directory.
# Notice namespace, attribute, size, last-write, creation-time and security changes.
_REMOVAL_TREE_CHANGES = 0x001 | 0x002 | 0x004 | 0x008 | 0x010 | 0x040 | 0x100
_FREE_RESERVE = 64 * 1024 * 1024
_MAX_ENTRIES = 100_000
_FALLBACK_CHECK_SECONDS = 3


@dataclass(frozen=True)
class _Tree:
    parents: list
    directories: dict
    files: dict


@dataclass(frozen=True)
class RemovalBackup:
    source: _Tree
    copy: _Tree
    source_files: dict
    copied_files: dict
    record: list[str] | str
    record_info: tuple
    native_timestamps: bool


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise RuntimeError('Removal backup was cancelled before native removal')


def _directory_info(path):
    info = path.lstat()
    if _linked(info) or not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise ValueError('Removal requires ordinary directories with verifiable identities')
    return _fingerprint(info)


def _tree(root, cancelled=None):
    if not root.is_absolute() or '..' in root.parts:
        raise ValueError('Removal requires an absolute local path')
    for part in root.parts[1:]:
        safe_existing_name(part)
    parents = _parents(root)
    directories, files = {Path('.'): _directory_info(root)}, {}
    pending = [Path('.')]
    while pending:
        _check_cancelled(cancelled)
        relative = pending.pop()
        folder = root / relative
        if _directory_info(folder) != directories[relative]:
            raise ValueError('Removal folder changed during verification')
        names = set()
        with os.scandir(folder) as listing:
            for entry in listing:
                _check_cancelled(cancelled)
                name = safe_existing_name(entry.name)
                key = name.casefold()
                if key in names:
                    raise ValueError('Ambiguous names prevent verified mod removal')
                names.add(key)
                path = relative / name
                # Windows DirEntry.stat does not supply a stable inode or link count.
                info = (root / path).lstat()
                if _linked(info) or not info.st_ino:
                    raise ValueError('Links or unverifiable entries prevent verified mod removal')
                if stat.S_ISDIR(info.st_mode):
                    directories[path] = _fingerprint(info)
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    files[path] = _fingerprint(info)
                else:
                    raise ValueError('Linked or nonregular files prevent verified mod removal')
                if len(directories) + len(files) > _MAX_ENTRIES:
                    raise ValueError('The mod exceeds the removal verification entry limit')
        if _directory_info(folder) != directories[relative]:
            raise ValueError('Removal folder changed during verification')
    if _parents(root) != parents or _directory_info(root) != directories[Path('.')]:
        raise ValueError('Removal folder changed during verification')
    return _Tree(parents, directories, files)


@contextmanager
def _read_file(path, expected, *, native_timestamps=True):
    if _fingerprint(_file_info(path)) != expected:
        raise ValueError('Removal file changed before verification')
    fd = _read_handle(path)
    try:
        stream = os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise
    with stream:
        if _fingerprint(os.fstat(fd)) != expected:
            raise ValueError('Removal file changed before verification')
        signature = file_handle_signature(fd) if native_timestamps else None
        yield stream, signature
        if ((native_timestamps and file_handle_signature(fd) != signature)
                or _fingerprint(os.fstat(fd)) != expected or _fingerprint(_file_info(path)) != expected):
            raise ValueError('Removal file changed during verification')


def _digest_file(stream, size, cancelled, *, deadline=None):
    digest = hashlib.sha256()
    remaining = size
    while True:
        _check_cancelled(cancelled)
        if deadline is not None and monotonic() >= deadline:
            raise RuntimeError('Removal files could not be rechecked within the filesystem verification time limit')
        if not remaining:
            break
        chunk = stream.read(min(_ARCHIVE_CHUNK, remaining))
        if not chunk:
            raise ValueError('A removal file shrank during verification')
        digest.update(chunk)
        remaining -= len(chunk)
    if stream.read(1):
        raise ValueError('A removal file grew during verification')
    return digest.hexdigest()


@lru_cache(maxsize=1)
def _copy_api():
    routine = ctypes.WINFUNCTYPE(
        wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_longlong,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.LPVOID,
    )
    copy = windows_files().CopyFileExW
    copy.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, routine, wintypes.LPVOID,
                     ctypes.POINTER(wintypes.BOOL), wintypes.DWORD]
    copy.restype = wintypes.BOOL
    return copy, routine


def _copy_file(source, destination, stream, cancelled):
    _check_cancelled(cancelled)
    if os.name == 'nt':
        copy, routine = _copy_api()

        @routine
        def progress(*_):
            return _PROGRESS_CANCEL if cancelled is not None and cancelled.is_set() else _PROGRESS_CONTINUE

        flags = _COPY_FILE_FAIL_IF_EXISTS | _COPY_FILE_COPY_SYMLINK
        prefix = '\\\\?\\'
        if not copy(prefix + str(source), prefix + str(destination), progress, None, None, flags):
            code = ctypes.get_last_error()
            _check_cancelled(cancelled)
            raise ctypes.WinError(code)
    else:
        stream.seek(0)
        with destination.open('xb') as output:
            while chunk := stream.read(_ARCHIVE_CHUNK):
                _check_cancelled(cancelled)
                output.write(chunk)
        shutil.copystat(source, destination, follow_symlinks=False)
    _check_cancelled(cancelled)


@contextmanager
def _pin_directory(path, *, verify_filesystem=False):
    expected = _directory_info(path)[:2]
    if os.name != 'nt':
        yield True
        return
    fd = open_windows_file(path, access=_FILE_LIST_DIRECTORY, sharing=_FILE_SHARE_READ_WRITE, directory=True)
    try:
        if _fingerprint(os.fstat(fd))[:2] != expected or _directory_info(path)[:2] != expected:
            raise ValueError('Recovery directory changed before backup write')
        yield supports_archive_hash_reuse(fd) if verify_filesystem else None
    finally:
        os.close(fd)


def prepare_removal_backup(root, backup, name, context, cancelled=None):
    """Make and verify the removal copy using only filesystem operations."""
    _check_cancelled(cancelled)
    original = _tree(root, cancelled)
    copy = backup / 'removed-mod'
    record = backup / 'removed-mod.json'
    if root == backup or root.is_relative_to(backup) or backup.is_relative_to(root):
        raise ValueError('Removal source and backup must be disjoint folders')
    if not backup.is_absolute() or '..' in backup.parts:
        raise ValueError('Removal backup requires an absolute local folder')
    for part in backup.parts[1:]:
        safe_existing_name(part)
    _parents(backup)
    total = sum(stamp[2] for stamp in original.files.values())
    if shutil.disk_usage(backup).free < total + _FREE_RESERVE:
        raise ValueError('Not enough space to preserve the mod before removal')

    source_files, copied_files, rows = {}, {}, []
    children = {relative: ([], []) for relative in original.directories}
    for relative in original.directories:
        if relative != Path('.'):
            children[relative.parent][0].append(relative)
    for relative in original.files:
        children[relative.parent][1].append(relative)

    def preserve(relative):
        _check_cancelled(cancelled)
        destination = copy / relative
        with ExitStack() as held:
            held.enter_context(_pin_directory(root / relative))
            if _directory_info(root / relative) != original.directories[relative]:
                raise ValueError('Removal source directory changed before backup')
            destination.mkdir()
            held.enter_context(_pin_directory(destination))
            directories, files = children[relative]
            for child in directories:
                preserve(child)
            for item in files:
                _check_cancelled(cancelled)
                source, saved = root / item, copy / item
                size = original.files[item][2]
                with _read_file(source, original.files[item], native_timestamps=native_timestamps) as (stream, signature):
                    sha256 = _digest_file(stream, size, cancelled)
                    _copy_file(source, saved, stream, cancelled)
                    source_files[item] = signature if native_timestamps else sha256
                with _read_file(saved, _fingerprint(_file_info(saved)), native_timestamps=native_timestamps) as (
                    stream, signature
                ):
                    if _digest_file(stream, size, cancelled) != sha256:
                        raise ValueError('The copied removal file did not verify')
                    copied_files[item] = signature if native_timestamps else sha256
                rows.append({'path': item.as_posix(), 'bytes': size, 'sha256': sha256})
            shutil.copystat(root / relative, destination, follow_symlinks=False)

    with ExitStack() as held:
        # Keep the ancestor paths fixed until the payload and its manifest are written.
        ancestors = dict.fromkeys((*reversed(root.parents), *reversed(backup.parents)))
        for directory in ancestors:
            if directory != Path(directory.anchor):
                held.enter_context(_pin_directory(directory))
        source_native = held.enter_context(_pin_directory(root, verify_filesystem=True))
        backup_native = held.enter_context(_pin_directory(backup, verify_filesystem=True))
        native_timestamps = source_native and backup_native
        if _parents(root) != original.parents:
            raise ValueError('Removal source parents changed before backup')
        if os.path.lexists(record) or os.path.lexists(copy):
            raise FileExistsError('Removal recovery files already exist')
        preserve(Path('.'))
        copied = _tree(copy, cancelled)
        if (set(copied.directories) != set(original.directories) or set(copied.files) != set(original.files)
                or _tree(root, cancelled) != original):
            raise ValueError('Removal source or recovery inventory changed during backup')
        payload = {'directories': sorted(path.as_posix() for path in original.directories if path != Path('.')),
                   'files': sorted(rows, key=lambda row: row['path'])}
        encoded = json.dumps({'mod': name, 'original_path': str(root), 'context': context,
                              'payload': payload, 'bytes': total}, indent=2, ensure_ascii=False).encode('utf-8')
        _check_cancelled(cancelled)
        with record.open('xb') as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        record_info = _fingerprint(_file_info(record))
        with _read_file(record, record_info, native_timestamps=native_timestamps) as (stream, signature):
            if stream.read(len(encoded) + 1) != encoded:
                raise ValueError('Saved removal recovery manifest failed verification')
        _check_cancelled(cancelled)
    record_proof = signature if native_timestamps else hashlib.sha256(encoded).hexdigest()
    return RemovalBackup(original, copied, source_files, copied_files, record_proof, record_info, native_timestamps)


def confirm_removal_backup(root, backup, evidence, *, check_saved_profile=None):
    """Recheck the worker proof at the native write boundary."""
    # Native NTFS change evidence and POSIX ctime avoid rereading payload bytes.
    # Other local volumes keep exact byte verification within a short time budget.
    deadline = None if evidence.native_timestamps else monotonic() + _FALLBACK_CHECK_SECONDS

    def matches(path, info, proof):
        if evidence.native_timestamps:
            return path_change_signature(path, deny_writers=True) == proof
        with _read_file(path, info, native_timestamps=False) as (stream, _):
            return _digest_file(stream, info[2], None, deadline=deadline) == proof

    scopes = (
        (root, evidence.source, evidence.source_files),
        (backup / 'removed-mod', evidence.copy, evidence.copied_files),
    )
    with ExitStack() as held:
        watches = []
        if os.name == 'nt':
            for path in (root, backup):
                try:
                    watch = _TreeWatch(path, changes=_REMOVAL_TREE_CHANGES)
                except OSError:
                    if evidence.native_timestamps:
                        raise
                    continue
                held.callback(watch.close)
                watches.append(watch)
        for folder, tree, signatures in scopes:
            if _tree(folder) != tree or set(signatures) != set(tree.files):
                raise ValueError('Removal source or recovery folder changed before native removal')
            for relative, signature in signatures.items():
                if not matches(folder / relative, tree.files[relative], signature):
                    raise ValueError('Removal source or recovery file changed before native removal')
        if not matches(backup / 'removed-mod.json', evidence.record_info, evidence.record):
            raise ValueError('Removal recovery manifest changed before native removal')
        for folder, tree, _ in scopes:
            if _tree(folder) != tree:
                raise ValueError('Removal source or recovery folder changed before native removal')
        # Verify the profile without pumping Qt events while source and recovery
        # watches still cover writes made after the last file inspection.
        if check_saved_profile is not None:
            check_saved_profile()
        if any(not watch.current() for watch in watches):
            raise ValueError('Removal source or recovery folder changed during the final verification')
