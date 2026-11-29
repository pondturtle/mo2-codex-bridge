"""Bounded archive verification without organizer access from the worker."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat
from threading import Event

from .nexus_archive import (
    _ARCHIVE_CHUNK,
    _ARCHIVE_EXTENSIONS,
    _file_info,
    _handle_signature,
    _linked,
    _plain_filename,
    _stable_read,
    _windows_files,
)

_MAX_WAIT_MS = 15 * 60 * 1000


def archive_path(value):
    """Validate the request spelling without following its path."""
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Specify an absolute local mod archive path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Specify an absolute local mod archive path")
    if os.name == "nt" and (not re.fullmatch(r"[A-Za-z]:\\", path.anchor)
                            or any(":" in part for part in path.parts[1:])):
        raise ValueError("The mod archive must be on a local drive")
    if not _plain_filename(path.name) or path.suffix.casefold() not in _ARCHIVE_EXTENSIONS:
        raise ValueError("Specify an existing local mod archive")
    return path


def _parents(path):
    if os.name == "nt" and _windows_files().GetDriveTypeW(path.anchor) not in {2, 3, 5, 6}:
        raise ValueError("The mod archive must be on a local drive")
    signatures = []
    for parent in reversed(path.parents):
        info = parent.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode) or not info.st_ino:
            raise ValueError("The mod archive has a linked or unverifiable parent directory")
        signatures.append([str(info.st_dev), str(info.st_ino)])
    return signatures


@contextmanager
def _pinned_archive(path):
    parents = _parents(path)
    # Use the current size as the maximum for this read and reject growth,
    # rather than imposing a different supported archive size.
    maximum = _file_info(path).st_size
    with _stable_read(path, maximum) as (stream, size):
        signature = _handle_signature(stream)
        if _parents(path) != parents:
            raise ValueError("Archive directory changed during verification")
        facts = {"path": str(path), "bytes": size, "mtime_ns": os.fstat(stream.fileno()).st_mtime_ns,
                 "file_identity": signature, "parent_identity": parents}
        yield stream, facts
        if _handle_signature(stream) != signature or _parents(path) != parents:
            raise ValueError("Archive changed during verification")


def validate_archive(value):
    path = archive_path(value)
    with _pinned_archive(path):
        pass
    return path


def archive_identity(path, cancelled=None):
    if cancelled is not None and cancelled.is_set():
        raise RuntimeError("Archive verification cancelled")
    with _pinned_archive(path) as (stream, facts):
        remaining = facts["bytes"]
        digest = hashlib.sha256()
        while remaining:
            if cancelled is not None and cancelled.is_set():
                raise RuntimeError("Archive verification cancelled")
            chunk = stream.read(min(_ARCHIVE_CHUNK, remaining))
            if not chunk:
                raise ValueError("Archive changed during verification")
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1):
            raise ValueError("Archive changed during verification")
        return {**facts, "sha256": digest.hexdigest()}


def verify_archive_identity(path, expected):
    # Native installers may need their own sharing mode. Close this identity
    # handle before handing the path to MO2 and confirm SHA-256 afterward.
    with _pinned_archive(path) as (_, facts):
        if facts != {key: value for key, value in expected.items() if key != "sha256"}:
            raise ValueError("Archive changed since preflight; inspect before retrying")


class ArchiveVerifier:
    def __init__(self, wait_until):
        self._wait_until = wait_until
        self._executor = None
        self._future = None
        self._cancelled = None
        self._closed = False

    def hash(self, path):
        if self._closed:
            raise RuntimeError("Archive verification cancelled because the bridge is closing")
        if self._wait_until is None:
            return archive_identity(path)
        if self._future is not None and not self._future.done():
            raise RuntimeError("A previous archive verification is still stopping")
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="MO2Archive")
        cancelled = Event()
        future = self._executor.submit(archive_identity, path, cancelled)
        self._future, self._cancelled = future, cancelled
        try:
            finished = self._wait_until(lambda: self._closed or future.done(), _MAX_WAIT_MS)
            if self._closed:
                raise RuntimeError("Archive verification cancelled because the bridge is closing")
            if not finished or not future.done():
                raise RuntimeError("Archive verification timed out; inspect the job before retrying")
            return future.result()
        finally:
            cancelled.set()
            future.cancel()
            if future.done():
                self._future, self._cancelled = None, None

    def close(self):
        self._closed = True
        if self._cancelled is not None:
            self._cancelled.set()
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
