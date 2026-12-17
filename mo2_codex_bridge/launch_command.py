"""Read the internal launch prefix from an already pinned MO2 helper."""

import ctypes
import re
from ctypes import wintypes


_BUFFER_STATUSES = {0xC0000004, 0xC0000023, 0x80000005}
_COMMAND_LINE_LIMIT = 128 * 1024


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT),
                ("buffer", ctypes.c_void_p)]


def _command_line(query, process_handle):
    size = 512
    minimum = ctypes.sizeof(_UnicodeString)
    while size <= _COMMAND_LINE_LIMIT:
        buffer = ctypes.create_string_buffer(size)
        returned = wintypes.ULONG()
        # ProcessCommandLineInformation returns a UNICODE_STRING pointing
        # into this local buffer. Never dereference a remote address.
        status = query(process_handle, 60, buffer, size, ctypes.byref(returned)) & 0xFFFFFFFF
        if status in _BUFFER_STATUSES:
            size = max(size * 2, returned.value)
            continue
        if status or not minimum <= returned.value <= size:
            return None

        text = _UnicodeString.from_buffer_copy(buffer)
        if not text.buffer or not 0 < text.length <= text.maximum or text.length % 2 or text.maximum % 2:
            return None
        offset = text.buffer - ctypes.addressof(buffer)
        if offset < minimum or offset % 2 or offset + text.maximum > returned.value:
            return None
        try:
            value = buffer.raw[offset:offset + text.length].decode("utf-16-le")
        except UnicodeDecodeError:
            return None
        return value if "\0" not in value else None
    return None


def _launch_arguments(command):
    # MO2 2.5.2 emits exactly this prefix. Its internal LaunchCommand
    # splits at single spaces and treats escaped quotes specially. A more
    # permissive argv parser can report a different directory or target.
    field = r'"([^"\x00-\x1f]+)(?<!\\)"'
    prefix = re.match(field + r' (launch) ' + field + ' ' + field + r'(?= |\Z)', command)
    return prefix.groups() if prefix else None


def read_launch_command(query, process_handle):
    """Return only the helper image, launch verb, working directory and target."""
    if query is None or not process_handle or not hasattr(ctypes, "WinDLL"):
        return None
    try:
        command = _command_line(query, process_handle)
        return _launch_arguments(command) if command else None
    except OSError:
        return None
