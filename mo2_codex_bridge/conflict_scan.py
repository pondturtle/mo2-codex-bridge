"""Bounded loose-file cursors with independent evidence of directory changes."""

import ctypes
from ctypes import wintypes
from functools import lru_cache
import os
from pathlib import Path
import secrets
import stat
import time

from .nexus_file_identity import windows_files


_SCAN_TTL_SECONDS = 180
_MAX_SCANS = 4
_MAX_RETAINED_ENTRIES = 24_000
_MAX_DIRECTORY_WARNINGS = 512
_WAIT_TIMEOUT = 258
_INVALID_HANDLE = ctypes.c_void_p(-1).value
# Page order depends on names, directory shape, links, and traversal access.
_TREE_CHANGES = 0x001 | 0x002 | 0x004 | 0x100


@lru_cache(maxsize=1)
def _notifications():
    kernel = windows_files()
    kernel.FindFirstChangeNotificationW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
    kernel.FindFirstChangeNotificationW.restype = wintypes.HANDLE
    kernel.FindCloseChangeNotification.argtypes = [wintypes.HANDLE]
    kernel.FindCloseChangeNotification.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    return kernel


def _directory_stamp(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError('Linked mod folders cannot be inspected for conflicts')
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise ValueError('Mod folder does not have a verifiable directory identity')
    return (info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns)


class _TreeWatch:
    def __init__(self, path, *, changes=_TREE_CHANGES):
        self._handle = None
        self._kernel = _notifications()
        self._handle = self._kernel.FindFirstChangeNotificationW('\\\\?\\' + str(path), True, changes)
        if self._handle in (None, _INVALID_HANDLE):
            self._handle = None
            raise ctypes.WinError(ctypes.get_last_error())

    def current(self):
        # A failed check is just as unsuitable for continuation as a change.
        return self._handle is not None and self._kernel.WaitForSingleObject(self._handle, 0) == _WAIT_TIMEOUT

    def close(self):
        if self._handle is not None:
            self._kernel.FindCloseChangeNotification(self._handle)
            self._handle = None

    def __del__(self):
        self.close()


def _open_watch(root):
    # Unsupported filesystems keep the previous stateless offset behavior.
    if os.name == 'nt' and len(root.anchor) == 3 and root.is_absolute():
        try:
            if _notifications().GetDriveTypeW(root.anchor) == 3:  # DRIVE_FIXED
                return _TreeWatch(root)
        except (OSError, ValueError):
            pass
    return None


class ConflictScanChanged(ValueError):
    pass


class _ConflictScan:
    def __init__(self, root, scope, expires):
        self.root, self.scope, self.expires = root, scope, expires
        self.token = secrets.token_hex(16)
        self.watch = None
        try:
            self.root_stamp = _directory_stamp(root)
        except OSError:
            self.root_stamp = None
        if self.root_stamp is not None:
            self.watch = _open_watch(root)
        self._reset_walk()

    def _reset_walk(self):
        self.position = 0
        self.walked_entries = 0
        self.buffered_file = None
        self.warnings = []
        self.warnings_truncated = False
        self.walk = self._entries()

    def _entries(self):
        def skipped_directory(directory, reason):
            relative = directory.relative_to(self.root).as_posix() if directory.is_relative_to(self.root) else '.'
            if len(self.warnings) < _MAX_DIRECTORY_WARNINGS:
                self.warnings.append({'path': relative, 'kind': 'directory', 'reason': reason})
            else:
                self.warnings_truncated = True

        def walk_error(error):
            directory = Path(error.filename) if error.filename is not None else self.root
            skipped_directory(directory, 'Directory could not be enumerated')

        for folder, dirs, names in os.walk(self.root, followlinks=False, onerror=walk_error):
            self.walked_entries += len(dirs) + len(names)
            safe_dirs = []
            for name in sorted(dirs):
                directory = Path(folder) / name
                try:
                    linked = directory.is_symlink() or directory.is_junction()
                except OSError:
                    skipped_directory(directory, 'Directory path is unavailable')
                    continue
                if linked:
                    skipped_directory(directory, 'Linked directory was skipped')
                else:
                    safe_dirs.append(name)
            dirs[:] = safe_dirs
            for filename in sorted(names):
                if filename.lower() != 'meta.ini' and not filename.endswith('.mohidden'):
                    yield (Path(folder) / filename).relative_to(self.root).as_posix()

    def current(self, scope):
        if self.scope != scope:
            return False
        try:
            stamp = _directory_stamp(self.root)
        except OSError:
            stamp = None
        except ValueError:
            return False
        return stamp == self.root_stamp and (self.watch is None or self.watch.current())

    def page(self, offset, maximum):
        if offset < self.position:
            self.walk.close()
            self._reset_walk()
        paths = []
        relative = self.buffered_file
        self.buffered_file = None
        while True:
            if relative is None:
                relative = next(self.walk, None)
            if relative is None:
                return paths, None
            if len(paths) == maximum:
                self.buffered_file = relative
                return paths, self.position
            if self.position >= offset:
                paths.append(relative)
            self.position += 1
            relative = None

    def close(self):
        self.walk.close()
        if self.watch is not None:
            self.watch.close()


class ConflictScans:
    """Keep a few in-memory cursors. The legacy offset can also be used alone."""

    def __init__(self):
        self._scans = {}

    def close(self):
        for scan in self._scans.values():
            scan.close()
        self._scans.clear()

    def _drop(self, name):
        scan = self._scans.pop(name, None)
        if scan is not None:
            scan.close()

    def get(self, name, root, scope, offset, token):
        now = time.monotonic()
        scan = self._scans.get(name)
        if token is not None and (scan is None or scan.token != token):
            raise ConflictScanChanged('The conflict scan is unavailable')
        if scan is not None:
            if not offset and token is None:
                self._drop(name)
            elif scan.expires <= now or scan.root != root or not scan.current(scope):
                self._drop(name)
                raise ConflictScanChanged('The conflict scan changed or expired')
            else:
                return scan
        for old in [old for old, entry in self._scans.items() if entry.expires <= now]:
            self._drop(old)
        return _ConflictScan(root, scope, now + _SCAN_TTL_SECONDS)

    def finish(self, name, scan, scope, next_offset):
        if not scan.current(scope):
            self.discard(name, scan)
            raise ConflictScanChanged('Files or the MO2 profile changed during the conflict scan')
        if (next_offset is None or scan.watch is None
                or scan.walked_entries > _MAX_RETAINED_ENTRIES):
            self.discard(name, scan)
            return None
        self._scans.pop(name, None)
        if len(self._scans) >= _MAX_SCANS:
            self._drop(next(iter(self._scans)))
        self._scans[name] = scan
        return scan.token

    def discard(self, name, scan):
        if self._scans.get(name) is scan:
            self._scans.pop(name)
        scan.close()
