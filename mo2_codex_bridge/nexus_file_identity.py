"""Read file identity and change evidence without reading its payload."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from functools import lru_cache
import os
from pathlib import Path
import stat
import struct


_REPARSE_POINT = 0x400
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_TYPE_DISK = 1
_FILE_BASIC_INFO = 0
_FILE_STANDARD_INFO = 1
_FILE_ATTRIBUTE_TAG_INFO = 9
_FILE_ID_INFO = 18
_FILE_READ_DATA = 1
_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_READ = 1
_FILE_SHARE_READ_WRITE = _FILE_SHARE_READ | 2
_FILE_SHARE_ALL = _FILE_SHARE_READ_WRITE | 4
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILETIME_UNIX_EPOCH = 116444736000000000
_FSCTL_READ_FILE_USN_DATA = 0x900EB


@lru_cache(maxsize=1)
def windows_files():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.UINT
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    kernel.GetFileType.restype = wintypes.DWORD
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                    wintypes.LPVOID, wintypes.DWORD]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                                                 wintypes.DWORD, wintypes.DWORD]
    kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel.GetVolumeInformationByHandleW.argtypes = [
        wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPDWORD,
        wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD,
    ]
    kernel.GetVolumeInformationByHandleW.restype = wintypes.BOOL
    kernel.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.LPDWORD, wintypes.LPVOID,
    ]
    kernel.DeviceIoControl.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


class _FileAttributeTag(ctypes.Structure):
    _fields_ = [("attributes", wintypes.DWORD), ("reparse_tag", wintypes.DWORD)]


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [("creation", ctypes.c_int64), ("access", ctypes.c_int64),
                ("write", ctypes.c_int64), ("change", ctypes.c_int64),
                ("attributes", wintypes.DWORD)]


class _FileStandardInfo(ctypes.Structure):
    _fields_ = [("allocation_size", ctypes.c_int64), ("end_of_file", ctypes.c_int64),
                ("links", wintypes.DWORD), ("delete_pending", ctypes.c_ubyte),
                ("directory", ctypes.c_ubyte)]


class _FileIdInfo(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_uint64), ("file_id", ctypes.c_ubyte * 16)]


def _lexical(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _raw_windows_file(kernel, path, access, sharing, directory=False):
    name = "\\\\?\\" + str(path)
    flags = _FILE_FLAG_OPEN_REPARSE_POINT
    if directory:
        flags |= _FILE_FLAG_BACKUP_SEMANTICS
    handle = kernel.CreateFileW(name, access, sharing, None, _OPEN_EXISTING, flags, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    return handle, name


def _verify_windows_path(kernel, handle, name):
    # Normalization must yield the expected path. Use a short buffer
    # for ordinary filenames and allow for UTF-16 surrogate pairs.
    units = len(name.encode("utf-16-le", "surrogatepass")) // 2
    final = ctypes.create_unicode_buffer(max(260, units + 1))
    length = kernel.GetFinalPathNameByHandleW(handle, final, len(final), 0)
    if not 0 < length < len(final) or _lexical(final.value) != _lexical(name):
        raise ValueError("The download handle did not resolve to its expected local path")


def open_windows_file(path: Path, *, access: int, sharing: int, directory: bool = False) -> int:
    """Open an existing non-reparse leaf and verify the actual handle path."""
    import msvcrt

    kernel = windows_files()
    handle, name = _raw_windows_file(kernel, path, access, sharing, directory)
    try:
        tag = _FileAttributeTag()
        if not kernel.GetFileInformationByHandleEx(handle, _FILE_ATTRIBUTE_TAG_INFO,
                                                   ctypes.byref(tag), ctypes.sizeof(tag)):
            raise ctypes.WinError(ctypes.get_last_error())
        if tag.attributes & _REPARSE_POINT:
            raise ValueError("A reparse point cannot be verified as a download file")
        if directory and not tag.attributes & _FILE_ATTRIBUTE_DIRECTORY:
            raise ValueError("The verified directory handle resolved to a file")
        _verify_windows_path(kernel, handle, name)
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise


def _directory_identity(info: os.stat_result) -> tuple[int, int]:
    if (not stat.S_ISDIR(info.st_mode) or not info.st_ino
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
        raise ValueError("Directory requires an ordinary path with a verifiable identity")
    return info.st_dev, info.st_ino


@contextmanager
def pin_directory(path: Path, *, verify_filesystem=False):
    """Keep the Windows directory identity fixed while accessing its descendants."""
    expected = _directory_identity(path.lstat())
    if os.name != "nt":
        yield True
        return
    # FILE_LIST_DIRECTORY uses the same access bit as FILE_READ_DATA. Omitting
    # delete sharing prevents a rename or removal while the handle is held.
    fd = open_windows_file(path, access=_FILE_READ_DATA, sharing=_FILE_SHARE_READ_WRITE, directory=True)
    try:
        if _directory_identity(os.fstat(fd)) != expected or _directory_identity(path.lstat()) != expected:
            raise ValueError("Directory changed while its identity was being pinned")
        yield supports_archive_hash_reuse(fd) if verify_filesystem else None
    finally:
        os.close(fd)


def _regular_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
        raise ValueError("Linked or nonregular download files cannot be verified")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink


def _windows_change_time(fd: int) -> int:
    import msvcrt

    native = _FileBasicInfo()
    if not windows_files().GetFileInformationByHandleEx(msvcrt.get_osfhandle(fd), _FILE_BASIC_INFO,
                                                       ctypes.byref(native), ctypes.sizeof(native)):
        raise ctypes.WinError(ctypes.get_last_error())
    if native.change <= 0 or native.attributes & _REPARSE_POINT:
        raise ValueError("The download file does not expose a stable change timestamp")
    return native.change


def file_change_time(fd: int) -> int:
    """Return the file change time from its open handle in native units."""
    if os.name == "nt":
        return _windows_change_time(fd)
    return os.fstat(fd).st_ctime_ns


def supports_archive_hash_reuse(fd: int) -> bool:
    """Check that the pinned file uses the tested Windows change-time semantics."""
    if os.name != "nt":
        return True
    import msvcrt

    filesystem = ctypes.create_unicode_buffer(32)
    return bool(windows_files().GetVolumeInformationByHandleW(
        msvcrt.get_osfhandle(fd), None, 0, None, None, None, filesystem, len(filesystem)
    )) and filesystem.value == "NTFS"


def _signature(fd: int) -> tuple[int, ...]:
    info = os.fstat(fd)
    identity = _regular_identity(info)
    # Python's Windows st_ctime can denote creation rather than change time.
    changed = file_change_time(fd) if os.name == "nt" else info.st_ctime_ns
    return (*identity, changed)


def file_handle_signature(fd: int) -> list[str]:
    """Return the exact signature stored for worker-verified file evidence."""
    return [str(value) for value in _signature(fd)]


def _file_usn(handle):
    """Return a per-file sequence number or None if the worker must pin and recheck bytes."""
    data = ctypes.create_string_buffer(1024)
    size = wintypes.DWORD()
    if not windows_files().DeviceIoControl(handle, _FSCTL_READ_FILE_USN_DATA, None, 0,
                                          data, len(data), ctypes.byref(size), None):
        return None
    length, version = struct.unpack_from('<IH', data)
    # USN_RECORD_V2 and V3 differ in the width of both file reference numbers.
    offset = {2: 24, 3: 40}.get(version)
    if offset is None or not offset + 8 <= length <= size.value <= len(data):
        return None
    usn = struct.unpack_from('<q', data, offset)[0]
    return str(usn) if usn > 0 else None


def download_signature(fd, signature):
    """Extend transient evidence only. Persistent file identities keep six fields."""
    if os.name != 'nt':
        return signature
    import msvcrt
    return [*signature, _file_usn(msvcrt.get_osfhandle(fd))]


def content_signature(fd):
    """Include the Windows change sequence for transient staged and rename checks."""
    return download_signature(fd, file_handle_signature(fd))


def _pinned_windows_signature(path: Path, *, download=False, held=None) -> list[str] | None:
    """Sample from a raw handle so a large group need not use one CRT descriptor per file."""
    kernel = windows_files()
    access = _FILE_READ_ATTRIBUTES | _FILE_READ_DATA
    handle, name = _raw_windows_file(kernel, path, access, _FILE_SHARE_READ)
    try:
        if kernel.GetFileType(handle) != _FILE_TYPE_DISK:
            raise ValueError("Linked or nonregular download files cannot be verified")
        # Obtain the attributes and change time from the same query. No CRT
        # fd, os.fstat, or second FileBasicInfo query is needed on this path.
        basic, standard, identity = _FileBasicInfo(), _FileStandardInfo(), _FileIdInfo()
        read_info = kernel.GetFileInformationByHandleEx
        if not read_info(handle, _FILE_BASIC_INFO, ctypes.byref(basic), ctypes.sizeof(basic)):
            return None
        if basic.change <= 0 or basic.attributes & (_REPARSE_POINT | _FILE_ATTRIBUTE_DIRECTORY):
            raise ValueError("Linked or nonregular download files cannot be verified")
        _verify_windows_path(kernel, handle, name)
        if not read_info(handle, _FILE_STANDARD_INFO, ctypes.byref(standard), ctypes.sizeof(standard)):
            return None
        if (standard.directory or standard.delete_pending or standard.links != 1
                or standard.end_of_file < 0):
            raise ValueError("Linked or nonregular download files cannot be verified")
        if not read_info(handle, _FILE_ID_INFO, ctypes.byref(identity), ctypes.sizeof(identity)):
            return None
        inode = int.from_bytes(bytes(identity.file_id), "little")
        if not inode:
            raise ValueError("The download file does not expose a stable identity")
        mtime_ns = (basic.write - _FILETIME_UNIX_EPOCH) * 100
        result = [str(value) for value in (identity.volume, inode, standard.end_of_file, mtime_ns,
                                          standard.links, basic.change)]
        if download:
            result.append(_file_usn(handle))
        if held is not None:
            held.callback(kernel.CloseHandle, handle)
            handle = None
        return result
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)


def pinned_path_change_signature(path: Path, *, download=False, held=None) -> list[str]:
    """Recheck a known leaf from a handle that denies concurrent writes and renames."""
    if os.name != "nt":
        return path_change_signature(path, deny_writers=True)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("The download file must have an absolute local path")
    signature = _pinned_windows_signature(path, download=download, held=held)
    if signature is not None:
        return signature
    # Drivers with missing native metadata must still supply an exact proof
    # via the same restricted open and existing signature implementation.
    fd = open_windows_file(path, access=_FILE_READ_ATTRIBUTES | _FILE_READ_DATA, sharing=_FILE_SHARE_READ)
    try:
        signature = file_handle_signature(fd)
        if download:
            signature = download_signature(fd, signature)
        if held is not None:
            held.callback(os.close, fd)
            fd = None
        return signature
    finally:
        if fd is not None:
            os.close(fd)


def path_change_signature(path: Path, *, deny_writers: bool = False, download=False, held=None) -> list[str]:
    """Observe an expected leaf without reading bytes, optionally refusing Windows writers."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("The download file must have an absolute local path")
    before = _regular_identity(path.lstat())
    if os.name == 'nt' and held is not None and deny_writers:
        signature = pinned_path_change_signature(path, download=download, held=held)
        if (signature[:5] != list(map(str, before)) or _regular_identity(path.lstat()) != before):
            raise ValueError("The download file changed while checking its identity")
        return signature
    if os.name == "nt":
        access, sharing = _FILE_READ_ATTRIBUTES, _FILE_SHARE_ALL
        if deny_writers:
            # Attribute-only opens do not participate in sharing checks.
            access |= _FILE_READ_DATA
            sharing = _FILE_SHARE_READ
        fd = open_windows_file(path, access=access, sharing=sharing)
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        signature = _signature(fd)
        after = path.lstat()
        if (signature[:-1] != before or _regular_identity(after) != before
                or (os.name != "nt" and after.st_ctime_ns != signature[-1])):
            raise ValueError("The download file changed while checking its identity")
        result = [str(value) for value in signature]
        return download_signature(fd, result) if download else result
    finally:
        os.close(fd)
