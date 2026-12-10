"""Append a bridge audit row only to its verified ordinary local file."""

from contextlib import ExitStack, contextmanager
import ctypes
import json
import os
from pathlib import Path
import re
import stat

from .common import safe_existing_name
from .nexus_file_identity import (
    _FILE_FLAG_OPEN_REPARSE_POINT, _FILE_READ_ATTRIBUTES, _FILE_SHARE_READ,
    _FILE_TYPE_DISK, _OPEN_EXISTING, _REPARSE_POINT, _verify_windows_path,
    open_windows_file, windows_files,
)


_FILE_LIST_DIRECTORY = 1
_FILE_APPEND_DATA = 4
_FILE_SHARE_READ_WRITE = 3
_CREATE_NEW = 1


def _identity(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
            or getattr(info, 'st_file_attributes', 0) & _REPARSE_POINT):
        raise ValueError('Audit destination must be an ordinary, singly linked local file')
    return info.st_dev, info.st_ino


@contextmanager
def _hold_audit_directory(data):
    with ExitStack() as held:
        if os.name == 'nt':
            if not re.fullmatch(r'[A-Za-z]:\\', data.anchor) or windows_files().GetDriveTypeW(data.anchor) not in {2, 3, 6}:
                raise ValueError('Audit destination requires a local drive')
            # Each directory is opened without following reparse points. Keep
            # all handles without delete sharing until the row is written.
            for directory in (*reversed(data.parents), data):
                if directory != Path(data.anchor):
                    try:
                        fd = open_windows_file(directory, access=_FILE_LIST_DIRECTORY,
                                               sharing=_FILE_SHARE_READ_WRITE, directory=True)
                    except (OSError, ValueError) as error:
                        raise ValueError('Audit destination has a linked, inaccessible or changed directory') from error
                    held.callback(os.close, fd)
            yield None
        else:
            wanted = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory = os.open(data.anchor, wanted)
            held.callback(os.close, directory)
            for component in data.parts[1:]:
                directory = os.open(component, wanted, dir_fd=directory)
                held.callback(os.close, directory)
            yield directory


def _open_append(path, directory, *, create):
    if os.name != 'nt':
        flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        return os.open(path.name, flags, 0o600, dir_fd=directory)

    import msvcrt

    # FILE_APPEND_DATA without FILE_WRITE_DATA lets the kernel append only.
    # The leaf cannot be written through another handle or renamed while open.
    kernel = windows_files()
    name = '\\\\?\\' + str(path)
    handle = kernel.CreateFileW(name, _FILE_APPEND_DATA | _FILE_READ_ATTRIBUTES, _FILE_SHARE_READ, None,
                                _CREATE_NEW if create else _OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.GetFileType(handle) != _FILE_TYPE_DISK:
            raise ValueError('Audit destination is not a local disk file')
        try:
            _verify_windows_path(kernel, handle, name)
        except ValueError as error:
            raise ValueError('Audit handle did not resolve to the expected local file') from error
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise


def append_audit(data, row):
    """Append a single encoded row and report a failed write to its caller."""
    data = Path(data)
    if not data.is_absolute() or data == Path(data.anchor) or '..' in data.parts:
        raise ValueError('Audit destination requires an absolute bridge data directory')
    for component in data.parts[1:]:
        safe_existing_name(component)
    path = data / 'audit.jsonl'
    record = (json.dumps(row) + os.linesep).encode('utf-8')
    with _hold_audit_directory(data) as directory:
        try:
            before = _identity(path.lstat())
        except FileNotFoundError:
            before = None
        fd = _open_append(path, directory, create=before is None)
        try:
            current = _identity(path.lstat())
            if (before is not None and before != current) or current != _identity(os.fstat(fd)):
                raise ValueError('Audit destination changed while opening the file')
            if os.write(fd, record) != len(record):
                raise OSError('Incomplete audit write')
        finally:
            os.close(fd)
