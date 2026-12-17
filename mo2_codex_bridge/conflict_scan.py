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
    def __init__(self, path, *, changes=_TREE_CHANGES, subtree=True):
        self._handle = None
        self._kernel = _notifications()
        self._handle = self._kernel.FindFirstChangeNotificationW('\\\\?\\' + str(path), subtree, changes)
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


def _open_watch(root, *, changes=_TREE_CHANGES, subtree=True):
    # Unsupported filesystems keep the previous stateless offset behavior.
    if os.name == 'nt' and len(root.anchor) == 3 and root.is_absolute():
        try:
            if _notifications().GetDriveTypeW(root.anchor) == 3:  # DRIVE_FIXED
                return _TreeWatch(root, changes=changes, subtree=subtree)
        except (OSError, ValueError):
            pass
    return None


class ConflictScanChanged(ValueError):
    pass


class _ConflictScan:
    def __init__(self, name, root, scope, expires):
        self.name, self.root, self.scope, self.expires = name, root, scope, expires
        self.token = secrets.token_hex(16)
        self.watch = None
        self.rivals = []
        self.roots = ()
        self.generation = None
        self.continuable = True
        try:
            self.root_stamp = _directory_stamp(root)
        except OSError:
            self.root_stamp = None
        if self.root_stamp is not None:
            self.watch = _open_watch(root)
        self._reset_walk()

    def watch_providers(self, roots):
        # One recursive notification per configured root, never one per mod.
        # A newly installed rival might have had no origins on the first page.
        for root in dict.fromkeys(roots):
            if root == self.root:
                continue
            if root is None or not root.is_absolute() or not root.name:
                self.continuable = False
                return
            try:
                stamp = _directory_stamp(root)
                watch = _open_watch(root)
            except (OSError, ValueError):
                watch = None
            if watch is None:
                self.continuable = False
                return
            self.rivals.append((root, stamp, watch))

    def _reset_walk(self):
        self.position = 0
        self.walked_entries = 0
        self.entry_limit_reached = False
        self.buffered_file = None
        self.warnings = []
        self.warnings_truncated = False
        self.walk = self._entries()

    def _scan_directory(self, folder):
        directories, files = [], []
        with os.scandir(folder) as entries:
            for entry in entries:
                self.walked_entries += 1
                if self.walked_entries > _MAX_RETAINED_ENTRIES:
                    self.entry_limit_reached = True
                    return None
                try:
                    is_directory = entry.is_dir()
                except OSError:
                    # Preserve os.walk's treatment of a failed classification.
                    is_directory = False
                (directories if is_directory else files).append(entry.name)
        return directories, files

    def _entries(self):
        def skipped_directory(directory, reason):
            relative = directory.relative_to(self.root).as_posix() if directory.is_relative_to(self.root) else '.'
            if len(self.warnings) < _MAX_DIRECTORY_WARNINGS:
                self.warnings.append({'path': relative, 'kind': 'directory', 'reason': reason})
            else:
                self.warnings_truncated = True

        def plain_directory(directory):
            try:
                if directory.is_symlink() or directory.is_junction():
                    skipped_directory(directory, 'Linked directory was skipped')
                    return False
            except OSError:
                skipped_directory(directory, 'Directory path is unavailable')
                return False
            return True

        pending = [self.root]
        while pending:
            folder = pending.pop()
            # A queued child can change while a caller is between pages.
            if folder != self.root and not plain_directory(folder):
                continue
            try:
                listing = self._scan_directory(folder)
            except OSError:
                skipped_directory(folder, 'Directory could not be enumerated')
                continue
            if listing is None:
                return
            dirs, names = listing
            dirs.sort()
            # MO2 cleans installer metadata only at the root of its data tree.
            root = folder == self.root
            children = (folder / name for name in dirs if not root or name.lower() != 'fomod')
            safe_dirs = [child for child in children if plain_directory(child)]
            pending.extend(reversed(safe_dirs))
            # The scandir handle is closed before any result can pause the walk.
            names.sort()
            for filename in names:
                lower = filename.lower()
                if lower.endswith('.mohidden') or (root and lower in {'meta.ini', 'readme.txt'}):
                    continue
                yield (folder / filename).relative_to(self.root).as_posix()

    def current(self, scope):
        if self.scope != scope:
            return False
        try:
            stamp = _directory_stamp(self.root)
            for root, expected, watch in self.rivals:
                if not watch.current() or expected != _directory_stamp(root):
                    return False
        except OSError:
            if self.rivals or self.root_stamp is not None:
                return False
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
        for _, _, watch in self.rivals:
            watch.close()
        self.rivals.clear()


class ConflictScans:
    """Bound independent continuations and keep one legacy offset cursor per mod."""

    def __init__(self):
        self._scans = {}
        self._legacy = {}
        self.generation = 0
        self.observed = True

    def invalidate(self, *_):
        # Native notifications may arrive in the middle of a page. Do not
        # tear down a generator from a callback, or drop legacy offset state.
        self.generation += 1

    def observe(self, organizer):
        try:
            self.observed = organizer.pluginList().onRefreshed(self.invalidate) is True
        except (AttributeError, RuntimeError, TypeError):
            self.observed = False

    def close(self):
        for scan in self._scans.values():
            scan.close()
        self._scans.clear()
        self._legacy.clear()

    def _drop(self, token):
        scan = self._scans.pop(token, None)
        if scan is not None:
            if self._legacy.get(scan.name) == token:
                del self._legacy[scan.name]
            scan.close()

    def prune(self, now=None):
        if not self._scans:
            return
        if now is None:
            now = time.monotonic()
        for expired in [key for key, entry in self._scans.items() if entry.expires <= now]:
            self._drop(expired)

    def get(self, name, root, scope, offset, token, *, roots=()):
        now = time.monotonic()
        scan_id = token if token is not None else (self._legacy.get(name) if offset else None)
        scan = self._scans.get(scan_id)
        if token is not None and (scan is None or scan.name != name):
            raise ConflictScanChanged('The conflict scan is unavailable')
        self.prune(now)
        if scan is not None:
            if (scan.expires <= now or scan.generation != self.generation or scan.root != root or scan.roots != roots
                    or not scan.current(scope)):
                self._drop(scan.token)
                raise ConflictScanChanged('The conflict scan changed or expired')
            return scan
        # A new first page owns the next tokenless request. Earlier explicit
        # tokens stay valid until their own invalidation, expiry, or eviction.
        self._legacy.pop(name, None)
        scan = _ConflictScan(name, root, scope, now + _SCAN_TTL_SECONDS)
        scan.generation = self.generation
        scan.roots = roots
        if scan.watch is not None:
            try:
                scan.watch_providers(roots)
            except BaseException:
                scan.close()
                raise
        return scan

    def finish(self, scan, scope, next_offset):
        if scan.generation != self.generation or not scan.current(scope):
            self.discard(scan)
            raise ConflictScanChanged('Files or the MO2 profile changed during the conflict scan')
        if next_offset is None or scan.watch is None or not scan.continuable or not self.observed:
            self.discard(scan)
            return None
        if self._scans.pop(scan.token, None) is None:
            self._legacy[scan.name] = scan.token
        if len(self._scans) >= _MAX_SCANS:
            self._drop(next(iter(self._scans)))
        self._scans[scan.token] = scan
        return scan.token

    def discard(self, scan):
        if self._scans.get(scan.token) is scan:
            self._drop(scan.token)
            return
        scan.close()
