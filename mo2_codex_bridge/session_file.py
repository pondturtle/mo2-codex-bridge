"""Own a bridge data directory and publish installation-local sessions."""

from contextlib import contextmanager
import hmac
import json
import os
import stat

from .common import contained_path, write_json


_SESSION_LIMIT = 256 * 1024


def _identity(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & 0x400 or not info.st_ino):
        raise ValueError('Bridge session paths must be ordinary unlinked files')
    return info.st_dev, info.st_ino


def _lock_file(root, name, unavailable):
    # Keep lock filenames after close. Unlinking could let another descriptor
    # lock an unrelated file at the same path.
    path = contained_path(root, name)
    try:
        _identity(path.lstat())
    except FileNotFoundError:
        pass
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600)  # Python descriptors are non-inheritable.
    try:
        if _identity(os.fstat(fd)) != _identity(path.lstat()):
            raise ValueError('Bridge session lock path changed while opening')
        try:
            if os.name == 'nt':
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError(unavailable) from error
        if _identity(os.fstat(fd)) != _identity(path.lstat()):
            raise ValueError('Bridge session lock path changed while acquiring ownership')
        return fd
    except BaseException:
        os.close(fd)
        raise


def acquire_bridge_owner(root):
    """Reserve this data directory until the hosting MO2 process exits."""
    # Keep a raw descriptor open for the process lifetime. Qt shutdown can
    # return to an in-flight job's final audit or a cancelling backup worker.
    return _lock_file(root, 'owner.lock', 'Another MO2 process owns this bridge data directory')


@contextmanager
def _session_lock(root):
    fd = _lock_file(root, 'session.lock', 'Bridge session is being updated by another instance')
    try:
        yield
    finally:
        os.close(fd)


def publish_session(root, record):
    with _session_lock(root):
        path = contained_path(root, 'session.json')
        write_json(path, record)


def remove_owned_session(root, token):
    with _session_lock(root):
        path = contained_path(root, 'session.json')
        try:
            before = _identity(path.lstat())
            with path.open('rb') as stream:
                if _identity(os.fstat(stream.fileno())) != before:
                    return False
                raw = stream.read(_SESSION_LIMIT + 1)
            if len(raw) > _SESSION_LIMIT:
                return False
            record = json.loads(raw)
            recorded = record.get('token') if isinstance(record, dict) else None
            if (not isinstance(recorded, str) or not recorded.isascii()
                    or not hmac.compare_digest(token, recorded)
                    or _identity(path.lstat()) != before):
                return False
            path.unlink()
            return True
        except (FileNotFoundError, UnicodeError, json.JSONDecodeError, RecursionError):
            return False
