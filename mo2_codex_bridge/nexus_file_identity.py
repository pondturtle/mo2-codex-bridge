"""Read file identity and change evidence without reading its payload."""
import ctypes
from ctypes import wintypes
from functools import lru_cache
import os
from pathlib import Path
import stat


_REPARSE_POINT = 0x400
_FILE_BASIC_INFO = 0
_FILE_ATTRIBUTE_TAG_INFO = 9
_FILE_READ_DATA = 1
_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_READ = 1
_FILE_SHARE_ALL = _FILE_SHARE_READ | 2 | 4
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000


@lru_cache(maxsize=1)
def windows_files():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.UINT
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                    wintypes.LPVOID, wintypes.DWORD]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                                                 wintypes.DWORD, wintypes.DWORD]
    kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


class _FileAttributeTag(ctypes.Structure):
    _fields_ = [("attributes", wintypes.DWORD), ("reparse_tag", wintypes.DWORD)]


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [("creation", ctypes.c_int64), ("access", ctypes.c_int64),
                ("write", ctypes.c_int64), ("change", ctypes.c_int64),
                ("attributes", wintypes.DWORD)]


def _lexical(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def open_windows_file(path: Path, *, access: int, sharing: int) -> int:
    """Open an existing non-reparse leaf and verify the actual handle path."""
    import msvcrt

    kernel = windows_files()
    name = "\\\\?\\" + str(path)
    handle = kernel.CreateFileW(name, access, sharing, None, _OPEN_EXISTING,
                                _FILE_FLAG_OPEN_REPARSE_POINT, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        tag = _FileAttributeTag()
        if not kernel.GetFileInformationByHandleEx(handle, _FILE_ATTRIBUTE_TAG_INFO,
                                                   ctypes.byref(tag), ctypes.sizeof(tag)):
            raise ctypes.WinError(ctypes.get_last_error())
        if tag.attributes & _REPARSE_POINT:
            raise ValueError("A reparse point cannot be verified as a download file")
        # Normalization must yield the expected path. Use a short buffer
        # for ordinary filenames and allow for UTF-16 surrogate pairs.
        units = len(name.encode("utf-16-le", "surrogatepass")) // 2
        final = ctypes.create_unicode_buffer(max(260, units + 1))
        length = kernel.GetFinalPathNameByHandleW(handle, final, len(final), 0)
        if not 0 < length < len(final) or _lexical(final.value) != _lexical(name):
            raise ValueError("The download handle did not resolve to its expected local path")
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise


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


def _signature(fd: int) -> tuple[int, ...]:
    info = os.fstat(fd)
    identity = _regular_identity(info)
    # Python's Windows st_ctime can denote creation rather than change time.
    changed = file_change_time(fd) if os.name == "nt" else info.st_ctime_ns
    return (*identity, changed)


def file_handle_signature(fd: int) -> list[str]:
    """Return the exact signature stored for worker-verified file evidence."""
    return [str(value) for value in _signature(fd)]


def path_change_signature(path: Path, *, deny_writers: bool = False) -> list[str]:
    """Observe an expected leaf without reading bytes, optionally refusing Windows writers."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("The download file must have an absolute local path")
    before = _regular_identity(path.lstat())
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
        return [str(value) for value in signature]
    finally:
        os.close(fd)
