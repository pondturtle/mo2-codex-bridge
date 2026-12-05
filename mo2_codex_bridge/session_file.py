"""Publish and retire a bridge session under an installation-local lock."""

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


@contextmanager
def _session_lock(root):
    # Keep the lock filename after process exit. Removing it could split the
    # lock between a waiter with an open handle and the next publisher.
    path = contained_path(root, 'session.lock')
    try:
        _identity(path.lstat())
    except FileNotFoundError:
        pass
    with path.open('a+b') as stream:
        if _identity(os.fstat(stream.fileno())) != _identity(path.lstat()):
            raise ValueError('Bridge session lock path changed while opening')
        try:
            if os.name == 'nt':
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError('Bridge session is being updated by another instance') from error
        yield  # Closing the OS handle releases the lock, including on process exit.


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
