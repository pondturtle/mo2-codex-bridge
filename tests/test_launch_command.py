import ctypes
import os
import unittest
from ctypes import wintypes
from unittest.mock import patch

from mo2_codex_bridge import launch_command


_HEADER = ctypes.sizeof(launch_command._UnicodeString)
_PREFIX = (r"C:\App Dir\ModOrganizer.exe", "launch", r"G:\Game", r"G:\Game\Data\Pandora Engine+.exe")
_COMMAND = '"{}" {} "{}" "{}" --fixture-private-value'.format(*_PREFIX)


class CommandQuery:
    def __init__(self, raw, *, offset=_HEADER, length=None, maximum=None, report_extra=0):
        self.raw = raw
        self.offset = offset
        self.length = len(raw) if length is None else length
        self.maximum = len(raw) + 2 if maximum is None else maximum
        self.report_extra = report_extra
        self.sizes = []

    def __call__(self, handle, info_class, buffer, size, pointer):
        assert handle == 42 and info_class == 60
        self.sizes.append(size)
        returned = ctypes.cast(pointer, ctypes.POINTER(wintypes.ULONG))
        used = _HEADER + len(self.raw) + 2
        returned[0] = used + self.report_extra
        if size < used:
            return 0xC0000004
        base = ctypes.addressof(buffer)
        header = launch_command._UnicodeString(self.length, self.maximum, base + self.offset)
        ctypes.memmove(base, ctypes.byref(header), _HEADER)
        ctypes.memmove(base + _HEADER, self.raw, len(self.raw))
        return 0


class LaunchCommandTests(unittest.TestCase):
    def test_reads_bounded_command_after_buffer_growth(self):
        command = _COMMAND + " " + "q" * 600
        query = CommandQuery(command.encode("utf-16-le"))
        self.assertEqual(launch_command._command_line(query, 42), command)
        self.assertEqual(len(query.sizes), 2)
        self.assertTrue(all(size <= launch_command._COMMAND_LINE_LIMIT for size in query.sizes))

    def test_rejects_invalid_pointer_and_reported_sizes(self):
        raw = _COMMAND.encode("utf-16-le")
        for damage in ({"offset": _HEADER - 2}, {"offset": _HEADER + 1},
                       {"offset": 4096}, {"length": len(raw) - 1},
                       {"maximum": len(raw) - 2}, {"maximum": len(raw) + 4},
                       {"report_extra": 512}):
            with self.subTest(damage=damage):
                self.assertIsNone(launch_command._command_line(CommandQuery(raw, **damage), 42))

    def test_rejects_invalid_unicode_and_embedded_null(self):
        for raw in (b"\x00\xd8", "\0launch".encode("utf-16-le")):
            with self.subTest(raw=raw):
                self.assertIsNone(launch_command._command_line(CommandQuery(raw), 42))

    def test_denied_or_unbounded_kernel_queries_do_not_retry(self):
        for status, need in ((0xC0000022, 0), (0xC0000004, launch_command._COMMAND_LINE_LIMIT + 1)):
            sizes = []

            def reject(handle, info_class, buffer, size, pointer):
                sizes.append(size)
                ctypes.cast(pointer, ctypes.POINTER(wintypes.ULONG))[0] = need
                return status

            with self.subTest(status=status):
                self.assertIsNone(launch_command._command_line(reject, 42))
                self.assertEqual(len(sizes), 1)

    @unittest.skipUnless(os.name == "nt", "uses the Windows argument parser")
    def test_native_parser_returns_only_launch_prefix(self):
        query = CommandQuery(_COMMAND.encode("utf-16-le"))
        self.assertEqual(launch_command.read_launch_command(query, 42), _PREFIX)
        for command in ('"ModOrganizer.exe" run "tool.exe"', '"ModOrganizer.exe" launch "cwd"',
                        '"ModOrganizer.exe" launch "" "tool.exe"'):
            with self.subTest(command=command):
                self.assertIsNone(launch_command.read_launch_command(CommandQuery(command.encode("utf-16-le")), 42))

    @unittest.skipUnless(os.name == "nt", "uses an own-process Windows handle")
    def test_native_query_reads_the_current_fixture_process(self):
        kernel = ctypes.WinDLL("kernel32", winmode=0x800)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        query = ctypes.WinDLL("ntdll", winmode=0x800).NtQueryInformationProcess
        query.argtypes = (wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
                          wintypes.ULONG, ctypes.POINTER(wintypes.ULONG))
        query.restype = wintypes.LONG
        with patch.object(launch_command, "_launch_arguments", return_value=_PREFIX) as parser:
            self.assertEqual(launch_command.read_launch_command(query, kernel.GetCurrentProcess()), _PREFIX)
            parser.assert_called_once()
