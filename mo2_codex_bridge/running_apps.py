"""Conservative MO2 launch guard; callback counts are not process identities.

MO2 2.5.2 supplies neither PID nor a canceled/failed-start callback. A pending
attempt is therefore never cleared merely by elapsed time or an empty scan.
Only finished callbacks discharge attempts. Native Skyrim and direct tool
tracking tie completion to specific Windows process generations.
"""
import ctypes
import ntpath
import os
import stat
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from ctypes import wintypes
from itertools import islice
from threading import current_thread
from types import MappingProxyType

from .launch_command import read_launch_command
from .steam_bootstrap import SteamBootstrap


_PENDING_COMPLETION_STATES = {"waiting_for_process_exits", "checking_survivors"}
_DEFAULT_DIRECTORY = object()


def path_key(value):
    value = str(value)
    if not value or not ntpath.isabs(value):
        raise ValueError("An absolute launched executable path is required")
    return ntpath.normcase(ntpath.normpath(value))


def _launch_path(value, *, directory=False):
    """Require a complete Windows path without lossy component normalization."""
    if type(value) is not str:
        raise ValueError("An absolute Windows launch path is required")
    path = value.replace("/", "\\")
    drive, tail = ntpath.splitdrive(path)
    if directory and len(tail) > 1 and tail.endswith("\\"):
        path, tail = path[:-1], tail[:-1]
    local = len(drive) == 2 and drive[0].isascii() and drive[0].isalpha() and drive[1] == ":"
    unc = drive.startswith("\\\\") and len(drive.split("\\")) == 4 and all(drive[2:].split("\\"))
    if (not (local or unc) or not tail.startswith("\\") or path.startswith(("\\\\?\\", "\\\\.\\"))
            or ntpath.normpath(path) != path or any(ord(c) < 32 or c in '"<>|*?' for c in path)
            or ":" in tail or any(part.endswith((" ", ".")) for part in tail.split("\\"))):
        raise ValueError("Invalid or ambiguous Windows launch path")
    return ntpath.normcase(path)


def _filetime(value):
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


class _ProcessHandle:
    def __init__(self, kernel, handle, pid, expected=None, *, lifetime_only=False):
        self.kernel = kernel
        self.handle = handle
        self.pid = pid
        self._created = None
        if lifetime_only:
            # Image queries can fail on an otherwise queryable exited object.
            # A lifetime handle is only for the orphan's possible parent.
            if expected is not None:
                raise ValueError("Image identity required")
            return
        try:
            self.executable = self._image_name(0)
        except OSError:
            if expected is None:
                raise
            # Once a process ends, the DOS-name query can fail while its NT
            # image name is still available on a retained process object.
            # Accept only an exact local volume mapping of the expected path.
            drive, tail = ntpath.splitdrive(expected)
            if len(drive) != 2 or not drive[0].isascii() or not drive[0].isalpha() or not tail.startswith("\\"):
                raise
            mapping = ctypes.create_unicode_buffer(32768)
            if not kernel.QueryDosDeviceW(drive, mapping, len(mapping)):
                raise ctypes.WinError(ctypes.get_last_error())
            target = ntpath.normcase(mapping.value)
            if not target.startswith("\\device\\") or ntpath.normcase(self._image_name(1)) != target + tail:
                raise ValueError("Native process image did not match the expected SKSE loader")
            self.executable = expected

    def _image_name(self, flags):
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not self.kernel.QueryFullProcessImageNameW(self.handle, flags, buffer, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.value

    @property
    def created(self):
        if self._created is None:
            self._created, _ = self._times()
        return self._created

    def _times(self):
        times = [wintypes.FILETIME() for _ in range(4)]
        if not self.kernel.GetProcessTimes(self.handle, *(ctypes.byref(item) for item in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return _filetime(times[0]), _filetime(times[1])

    def exit_time(self):
        result = self.kernel.WaitForSingleObject(self.handle, 0)
        if result == 258:  # WAIT_TIMEOUT: the process handle is not signaled.
            return None
        if result != 0:  # WAIT_OBJECT_0 is the only successful result here.
            raise ctypes.WinError(ctypes.get_last_error())
        created, exited = self._times()
        if created != self.created or not exited or exited < created:
            raise OSError("Process exit time did not match its recorded identity")
        return exited

    def exit_code(self):
        code = wintypes.DWORD()
        if not self.kernel.GetExitCodeProcess(self.handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value

    def close(self):
        if self.handle is not None:
            handle, self.handle = self.handle, None
            self.kernel.CloseHandle(handle)


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", wintypes.USHORT), ("max_length", wintypes.USHORT),
                ("buffer", ctypes.c_void_p)]


class _BasicProcessInformation(ctypes.Structure):
    _fields_ = [("next_offset", wintypes.ULONG), ("pid", wintypes.HANDLE),
                ("parent_pid", wintypes.HANDLE), ("sequence", ctypes.c_uint64),
                ("image", _UnicodeString)]


class _PinnedProcessInformation(ctypes.Structure):
    # ProcessBasicInformation on a single retained process handle. Distinct
    # from the SystemBasicProcessInformation enumeration above.
    _fields_ = [("status", wintypes.LONG), ("peb", ctypes.c_void_p),
                ("affinity", ctypes.c_size_t), ("priority", wintypes.LONG),
                ("pid", ctypes.c_size_t), ("parent_pid", ctypes.c_size_t)]


class _ProcessTelemetryHeader(ctypes.Structure):
    # PROCESS_TELEMETRY_ID_INFORMATION prefix through BootId. No fields
    # after BootId (such as image or command-line offsets) are consumed.
    _fields_ = [("header_size", wintypes.ULONG), ("pid", wintypes.ULONG),
                ("start_key", ctypes.c_uint64), ("created", ctypes.c_uint64),
                ("interrupt_time", ctypes.c_uint64), ("unbiased_time", ctypes.c_uint64),
                ("sequence", ctypes.c_uint64), ("session_created", ctypes.c_uint64),
                ("session_id", wintypes.ULONG), ("boot_id", wintypes.ULONG)]


class _ProcessSequencesUnsupported(OSError):
    """The Windows kernel does not implement the process sequence query."""


class WindowsProcessObserver:
    """Read exact executable lifetimes and process-generation metadata."""
    def __init__(self):
        if os.name != "nt":
            raise OSError("Windows process observation is unavailable")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel = kernel
        self.owner_pid = os.getpid()
        query = getattr(ctypes.WinDLL("ntdll"), "NtQueryInformationProcess", None)
        if query is not None:
            query.argtypes = [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
                              wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
            query.restype = wintypes.LONG
        self._query_process = query

        class Entry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]
        self.Entry = Entry
        kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
        kernel.Process32FirstW.restype = kernel.Process32NextW.restype = wintypes.BOOL
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                     wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        kernel.GetSystemTimePreciseAsFileTime.argtypes = [ctypes.POINTER(wintypes.FILETIME)]
        kernel.GetSystemTimePreciseAsFileTime.restype = None
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD

        kernel.QueryDosDeviceW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        kernel.QueryDosDeviceW.restype = wintypes.DWORD
        try:
            realtime = ctypes.WinDLL("api-ms-win-core-realtime-l1-1-0", winmode=0x800)  # System32
            interrupt_clock = getattr(realtime, "QueryInterruptTimePrecise", None)
        except OSError:
            interrupt_clock = None
        if interrupt_clock is not None:
            interrupt_clock.argtypes = [ctypes.POINTER(ctypes.c_uint64)]
            interrupt_clock.restype = None
        self._interrupt_clock = interrupt_clock
        kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        kernel.GetDriveTypeW.restype = wintypes.UINT

    def identities(self):
        """Read parent PIDs and process sequences from one Windows snapshot."""
        query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
        query.argtypes = [wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
        query.restype = wintypes.LONG
        size = 65536
        while size <= 16777216:
            buffer = ctypes.create_string_buffer(size)
            returned = wintypes.ULONG()
            status = query(252, buffer, size, ctypes.byref(returned)) & 0xffffffff
            if status in (0xc0000004, 0xc0000023):  # Buffer too small.
                size = max(size * 2, returned.value)
                continue
            if status in (0xc0000002, 0xc0000003, 0xc00000bb):
                raise _ProcessSequencesUnsupported("Windows does not support process sequence snapshots")
            if status != 0:
                raise OSError(f"Windows process sequence snapshot unavailable (0x{status:08x})")
            if returned.value > size:
                raise ValueError("Windows process snapshot exceeded its buffer")
            return self._sequence_rows(buffer, returned.value)
        raise OSError("Windows process sequence snapshot exceeded its size limit")

    @staticmethod
    def _sequence_rows(buffer, used):
        # SystemBasicProcessInformation is supported on modern Windows 11.
        # Only this fixed header is read. Image pointers are not dereferenced.
        minimum = ctypes.sizeof(_BasicProcessInformation)
        alignment = ctypes.alignment(_BasicProcessInformation)
        offset = 0
        keys = {}
        while offset + minimum <= used:
            entry = _BasicProcessInformation.from_buffer_copy(buffer, offset)
            if entry.pid is not None:
                if entry.pid in keys:
                    raise ValueError("Duplicate PID in Windows process sequence snapshot")
                keys[entry.pid] = (entry.parent_pid or 0, entry.sequence)
            if entry.next_offset == 0 and keys:
                return keys
            if entry.next_offset < minimum or entry.next_offset % alignment:
                break
            offset += entry.next_offset
        raise ValueError("Incomplete Windows process sequence snapshot")

    def birth_stamp(self, pid, sequence):
        """Return the boot ID and interrupt-time birth of the exact generation."""
        handle = self.kernel.OpenProcess(0x1000, False, pid)  # Query-only access.
        if not handle:
            return None
        try:
            return self._handle_birth(handle, pid, sequence)
        finally:
            self.kernel.CloseHandle(handle)

    def _handle_telemetry(self, handle, pid, sequence=None):
        query = self._query_process
        if query is None:
            return None
        size = 512
        minimum = ctypes.sizeof(_ProcessTelemetryHeader)
        while size <= 256 * 1024:
            buffer = ctypes.create_string_buffer(size)
            returned = wintypes.ULONG()
            status = query(handle, 64, buffer, size, ctypes.byref(returned)) & 0xffffffff
            if status in (0xc0000004, 0xc0000023, 0x80000005):
                size = max(size * 2, returned.value)
                continue
            if status != 0 or not minimum <= returned.value <= size:
                return None
            entry = _ProcessTelemetryHeader.from_buffer_copy(buffer)
            if (not minimum <= entry.header_size <= returned.value or entry.pid != pid
                    or (sequence is not None and entry.sequence != sequence) or not entry.interrupt_time):
                return None
            return entry
        return None

    def _handle_birth(self, handle, pid, sequence=None):
        entry = self._handle_telemetry(handle, pid, sequence)
        return (entry.boot_id, entry.interrupt_time) if entry is not None else None

    def pinned_sequence(self, process):
        """Bind a held SKSE or game handle to its Windows process generation."""
        entry = self._handle_telemetry(process.handle, process.pid)
        if entry is None:
            raise ValueError("The pinned launch process generation could not be verified")
        return entry.sequence

    def pinned_parent(self, process):
        """Read the recorded parent from the same object as the loader exit."""
        entry = _PinnedProcessInformation()
        returned = wintypes.ULONG()
        size = ctypes.sizeof(entry)
        if (self._query_process is None or not process.handle
                or self._query_process(process.handle, 0, ctypes.byref(entry), size, ctypes.byref(returned))
                or returned.value != size or entry.pid != process.pid or not entry.parent_pid):
            raise ValueError("The retained SKSE launcher parent could not be verified")
        return entry.parent_pid

    def pinned_birth(self, process):
        """Keep using the pinned loader handle even after it has exited."""
        return self._handle_birth(process.handle, process.pid)

    def interrupt_clock(self):
        if self._interrupt_clock is None:
            return None
        value = ctypes.c_uint64()
        self._interrupt_clock(ctypes.byref(value))
        return value.value

    def steam_executable(self):
        import winreg

        # Exact registry value used by MO2 2.5.2 startSteam. Never read
        # Steam's login, command line, or any other registry value.
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam",
                            access=winreg.KEY_QUERY_VALUE) as key:
            value, kind = winreg.QueryValueEx(key, "SteamExe")
        if kind != winreg.REG_SZ or not isinstance(value, str) or ntpath.basename(value).casefold() != "steam.exe":
            return None
        return self._plain_local_image(value)

    def process_image(self, pid, sequence):
        """Correlate the full image path with the generation on the same handle."""
        process = self._open(pid, 0x1000, allow_departed=True)
        if process is None:
            return None
        try:
            if self._handle_birth(process.handle, pid, sequence) is None:
                return None
            return self._plain_local_image(process.executable)
        finally:
            process.close()

    def _plain_local_image(self, value):
        path = path_key(value)
        drive, tail = ntpath.splitdrive(path)
        if (len(drive) != 2 or not drive[0].isascii() or not drive[0].isalpha()
                or drive[1] != ":" or not tail.startswith("\\") or ":" in tail
                or self.kernel.GetDriveTypeW(drive + "\\") != 3):  # DRIVE_FIXED
            return None
        entry = os.lstat(path)
        if not stat.S_ISREG(entry.st_mode):
            return None
        current = path
        while True:
            if entry.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return None
            parent = ntpath.dirname(current)
            if current == parent:
                return path
            current = parent
            entry = os.lstat(current)
            if not stat.S_ISDIR(entry.st_mode):
                return None

    def clock(self):
        now = wintypes.FILETIME()
        self.kernel.GetSystemTimePreciseAsFileTime(ctypes.byref(now))
        return _filetime(now)

    def snapshot(self):
        snapshot = self.kernel.CreateToolhelp32Snapshot(0x00000002, 0)
        if snapshot in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        rows = {}
        try:
            entry = self.Entry()
            entry.dwSize = ctypes.sizeof(entry)
            ok = self.kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
            while ok:
                pid = int(entry.th32ProcessID)
                if pid in rows:
                    raise ValueError("Duplicate process ID in Windows process snapshot")
                rows[pid] = (int(entry.th32ParentProcessID), entry.szExeFile)
                ok = self.kernel.Process32NextW(snapshot, ctypes.byref(entry))
            if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.kernel.CloseHandle(snapshot)
        return rows

    def _open(self, pid, access, allow_departed=False, *, expected=None, lifetime_only=False):
        handle = self.kernel.OpenProcess(access, False, pid)
        if not handle:
            code = ctypes.get_last_error()
            if allow_departed and code in {87, 1168}:
                return None
            raise ctypes.WinError(code)
        try:
            return _ProcessHandle(self.kernel, handle, pid, expected, lifetime_only=lifetime_only)
        except BaseException:
            self.kernel.CloseHandle(handle)
            raise

    def pin(self, pid):
        # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE. No write access.
        return self._open(pid, 0x101000)

    def pin_lifetime(self, pid):
        return self._open(pid, 0x101000, lifetime_only=True)

    def launch_command(self, process):
        return read_launch_command(self._query_process, process.handle)

    def pin_exited(self, pid, expected):
        return self._open(pid, 0x101000, expected=expected)

    def __call__(self, executable):
        expected = path_key(executable)
        basename = ntpath.basename(expected)
        rows = self.snapshot()
        parent_ids = {ppid for ppid, _ in rows.values()}
        matches = []
        for pid, (_, name) in rows.items():
            if name.casefold() != basename:
                continue
            process = self._open(pid, 0x1000, allow_departed=True)
            if process is None:
                continue
            try:
                if path_key(process.executable) == expected:
                    matches.append({"pid": pid, "created": process.created,
                                    "executable": process.executable,
                                    "children_observed": pid in parent_ids})
            finally:
                process.close()
        return matches


class _ProcessLineage:
    """Retain only survivors with process-generation evidence tied to the launch."""

    _MAX_SEQUENCES = 65536
    _MAX_BIRTH_QUERIES = 32

    def __init__(self, owner_pid, baseline, birth_stamp=None, *, pinned_only=False):
        self.owner_pid = owner_pid
        self.baseline = dict(baseline)
        self.previous = {}
        self.seen = {}
        self.parent_links = {}
        self._first_parents = {}
        self._possible_parents = {}
        self._birth_stamp = birth_stamp
        self._births = {}
        self._next_probe = 0
        self._unresolved_reasons = {}
        self.protected_sequences = set()
        self._owner_sequences = set()
        self._unresolved_roots = set()
        self._suspected_workers = {}
        self._pending_workers = {}
        self._track_unresolved_parents = pinned_only

        self.observe(baseline)
        self._baseline_sequences = {entry[1] for entry in self.baseline.values()}
        if not pinned_only:
            # Raw baseline PPIDs become possible edges, never independent
            # launch roots. A baseline child can predate the current MO2 PID.
            self._owner_sequences.add(self.baseline[owner_pid][1])

    def observe(self, rows, related=None, *, recover=False, worker_check=None, worker_names=None):
        if (len(rows) > self._MAX_SEQUENCES or self.owner_pid not in rows
                or rows[self.owner_pid] != self.baseline.get(self.owner_pid)):
            raise ValueError("Incomplete Windows ancestry snapshot or lost MO2 process identity")

        related = {} if related is None else related
        newly_pinned = {}
        for pid, sequence in related.items():
            row = rows.get(pid)
            past = self.seen.get(sequence)
            if (type(pid) is not int or pid <= 0 or type(sequence) is not int or sequence < 0
                    or (row is not None and row[1] != sequence)
                    or (past is not None and past[0] != pid)):
                raise ValueError("The ancestry snapshot disagrees with a pinned launch process")
            if sequence not in self.protected_sequences:
                newly_pinned[pid] = sequence
            self.protected_sequences.add(sequence)

        for pid, (parent, sequence) in rows.items():
            if (type(pid) is not int or pid <= 0 or type(parent) is not int or parent < 0
                    or type(sequence) is not int or sequence < 0):
                raise ValueError("Invalid Windows process ancestry identity")
            fingerprint = (pid, parent)
            if sequence in self.seen:
                if self.seen[sequence] != fingerprint or self.previous.get(pid) != (parent, sequence):
                    raise ValueError("Contradictory Windows process ancestry identity")
                if (parent in newly_pinned and parent != pid and sequence not in self.parent_links
                        and self.baseline.get(pid) != (parent, sequence)):
                    # An exited loader can be pinned after this child first
                    # appeared. Its retained handle adds one possible parent
                    # generation without overriding an already proved edge.
                    self._possible_parents.setdefault(sequence, set()).add(newly_pinned[parent])
                continue
            if len(self.seen) >= self._MAX_SEQUENCES:
                raise ValueError("Launch process ancestry history reached its capacity")
            self.seen[sequence] = fingerprint
            if parent == pid:
                continue

            current_parent = rows.get(parent)
            previous_parent = self.previous.get(parent)
            if (worker_check is not None and parent > 0 and current_parent is None
                    and previous_parent is None and parent not in related and pid not in related):
                # This Toolhelp sample can be the only trace of a short-lived
                # parent. Keep it by worker generation before budgeting handles.
                if (worker_names is not None and parent in worker_names and worker_names[parent][0] in related
                        and (pid not in worker_names or worker_names[pid][0] == parent)):
                    self._suspected_workers[sequence] = (
                        "A possible SKSE intermediary disappeared between Windows snapshots")
                else:
                    self._pending_workers[sequence] = (pid, parent)
            if current_parent is not None:
                self._first_parents[sequence] = current_parent[1]
            verify_direct_parent = (self._track_unresolved_parents and parent > 0
                                    and self.baseline.get(pid) != (parent, sequence)
                                    and (current_parent is None or current_parent != self.baseline.get(parent)))
            if verify_direct_parent:
                # A process with an in-window PPID can have outlived an
                # intermediary that exited before the first sample. A live
                # replacement is only an explanation if it predates the child.
                self._unresolved_roots.add(sequence)
            if not verify_direct_parent and previous_parent is not None and previous_parent == current_parent:
                # This parent generation was already present before the
                # child appeared and still exists in the same snapshot.
                self.parent_links[sequence] = previous_parent[1]
            else:
                # A first-seen parent or an immediately departed parent is
                # a possible link. Keep the exact generations, even after
                # the corresponding PIDs have been recycled.
                possible = {entry[1] for entry in (previous_parent, current_parent) if entry is not None}
                if parent in related:
                    possible.add(related[parent])
                if possible:
                    self._possible_parents[sequence] = possible
        # One bounded check per new, otherwise disconnected SKSE orphan.
        # An unexamined generation (including a vanished one with live
        # descendants) stays unresolved, never certified by a timeout.
        if self._pending_workers:
            for sequence in list(islice(self._pending_workers, self._MAX_BIRTH_QUERIES // 2)):
                pid, parent = self._pending_workers.pop(sequence)
                reason = (worker_check(pid, parent, sequence) if rows.get(pid) == (parent, sequence)
                          else "Worker exited before its parent could be checked")
                if reason:
                    self._suspected_workers[sequence] = reason
        self.previous = dict(rows)
        scoped = self._launch_sequences()
        if recover:
            self._recover_links(rows, scoped)
            scoped = self._launch_sequences()
        return {pid for pid, entry in rows.items()
                if self.baseline.get(pid) != entry and entry[1] in scoped}

    def _launch_sequences(self):
        children = {}
        for child, parent in self.parent_links.items():
            children.setdefault(parent, []).append(child)
        for child, parents in self._possible_parents.items():
            for parent in parents:
                children.setdefault(parent, []).append(child)
        related = self._owner_sequences | self.protected_sequences | self._unresolved_roots
        related.update(self._suspected_workers)
        related.update(self._pending_workers)
        pending = list(related)
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in related:
                    related.add(child)
                    pending.append(child)
        return related

    def _baseline_edges_for_survivors(self, rows, scoped):
        """Find provisional baseline edges on the paths of new live survivors."""
        if not self._owner_sequences:
            return
        roots = self._owner_sequences | self.protected_sequences
        pending = [entry[1] for pid, entry in rows.items()
                   if entry[1] in scoped and self.baseline.get(pid) != entry]
        visited = set()
        while pending:
            sequence = pending.pop()
            if sequence in visited or sequence in roots:
                continue
            visited.add(sequence)
            if sequence in self.parent_links:
                parent_sequence = self.parent_links[sequence]
                if parent_sequence in scoped:
                    pending.append(parent_sequence)
                continue
            possible = self._possible_parents.get(sequence, set())
            pending.extend(possible & scoped)
            if sequence in self._baseline_sequences and possible:
                pid, parent = self.seen[sequence]
                expected_parent = self.baseline.get(parent)
                if expected_parent is not None and expected_parent[1] in possible:
                    yield pid, sequence, parent, expected_parent[1]

    def exclude_older_baseline_owner_links(self):
        """Check direct baseline edges while their exact generations are still available."""
        excluded = []
        if not callable(self._birth_stamp):
            return excluded
        owner_sequence = self.baseline[self.owner_pid][1]
        candidates = [
            (pid, sequence) for pid, (parent, sequence) in self.baseline.items()
            if parent == self.owner_pid and owner_sequence in self._possible_parents.get(sequence, ())
        ]
        if not candidates:
            return excluded
        owner_birth = self._get_birth(self.owner_pid, owner_sequence)
        if owner_birth is None:
            return excluded
        # A pre-existing process can leave a survivor after its own birth
        # evidence disappears. Rule out only the impossible MO2 generation.
        for pid, sequence in candidates[:self._MAX_BIRTH_QUERIES - 1]:
            birth = self._get_birth(pid, sequence)
            if birth is None or birth[0] != owner_birth[0] or birth[1] >= owner_birth[1]:
                continue
            self._possible_parents[sequence].discard(owner_sequence)
            excluded.append({
                "pid": pid, "sequence": sequence,
                "parent_pid": self.owner_pid, "parent_sequence": owner_sequence,
                "boot_id": birth[0], "birth_interrupt_time": birth[1],
                "parent_birth_interrupt_time": owner_birth[1],
            })
        return excluded

    def _recover_links(self, rows, scoped):
        """Check candidate generations without probing stable external branches."""
        candidates = list(self._baseline_edges_for_survivors(rows, scoped))
        self._unresolved_reasons = {}
        for pid, (parent, sequence) in rows.items():
            if sequence not in scoped or sequence in self.protected_sequences:
                continue
            potential = self._possible_parents.get(sequence)
            if not potential or self.baseline.get(pid) == (parent, sequence):
                continue
            current_parent = rows.get(parent)
            if current_parent is None or current_parent[1] not in potential:
                self._unresolved_reasons[sequence] = "A launch-linked parent generation is no longer observable"
            else:
                candidates.append((pid, sequence, parent, current_parent[1]))
        if not candidates:
            return
        if not callable(self._birth_stamp):
            self._unresolved_reasons.update((seq, "Launch-linked process birth evidence is unavailable")
                                            for _, seq, _, _ in candidates)
            return

        # Rotate within the launch scope so unrelated Windows processes
        # cannot consume the birth-query budget.
        start = self._next_probe % len(candidates)
        ordered = candidates[start:] + candidates[:start]
        attempted = min(len(ordered), self._MAX_BIRTH_QUERIES // 2)
        self._next_probe = start + attempted
        for index, (pid, sequence, parent, parent_sequence) in enumerate(ordered):
            if index >= attempted:
                self._unresolved_reasons[sequence] = "Waiting to check a launch-linked parent generation"
                continue
            child_birth = self._get_birth(pid, sequence)
            parent_birth = self._get_birth(parent, parent_sequence)
            if child_birth is None or parent_birth is None or parent_birth[0] != child_birth[0]:
                self._unresolved_reasons[sequence] = "Launch-linked process birth evidence is unavailable"
            elif parent_birth[1] < child_birth[1]:
                self.parent_links[sequence] = parent_sequence
                self._possible_parents.pop(sequence)
                self._unresolved_roots.discard(sequence)
            elif parent_birth[1] > child_birth[1]:
                # A recycled PID whose current process is younger than the
                # child cannot be that child's parent. Any older generation
                # captured with the child remains a possible link.
                self._possible_parents[sequence].discard(parent_sequence)
            else:
                self._unresolved_reasons[sequence] = "Launch-linked parent birth order could not be verified"

    def _get_birth(self, pid, sequence):
        entry = self._births.get(sequence)
        if entry is not None:
            return entry
        try:
            entry = self._birth_stamp(pid, sequence)
        except (OSError, ValueError):
            return None
        if (not isinstance(entry, tuple) or len(entry) != 2
                or any(type(value) is not int for value in entry)
                or not 0 <= entry[0] <= 0xffffffff or not 0 < entry[1] <= 0xffffffffffffffff):
            return None
        self._births[sequence] = entry
        return entry

    def survivor_details(self, pids):
        details = []
        roots = self._owner_sequences | self.protected_sequences
        for pid in pids:
            parent, sequence = self.previous[pid]
            reason = self._unresolved_reasons.get(sequence)
            if reason is None:
                ancestor = sequence
                visited = set()
                while (ancestor in self.parent_links and ancestor not in roots
                       and ancestor not in self._unresolved_roots and ancestor not in visited):
                    visited.add(ancestor)
                    ancestor = self.parent_links[ancestor]
                if ancestor in self._suspected_workers:
                    reason = self._suspected_workers[ancestor]
                elif ancestor in self._pending_workers:
                    reason = "Waiting to check a worker with no observed parent"
                elif ancestor in self._unresolved_roots:
                    if ancestor in self._first_parents or self._possible_parents.get(ancestor):
                        reason = "A new process has no verified parent generation"
                    else:
                        reason = "A new process has no observed parent generation"
                elif ancestor in roots:
                    reason = "Ancestry leads to a tracked launch process"
                else:
                    reason = "A process linked to this launch has an unconfirmed parent generation"
            details.append({"pid": pid, "parent_pid": parent, "reason": reason})
        return details


class _SkseLaunch:
    """Proof for one standard SKSE loader and its directly launched Skyrim process."""

    def __init__(self, observer, loader_path, game_path, steam_bootstrap):
        self.observer = observer
        self.loader_path = loader_path
        self.game_path = game_path
        self.processes = {}
        self.process_sequences = {}
        self.before_launch = None
        self.lineage = None
        self.baseline_owner_exclusions = []
        self.steam_bootstrap = steam_bootstrap
        self.steam_start = None
        self.steam_excluded = set()
        self.early_finish_at = None
        self.late_observed_at = None
        self.late_observed_exits = {}
        self.rapid_until = time.monotonic() + 5
        self.problem = None

    def close(self):
        for process in self.processes.values():
            process.close()
        self.processes.clear()
        self.process_sequences.clear()
        self.lineage = None

    def reject(self, reason):
        self.problem = reason
        self.close()

    def _worker_evidence(self, pid, parent, sequence):
        try:
            worker = self.observer.pin(pid)
            try:
                if (worker.pid != pid or self.observer.pinned_sequence(worker) != sequence
                        or self.observer.pinned_parent(worker) != parent
                        or worker.created <= self.before_launch):
                    return None
                born = worker.created
                directory = ntpath.dirname(self.game_path)
                if (ntpath.dirname(directory) != directory
                        and _launch_path(worker.executable).startswith(directory + "\\")):
                    return "A new game-folder worker has no observed parent generation"
            finally:
                worker.close()
            # A retained process object may still prove the missing
            # generation's lifetime even after it left both snapshots.
            intermediary = getattr(self.observer, "pin_lifetime", self.observer.pin)(parent)
            try:
                ended = intermediary.exit_time()
                if (intermediary.pid == parent and ended is not None
                        and self.before_launch < intermediary.created <= born <= ended
                        and self.observer.pinned_parent(intermediary) in self.process_sequences):
                    return "A retained SKSE intermediary may have started this worker"
            finally:
                intermediary.close()
        except (OSError, ValueError):
            # No corroborating link. Existing observed edges still apply.
            pass
        return None

    def observe(self, *, callback_evidence=None):
        checking_completion = callback_evidence is not None
        scan_started = self.observer.clock()
        rows = self.observer.snapshot()
        if not rows or (self.before_launch is not None and scan_started < self.before_launch):
            raise ValueError("Incomplete process snapshot or inconsistent Windows clock")
        paths = {ntpath.basename(path): path for path in (self.loader_path, self.game_path)}
        pinned_by_pid = {process.pid: process for process in self.processes.values()}
        for pid, (_, name) in rows.items():
            expected = paths.get(name.casefold())
            if expected is None or pid in pinned_by_pid:
                continue
            process = self.observer.pin(pid)
            keep = False
            try:
                if path_key(process.executable) != expected:
                    continue
                if self.before_launch is None:
                    raise ValueError("An SKSE or Skyrim process already existed before the MO2 launch")
                if expected in self.processes:
                    raise ValueError("Multiple SKSE or Skyrim process identities")
                if (process.pid != pid or type(process.created) is not int
                        or process.created <= self.before_launch):
                    raise ValueError("Process creation time does not match the launch")
                if process.created > scan_started:
                    # It may have started during enumeration or reused a PID
                    # from the snapshot. Require a fresh snapshot before use.
                    if checking_completion:
                        raise ValueError("A possible replacement process appeared during completion")
                    continue
                self.processes[expected] = process
                keep = True
            finally:
                if not keep:
                    process.close()
        if self.before_launch is None:
            self.lineage = _ProcessLineage(self.observer.owner_pid, self.observer.identities(),
                                           getattr(self.observer, "birth_stamp", None))
            self.baseline_owner_exclusions = self.lineage.exclude_older_baseline_owner_links()
            if self.steam_bootstrap is not None:
                self.steam_start = self.steam_bootstrap.capture_start(self.lineage)
            self.before_launch = self.observer.clock()
            if self.before_launch < scan_started:
                raise ValueError("Windows clock moved during the prelaunch scan")
            return [], [], set()

        root = self.processes.get(self.loader_path)
        game = self.processes.get(self.game_path)
        if game is not None and root is None:
            # SKSE normally returns quickly. MO2 may still own a reference to
            # the exited process object, even if Toolhelp no longer lists it.
            parent, _ = rows[game.pid]
            if parent <= 0 or parent in rows:
                raise ValueError("Skyrim had an unexpected parent")
            root = self.observer.pin_exited(parent, self.loader_path)
            try:
                if (path_key(root.executable) != self.loader_path or root.pid != parent
                        or type(root.created) is not int or not self.before_launch < root.created < game.created):
                    raise ValueError("Skyrim's recorded parent was not the SKSE launch instance")
                # Toolhelp missed this loader. A retained, exited process can
                # belong to a different launcher even with the exact path.
                owner = self.observer.pinned_parent(root)
                if type(owner) is not int or owner != self.observer.owner_pid:
                    raise ValueError("The retained SKSE launcher had an unexpected parent")
            except BaseException:
                root.close()
                raise
            self.processes[self.loader_path] = root
        exits = {process.pid: process.exit_time() for process in self.processes.values()}
        for process in self.processes.values():
            entry = rows.get(process.pid)
            if process is root and entry is not None and entry[0] != self.observer.owner_pid:
                raise ValueError("The SKSE launcher had an unexpected parent")
            if entry is None and exits[process.pid] is None:
                raise ValueError("A tracked live process was missing from the snapshot")
            if entry is not None and entry[1].casefold() != ntpath.basename(process.executable).casefold():
                raise ValueError("Process snapshot did not match a tracked executable")
            if checking_completion and entry is not None:
                # Reconcile a snapshot row still present after its tracked
                # handle has signaled. A replacement may never count as exit.
                current = self.observer.pin(process.pid)
                try:
                    if (current.pid != process.pid or current.created != process.created
                            or path_key(current.executable) != path_key(process.executable)
                            or current.exit_time() != exits[process.pid]):
                        raise ValueError("Snapshot identity conflicted with the tracked exit")
                finally:
                    current.close()
        if game is not None:
            if root is None or game.created <= root.created:
                raise ValueError("Skyrim was not linked to the recorded SKSE launcher")
            entry = rows.get(game.pid)
            if entry is not None and entry[0] != root.pid:
                raise ValueError("Skyrim had an unexpected parent")
            if exits[root.pid] is not None and game.created > exits[root.pid]:
                raise ValueError("Skyrim started after the recorded SKSE launcher exited")
        for process in self.processes.values():
            if process.pid not in self.process_sequences:
                self.process_sequences[process.pid] = self.observer.pinned_sequence(process)
        survivors = self.lineage.observe(
            self.observer.identities(), self.process_sequences, recover=checking_completion,
            worker_check=self._worker_evidence, worker_names=rows)
        # The independent generation scan may have seen the loader earlier
        # or caught it between Toolhelp samples. Check every available edge.
        for process in self.processes.values():
            edge = self.lineage.seen.get(self.process_sequences[process.pid])
            expected_parent = self.observer.owner_pid if process is root else root.pid
            if edge is not None and edge[1] != expected_parent:
                raise ValueError("The SKSE launch ancestry conflicts with the pinned processes")
        evidence = [{"pid": process.pid, "created": process.created, "executable": process.executable,
                     "exited": exits[process.pid]} for process in self.processes.values()]
        instances = [{k: v for k, v in item.items() if k != "exited"} for item in evidence
                     if item["exited"] is None]
        if checking_completion:
            if instances or evidence != callback_evidence:
                raise ValueError("SKSE exit evidence changed during completion")
            if self.steam_start is not None:
                self.steam_excluded = survivors & self.steam_bootstrap.excluded(
                    self.lineage, rows, root, self.steam_start)
                survivors.difference_update(self.steam_excluded)
        for instance in instances:
            instance["children_observed"] = instance["pid"] == root.pid and game is not None
        return instances, evidence, survivors

    @property
    def paired(self):
        return len(self.processes) == 2

    def verify_late_exit_times(self, evidence):
        observed_at = self.observer.clock()
        exits = {item["pid"]: item["exited"] for item in evidence}
        if (type(observed_at) is not int or observed_at < self.late_observed_at
                or exits.keys() != self.late_observed_exits.keys()):
            raise ValueError("Inconsistent Windows clock or process identities after the early SKSE finish")
        for pid, exited in exits.items():
            prev = self.late_observed_exits[pid]
            if prev is not None and exited != prev:
                raise ValueError("A recorded SKSE exit changed after the early finish")
            if exited is not None and (exited > observed_at or (prev is None and exited <= self.early_finish_at)):
                raise ValueError("SKSE exit time could not be reconciled with the early finish")
        self.late_observed_at = observed_at
        self.late_observed_exits = exits


class _WrappedExitMismatch(ValueError):
    """A received callback and observed exits disagree for an exact wrapped launch."""

    def __init__(self, reason, exit_code, helper, tool):
        super().__init__(reason)
        self.evidence = {"reason": "exit_code_mismatch", "callback_exit_code": exit_code,
                         "helper": helper, "tool": tool}


class _PollInventory:
    """One background sample for actively tracking direct and wrapped tools."""

    def __init__(self, observer):
        self.observer = observer
        self._samples = {}

    def _sample(self, name):
        if name not in self._samples:
            try:
                self._samples[name] = MappingProxyType(dict(getattr(self.observer, name)()))
            except Exception:
                # Never turn a failed enumeration into an empty or mixed sample.
                self._samples[name] = None
                raise
        sample = self._samples[name]
        if sample is None:
            raise OSError("The shared Windows process inventory was unavailable")
        return sample

    def identities(self):
        return self._sample("identities")

    def snapshot(self):
        return self._sample("snapshot")


class _DirectLaunch:
    """Track an exact executable spawned directly by MO2 and its observed tree."""

    def __init__(self, observer, executable):
        self.observer = observer
        self.executable = executable
        self.root_image = executable
        self.basename = ntpath.basename(executable)
        self.subject = "command wrapper" if self.basename == "cmd.exe" else "direct tool"
        self.lineage = None
        self.before_launch = None
        self.root = None
        self.sequence = None
        self.finished_at = None
        self.exit_evidence = None
        self.problem = None
        self.rapid_until = 0

    def start(self):
        rows = self.observer.identities()
        self.lineage = _ProcessLineage(self.observer.owner_pid, rows,
                                       getattr(self.observer, "birth_stamp", None), pinned_only=True)
        self.before_launch = self.observer.clock()
        if type(self.before_launch) is not int or self.before_launch <= 0:
            raise ValueError("Windows launch time is unavailable")
        # Improve early capture of short tools. The time window only changes polling cadence.
        self.rapid_until = time.monotonic() + 2

    def close(self):
        if self.root is not None:
            self.root.close()
            self.root = None
        self.lineage = None

    @staticmethod
    def _exit_code(process):
        code = process.exit_code()
        if type(code) is not int or not 0 <= code <= 0xffffffff:
            raise ValueError("Invalid process exit evidence")
        return code

    def observe(self, inventory=None):
        owner = self.observer.owner_pid
        inventory = self.observer if inventory is None else inventory
        rows = inventory.identities()
        if rows.get(owner) != self.lineage.baseline[owner]:
            raise ValueError("The MO2 process generation changed")
        candidates = {pid: sequence for pid, (parent, sequence) in rows.items()
                      if parent == owner and self.lineage.baseline.get(pid) != (parent, sequence)
                      and (self.root is None or self.root.pid != pid)}
        if candidates:
            self._pin_root(candidates, owner, inventory)
        self._observe_child(rows, inventory)
        root = self.root
        if root is None:
            self.lineage.observe(rows)
            return [], [], set()

        exited = root.exit_time()
        if exited is None and root.pid not in rows:
            raise ValueError(f"The pinned {self.subject} is missing from the Windows snapshot")
        if self.finished_at is not None and (exited != self.exit_evidence["exited"]
                                             or exited > self.finished_at
                                             or self._exit_code(root) != (self.exit_evidence["exit_code"] & 0xffffffff)):
            raise ValueError(f"The {self.subject} exit evidence changed")
        # A parent can exit before the finish callback. Establish lineage while
        # both exact generations are still observable.
        survivors = self.lineage.observe(rows, self._pinned_processes(), recover=True)
        survivors.discard(root.pid)
        evidence = {"pid": root.pid, "created": root.created, "executable": root.executable,
                    "exited": exited}
        instances = [{key: value for key, value in evidence.items() if key != "exited"}] if exited is None else []
        if instances:
            instances[0]["children_observed"] = bool(survivors)
        return instances, [evidence], survivors

    def _pinned_processes(self):
        return {self.root.pid: self.sequence}

    def _observe_child(self, rows, inventory):
        pass

    def _matches_root(self, process):
        return True

    def _pin_root(self, candidates, owner, inventory):
        snapshot = inventory.snapshot()
        checked_at = self.observer.clock()
        if type(checked_at) is not int or checked_at < self.before_launch:
            raise ValueError(f"The Windows clock changed during {self.subject} observation")
        for pid, sequence in candidates.items():
            row = snapshot.get(pid)
            if row is None or row[1].casefold() != self.basename:
                continue
            process = self.observer.pin(pid)
            keep = False
            try:
                if _launch_path(process.executable) != self.root_image:
                    continue
                if (row[0] != owner or process.pid != pid or type(process.created) is not int
                        or not self.before_launch < process.created <= checked_at
                        or self.observer.pinned_sequence(process) != sequence):
                    raise ValueError(f"The {self.subject} identity does not match the MO2 launch")
                if not self._matches_root(process):
                    continue
                if self.root is not None:
                    raise ValueError(f"Multiple exact {self.subject}s could match the MO2 launch")
                self.root, self.sequence = process, sequence
                keep = True
            finally:
                if not keep:
                    process.close()

    def _observe_finish(self, exit_code):
        if (type(exit_code) is not int or not -0x80000000 <= exit_code <= 0xffffffff
                or exit_code in {259, -1, 0xffffffff}):
            raise ValueError(f"MO2 did not report a terminal {self.subject} exit code")
        if self.root is None:
            raise ValueError(f"The {self.subject} was not pinned to the MO2 launch before finish")
        # Read the retained handle before another Windows process scan can
        # obscure the distinction between a normal finish and early unlock.
        callback_time = self.observer.clock()
        exited = self.root.exit_time()
        if (type(callback_time) is not int or type(exited) is not int
                or not self.root.created <= exited <= callback_time):
            raise ValueError(f"MO2 finished before the pinned {self.subject} exited")
        return callback_time, {"pid": self.root.pid, "created": self.root.created,
                               "executable": self.root.executable, "exited": exited,
                               "exit_code": self._exit_code(self.root)}

    def confirm_finish(self, exit_code):
        callback_time, observed = self._observe_finish(exit_code)
        if observed["exit_code"] != (exit_code & 0xffffffff):
            raise ValueError(f"MO2 finish did not match the pinned {self.subject} exit code")
        self.finished_at = callback_time
        self.exit_evidence = dict(observed, exit_code=exit_code)


class _VirtualizedToolLaunch(_DirectLaunch):
    """Track the MO2 2.5.2 internal launcher and its exact tool child."""

    def __init__(self, observer, executable, virtual_image, virtual_directory):
        super().__init__(observer, executable)
        self.subject = "MO2 launch helper"
        self.virtual_image = virtual_image
        self.virtual_directory = virtual_directory
        self.child = None
        self.child_sequence = None
        self.child_exit_evidence = None

    def start(self):
        super().start()
        owner = self.observer.pin(self.observer.owner_pid)
        try:
            image = _launch_path(owner.executable)
            if (ntpath.basename(image) != "modorganizer.exe"
                    or owner.pid != self.observer.owner_pid
                    or self.observer.pinned_sequence(owner) != self.lineage.baseline[owner.pid][1]):
                raise ValueError("The MO2 host executable identity could not be verified")
            self.root_image = image
            self.basename = ntpath.basename(image)
        finally:
            owner.close()

    def close(self):
        if self.child is not None:
            self.child.close()
            self.child = None
        super().close()

    def _matches_root(self, process):
        command = self.observer.launch_command(process)
        if command is None:
            return False
        try:
            binary, verb, cwd, target = command
            return (verb == "launch" and _launch_path(binary) == self.root_image
                    and _launch_path(target) == self.virtual_image
                    and _launch_path(cwd) == self.virtual_directory)
        except (TypeError, ValueError):
            return False

    def _observe_child(self, rows, inventory):
        helper = self.root
        if (self.child is not None and self.child.exit_time() is None
                and rows.get(self.child.pid) != (helper.pid, self.child_sequence)):
            raise ValueError("The pinned tool child is missing from the Windows snapshot")
        if (helper is None or helper.exit_time() is not None
                or rows.get(helper.pid) != (self.observer.owner_pid, self.sequence)):
            return
        candidates = {pid: sequence for pid, (parent, sequence) in rows.items()
                      if parent == helper.pid and self.lineage.baseline.get(pid) != (parent, sequence)
                      and (self.child is None or self.child.pid != pid)}
        if not candidates:
            return
        snapshot = inventory.snapshot()
        checked_at = self.observer.clock()
        for pid, sequence in candidates.items():
            row = snapshot.get(pid)
            if row is None or row[1].casefold() != ntpath.basename(self.virtual_image):
                continue
            child = self.observer.pin(pid)
            keep = False
            try:
                # A virtual Data path alone cannot identify the mod that
                # supplied the binary. Require the actual configured image.
                if _launch_path(child.executable) != self.executable:
                    continue
                if (row[0] != helper.pid or child.pid != pid or type(child.created) is not int
                        or type(checked_at) is not int or not helper.created <= child.created <= checked_at
                        or self.observer.pinned_sequence(child) != sequence or helper.exit_time() is not None):
                    raise ValueError("The virtualized tool child identity could not be tied to the MO2 helper")
                if self.child is not None:
                    raise ValueError("Multiple exact tool children could match the MO2 launch helper")
                self.child, self.child_sequence = child, sequence
                keep = True
            finally:
                if not keep:
                    child.close()

    def observe(self, inventory=None):
        instances, evidence, survivors = super().observe(inventory)
        if self.child is not None:
            child = self.child
            exited = child.exit_time()
            if self.finished_at is not None and (
                    exited != self.child_exit_evidence["exited"]
                    or self._exit_code(child) != (self.child_exit_evidence["exit_code"] & 0xffffffff)):
                raise ValueError("The virtualized tool exit evidence changed")
            identity = {"pid": child.pid, "created": child.created, "executable": child.executable}
            evidence.append(dict(identity, exited=exited))
            if exited is None:
                instances.append(identity)
        return instances, evidence, survivors

    def _pinned_processes(self):
        identities = super()._pinned_processes()
        if self.child is not None:
            identities[self.child.pid] = self.child_sequence
        return identities

    def missing_evidence(self, survivors):
        if self.root is None:
            return ["mo2_helper"]
        if self.child is None:
            return ["tool_child"]
        if self.finished_at is None:
            result = []
            if self.root.exit_time() is None:
                result.append("helper_exit")
            if self.child.exit_time() is None:
                result.append("tool_exit")
            return result + ["finish_callback"]
        return ["related_process_exit"] if survivors else []

    def confirm_finish(self, exit_code):
        if self.root is None:
            raise ValueError("The MO2 launch helper was not pinned before finish")
        if self.child is None:
            raise ValueError("The exact virtualized tool child was not pinned before finish")
        callback_time, helper = self._observe_finish(exit_code)
        exited = self.child.exit_time()
        if type(exited) is not int or not self.child.created <= exited <= helper["exited"]:
            raise ValueError("The virtualized tool did not exit before its MO2 launch helper")
        tool = {"pid": self.child.pid, "created": self.child.created, "executable": self.child.executable,
                "exited": exited, "exit_code": self._exit_code(self.child)}
        normalized = exit_code & 0xffffffff
        if helper["exit_code"] != normalized or tool["exit_code"] != normalized:
            reason = (f"MO2 finish did not match the pinned {self.subject} exit code"
                      if helper["exit_code"] != normalized else
                      "The MO2 launch helper exit code did not match the pinned tool")
            raise _WrappedExitMismatch(reason, exit_code, dict(helper, sequence=self.sequence),
                                       dict(tool, sequence=self.child_sequence))
        self.finished_at = callback_time
        self.exit_evidence = dict(helper, exit_code=exit_code)
        self.child_exit_evidence = dict(tool, exit_code=exit_code)


class RunningApplications:
    def __init__(self, observer=None, *, on_skse_event=None, mo2_version=None):
        self._owner_thread = current_thread()
        self._observing = False
        self._on_skse_event = on_skse_event
        self._session_id = uuid.uuid4().hex if on_skse_event is not None else None
        self._launch_number = 0
        self.manual = set()
        self.managed_game = None
        self.script_extender = None
        self.mods_path = None
        self.game_data_path = None
        self._skse_launches = {}
        self._direct_launches = {}
        self._generic_sequences_unsupported = False
        self.records = {}
        self.global_uncertainty = None
        self._last_poll = 0.0
        try:
            self.observer = observer if observer is not None else WindowsProcessObserver()
        except Exception as error:
            self.observer = None
            self.observer_error = f"{type(error).__name__}: {error}"
        self._steam_bootstrap = (SteamBootstrap(self.observer)
                                 if self.observer is not None and mo2_version == "2.5.2" else None)
        self._native_direct_tracking = (mo2_version == "2.5.2"
            and type(getattr(self.observer, "owner_pid", None)) is int
            and all(callable(getattr(self.observer, name, None))
                    for name in ("identities", "snapshot", "clock", "pin", "pinned_sequence")))

    def add(self, value):
        self.manual.add(str(value))

    def discard(self, value):
        # Manual/fake guards only. A guessed executable string must not erase a
        # tracked launch or its unresolved lifecycle.
        self.manual.discard(str(value))

    def on_owner_thread(self):
        return current_thread() is self._owner_thread

    @contextmanager
    def _exclusive(self, *, callback=False):
        # A GUI callback can enter another event loop. Never run a second
        # observer over partially updated launch records or closing handles.
        if not self.on_owner_thread() or self._observing:
            if callback:
                self.global_uncertainty = (self.global_uncertainty or
                    "Overlapping or off-thread launch callback; restart after closing tools")
            yield False
            return
        self._observing = True
        try:
            yield True
        finally:
            self._observing = False

    def starting(self, executable, working_directory=_DEFAULT_DIRECTORY):
        with self._exclusive(callback=True) as ready:
            if ready:
                self._starting(executable, working_directory)

    def _starting(self, executable, working_directory):
        try:
            key = _launch_path(executable)
        except Exception as error:
            self.global_uncertainty = f"Unobservable MO2 launch: {error}"
            return
        if key not in self.records and len(self.records) >= 4096:
            self.global_uncertainty = "Launch tracking capacity reached; lifecycle is unconfirmed"
            return
        previous = self.records.get(key)
        if previous is not None and previous.get("completion_state") in _PENDING_COMPLETION_STATES:
            # AboutToRun precedes the new spawn. Reconcile the old proof first
            # so a clean sequential launch gets its own prelaunch snapshot.
            self._observe(key, previous)
            self._discard_closed(key, previous)
        fresh = key not in self.records
        record = self.records.setdefault(key, {"executable": str(executable), "pending_attempts": 0,
                                               "instances": [], "observation_error": None,
                                               "baseline_ids": None, "observed_after_launch": False,
                                               "tree_uncertainty": False, "finish_uncertainty": None})
        previous_pending = record["pending_attempts"]
        record["pending_attempts"] += 1
        if fresh and ntpath.basename(key) == "skse64_loader.exe" and self.managed_game is not None:
            try:
                paths = self._skse_paths(key)
                if paths is not None:
                    self._skse_launches[key] = _SkseLaunch(self.observer, *paths, self._steam_bootstrap)
            except Exception:
                record["finish_uncertainty"] = "Managed Skyrim or SKSE declarations could not be verified"
        skse = self._skse_launches.get(key)
        if skse is not None:
            if fresh:
                self._launch_number += 1
                record.update(launch_number=self._launch_number, completion_state="tracking",
                              first_uncertainty=None, completion_survivor_count=0,
                              completion_survivor_pids=[], completion_survivor_details=[],
                              steam_bootstrap_excluded_pids=[],
                              baseline_owner_exclusions=[],
                              last_observed_processes=[],
                              callback_exit_evidence=[], late_exit_evidence=[],
                              finish_callback_filetime=None)
                self._skse_event("start", record, pending_before=previous_pending)
            else:
                if previous_pending:
                    reason = "A new SKSE start arrived with an earlier finish callback outstanding"
                else:
                    reason = "A new SKSE start arrived while the previous launch was still unresolved"
                self._reject_skse(skse, record, reason)
                self._skse_event("additional_start", record, pending_before=previous_pending)
        elif (self._native_direct_tracking and ntpath.basename(key) != "skse64_loader.exe"
                and key.endswith(".exe")
                and self._start_direct(key, record, fresh, working_directory)):
            return
        else:
            record["tracking"] = "path_only"
        self._observe(key, record)

    def _skse_paths(self, key):
        managed = self.managed_game()
        short_name = managed.gameShortName()
        if type(short_name) is not str or not short_name.isascii() or short_name.lower() != "skyrimse":
            return None
        directory = _launch_path(managed.gameDirectory().absolutePath(), directory=True)
        if ntpath.dirname(key) != directory:
            return None
        # Names from the game plugin do not extend the supported launch
        # contract to other games, variants or arbitrary executables.
        game = managed.binaryName() if hasattr(managed, "binaryName") else "SkyrimSE.exe"
        extender = self.script_extender() if self.script_extender is not None else None
        if (self.script_extender is not None and not hasattr(extender, "loaderName")
                and not hasattr(extender, "loaderPath")):
            raise ValueError("Missing script extender feature")
        loader = extender.loaderName() if hasattr(extender, "loaderName") else "skse64_loader.exe"
        if (type(game) is not str or not game.isascii() or game.lower() != "skyrimse.exe"
                or type(loader) is not str or not loader.isascii() or loader.lower() != "skse64_loader.exe"):
            raise ValueError("Unsupported native game or loader name")
        declared = (os.fspath(extender.loaderPath()) if hasattr(extender, "loaderPath")
                    else ntpath.join(directory, loader))
        if _launch_path(declared) != key:
            raise ValueError("The declared loader path differs from the launch")
        return key, _launch_path(ntpath.join(directory, game))

    def _start_direct(self, key, record, fresh, working_directory):
        command_wrapper = ntpath.basename(key) == "cmd.exe"
        if not fresh:
            launch = self._direct_launches.get(key)
            if launch is None:
                return False
            self._reject_direct(launch, record,
                                f"A new {launch.subject} launch arrived while an earlier one was unresolved")
            return True
        if not command_wrapper and self._generic_sequences_unsupported:
            return False
        launch = _DirectLaunch(self.observer, key)
        error = None
        try:
            target = self._virtualized_target(key, working_directory)
            if target is not None:
                launch = _VirtualizedToolLaunch(self.observer, key, *target)
            launch.start()
        except Exception as failure:
            # Keep reporting path matches on older Windows builds. Only the
            # generation-aware paths can certify completion without a restart.
            if not command_wrapper and isinstance(failure, _ProcessSequencesUnsupported):
                self._generic_sequences_unsupported = True
                return False
            error = f"{type(failure).__name__}: {failure}"

        self._direct_launches[key] = launch
        tracking = "command_wrapper" if command_wrapper else "direct_tool"
        if isinstance(launch, _VirtualizedToolLaunch):
            tracking = "virtualized_tool"
            record["missing_launch_evidence"] = ["mo2_helper"]
        record.update(tracking=tracking,
                      completion_state="tracking", last_observed_processes=[],
                      callback_exit_evidence=[], completion_survivor_count=0,
                      completion_survivor_details=[])
        if error is not None:
            self._reject_direct(launch, record, error, observation=True)
        return True

    def _virtualized_target(self, key, working_directory):
        if self.mods_path is None:
            return None
        prefix = _launch_path(self.mods_path(), directory=True).rstrip("\\") + "\\"
        # Only the configured executable default means its parent. A legacy
        # callback passes None and cannot supply proof for a wrapped launch.
        if working_directory is _DEFAULT_DIRECTORY:
            cwd = ntpath.dirname(key)
        elif working_directory is None:
            cwd = None
        else:
            try:
                cwd = _launch_path(working_directory if type(working_directory) is str
                                   else working_directory.absolutePath(), directory=True)
            except Exception:
                raise ValueError("The launch working directory could not be verified") from None
        virtual_binary = key.startswith(prefix)
        virtual_cwd = cwd is not None and cwd.startswith(prefix)
        if not virtual_binary and not virtual_cwd:
            return None
        if cwd is None:
            raise ValueError("MO2 supplied no working directory for its launch helper")
        if self.game_data_path is None:
            raise ValueError("The virtualized tool Data path is unavailable")
        data = _launch_path(self.game_data_path(), directory=True)

        def mapped(path, *, binary=False):
            mod, _, relative = path[len(prefix):].partition("\\")
            if not mod or (binary and not relative):
                raise ValueError("The virtualized path must identify a mod and any required file")
            return ntpath.join(data, relative) if relative else data

        return (mapped(key, binary=True) if virtual_binary else key,
                mapped(cwd) if virtual_cwd else cwd)

    def finished(self, executable, exit_code=None):
        with self._exclusive(callback=True) as ready:
            if ready:
                self._finished(executable, exit_code)

    def _finished(self, executable, exit_code):
        try:
            key = _launch_path(executable)
        except Exception:
            self.global_uncertainty = "Unmatched finish callback with invalid executable identity"
            return
        record = self.records.get(key)
        if self._finish_virtualized(key, record, exit_code):
            return
        if record is None:
            return
        skse = self._skse_launches.get(key)
        if skse is not None:
            self._finish_skse(key, record, skse, exit_code)
            return
        launch = self._direct_launches.get(key)
        if launch is not None:
            self._finish_direct(key, record, launch, exit_code)
            return
        self._observe(key, record)
        if record["pending_attempts"]:
            record["pending_attempts"] -= 1
        # A terminal root code (including after Force Unlock) says nothing
        # about a child or an intervening parent missed between path scans.
        # Do not let a later empty scan retire this unverified launch.
        record.update(tree_uncertainty=True, completion_state="restart_required")
        if not record["finish_uncertainty"]:
            record["finish_uncertainty"] = ("Path-only tracking cannot verify that all descendants exited. "
                                            "Close games and tools, then restart MO2.")

    def _finish_virtualized(self, key, record, exit_code):
        launches = [(path, self.records[path], launch) for path, launch in self._direct_launches.items()
                    if isinstance(launch, _VirtualizedToolLaunch) and launch.root_image == key]
        if not launches:
            original = self._direct_launches.get(key)
            if isinstance(original, _VirtualizedToolLaunch):
                self._reject_direct(original, record, "MO2 finish named the tool instead of its expected launch helper")
                return True
            return False
        if len(launches) != 1 or record is not None or not launches[0][1]["pending_attempts"]:
            reason = "Ambiguous or duplicate MO2 helper finish callback"
            for _, row, launch in launches:
                self._reject_direct(launch, row, reason)
            if record is not None:
                direct = self._direct_launches.get(key)
                if direct is not None:
                    self._reject_direct(direct, record, reason)
                else:
                    record["finish_uncertainty"] = reason
            return True
        self._finish_direct(*launches[0], exit_code)
        return True

    def _finish_direct(self, key, record, launch, exit_code):
        pending = record["pending_attempts"]
        if pending:
            record["pending_attempts"] -= 1
        if launch.problem is None:
            try:
                if pending != 1:
                    raise ValueError(f"MO2 finish did not match one pending {launch.subject} launch")
                launch.confirm_finish(exit_code)
                record["callback_exit_evidence"] = [launch.exit_evidence]
                if isinstance(launch, _VirtualizedToolLaunch):
                    record["callback_exit_evidence"].append(launch.child_exit_evidence)
                record["completion_state"] = "checking_survivors"
                self._observe_direct(launch, record)
            except _WrappedExitMismatch as error:
                # All three observations arrived. Their disagreement is
                # retained separately and cannot certify completion.
                record["missing_launch_evidence"] = []
                record["rejected_exit_evidence"] = error.evidence
                self._reject_direct(launch, record, str(error))
            except Exception as error:
                self._reject_direct(launch, record, str(error))
        self._discard_closed(key, record)

    @staticmethod
    def _reject_direct(launch, record, reason, *, observation=False):
        if launch.problem is not None:
            return
        launch.problem = reason
        launch.close()
        record["instances"] = []
        if observation:
            record["observation_error"] = reason
        record["tree_uncertainty"] = True
        record["finish_uncertainty"] = reason + "; restart after closing tools"
        record["completion_state"] = "restart_required"

    def _observe_direct(self, launch, record, inventory=None):
        try:
            instances, evidence, survivors = launch.observe(inventory)
            if isinstance(launch, _VirtualizedToolLaunch):
                record["missing_launch_evidence"] = launch.missing_evidence(survivors)
        except Exception as error:
            self._reject_direct(launch, record, f"{type(error).__name__}: {error}", observation=True)
            return
        record["instances"] = instances
        record["last_observed_processes"] = evidence
        record["observed_after_launch"] = bool(evidence)
        record["baseline_process_count"] = len(launch.lineage.baseline)
        record["tree_uncertainty"] = bool(survivors)
        record["completion_survivor_count"] = len(survivors)
        if survivors:
            record["completion_survivor_details"] = launch.lineage.survivor_details(sorted(survivors)[:16])
        else:
            record["completion_survivor_details"] = []
        if launch.finished_at is not None:
            record["completion_state"] = "checking_survivors" if survivors else "verified"
            record["finish_uncertainty"] = ("Waiting for observed descendants or unresolved launch ancestry"
                                            if survivors else None)

    def _finish_skse(self, key, record, skse, exit_code):
        previous_pending = record["pending_attempts"]
        if previous_pending:
            record["pending_attempts"] -= 1
        if skse.problem is None:
            if previous_pending != 1 or type(exit_code) is not int or exit_code != 0:
                self._reject_skse(skse, record, "SKSE finish did not match one pending launch with a zero exit code")
            else:
                self._verify_callback_exits(key, record, skse)
        self._skse_event("finish", record, pending_before=previous_pending,
                         exit_code=exit_code if type(exit_code) is int else None)
        if record["completion_state"] == "checking_survivors":
            # Scan after the exact producer exits, including processes that
            # may have appeared during the callback-time observations.
            self._observe(key, record)
        self._discard_closed(key, record)

    def _verify_callback_exits(self, key, record, skse):
        early = "MO2 finished before SKSE and Skyrim exits could be verified"
        if not skse.paired:
            self._reject_skse(skse, record, early)
            return
        # Force Unlock can return the loader's zero exit code. Inspect the
        # existing handles before a full scan, so even a wall-clock jump
        # during that scan cannot turn a running process into callback proof.
        try:
            callback_time = self.observer.clock()
            if type(callback_time) is not int or callback_time <= 0:
                raise ValueError("Invalid Windows clock at the SKSE finish callback")
            game = skse.processes[skse.game_path]
            loader = skse.processes[skse.loader_path]
            exits = {game.pid: game.exit_time(), loader.pid: loader.exit_time()}
            deferred = any(exited is None or exited > callback_time for exited in exits.values())
            if deferred:
                observed_at = self.observer.clock()
                if (type(observed_at) is not int or observed_at < callback_time
                        or any(exited is not None and exited > observed_at for exited in exits.values())):
                    raise ValueError("Inconsistent Windows clock while observing an early SKSE finish")
        except Exception as error:
            self._reject_skse(skse, record, f"{type(error).__name__}: {error}", observation=True)
            return
        record["finish_callback_filetime"] = callback_time
        if deferred:
            # Keep the original handles and ancestry while waiting for exact
            # exit proof. The callback alone remains insufficient.
            skse.early_finish_at = callback_time
            skse.late_observed_at = observed_at
            skse.late_observed_exits = exits
            record["first_uncertainty"] = record["first_uncertainty"] or early
            record["finish_uncertainty"] = "Waiting to verify SKSE and Skyrim exits after MO2 finished"
            record["completion_state"] = "waiting_for_process_exits"
            return
        self._observe(key, record)
        if skse.problem is not None:
            return
        evidence = record["last_observed_processes"]
        if {item["pid"]: item["exited"] for item in evidence} != exits:
            self._reject_skse(skse, record, "SKSE exit evidence changed during the callback", observation=True)
            return
        record["callback_exit_evidence"] = evidence
        record["completion_state"] = "checking_survivors"

    def _reject_skse(self, skse, record, reason, *, observation=False):
        if skse.problem is not None:
            return
        skse.reject(reason)
        # The last verified identities remain diagnostic even after we have
        # closed the handles for a launch that cannot safely be recovered.
        record["instances"] = []
        if observation:
            record["observation_error"] = reason
        record["first_uncertainty"] = record["first_uncertainty"] or reason
        record["finish_uncertainty"] = reason + "; restart after closing tools"
        record["completion_state"] = "restart_required"
        self._skse_event("restart_required", record)

    def _skse_event(self, event, record, **details):
        if self._on_skse_event is None:
            return
        try:
            self._on_skse_event(deepcopy({
                "event": event, "session_id": self._session_id, "launch_number": record["launch_number"],
                "executable": record["executable"], "pending_attempts": record["pending_attempts"],
                "state": record["completion_state"], "first_uncertainty": record["first_uncertainty"],
                "reason": record["finish_uncertainty"], "last_observed_processes": record["last_observed_processes"],
                "callback_exit_evidence": record["callback_exit_evidence"],
                "late_exit_evidence": record["late_exit_evidence"],
                "finish_callback_filetime": record["finish_callback_filetime"],
                "survivor_count": record["completion_survivor_count"],
                "survivor_pids": record["completion_survivor_pids"],
                "survivor_details": record["completion_survivor_details"],
                "steam_bootstrap_excluded_pids": record["steam_bootstrap_excluded_pids"],
                "baseline_owner_exclusions": record["baseline_owner_exclusions"],
                **details,
            }))
        except Exception:
            # Diagnostics never influence launch or write authorization.
            pass

    def _discard_closed(self, key, record):
        if (not record["pending_attempts"] and not record["instances"]
                and not record["observation_error"] and not record["finish_uncertainty"]
                and record.get("completion_state") not in _PENDING_COMPLETION_STATES):
            self.records.pop(key, None)
            skse = self._skse_launches.pop(key, None)
            if skse is not None:
                skse.close()
            launch = self._direct_launches.pop(key, None)
            if launch is not None:
                launch.close()

    def poll(self):
        if not self.records:
            return
        with self._exclusive() as ready:
            if ready:
                self._poll()

    def _poll(self):
        now = time.monotonic()
        rapid_skse = any(now < launch.rapid_until and not launch.paired and not launch.problem
                         for launch in self._skse_launches.values())
        # A virtualized helper can appear before its short-lived tool child.
        rapid_direct = any(
            now < launch.rapid_until and not launch.problem
            and (launch.root is None or (isinstance(launch, _VirtualizedToolLaunch) and launch.child is None))
            for launch in self._direct_launches.values()
        )
        interval = .1 if rapid_skse or rapid_direct else .5
        if now - self._last_poll < interval:
            return
        self._last_poll = now
        # A shared enumeration can help pin candidates during tracking.
        # Completion, explicit reads, callbacks and SKSE's timed samples
        # must all collect fresh, independent evidence.
        inventory = _PollInventory(self.observer) if self._direct_launches else None
        for key, record in list(self.records.items()):
            # Background scans cannot resolve a completed path-only callback.
            # Explicit status requests still refresh visible path matches.
            if record.get("tracking") == "path_only" and not record["pending_attempts"]:
                continue
            self._observe(key, record, inventory=inventory)
            self._discard_closed(key, record)

    def _observe(self, key, record, *, inventory=None):
        skse = self._skse_launches.get(key)
        if skse is not None:
            if skse.problem is None:
                self._observe_skse(skse, record)
            return
        launch = self._direct_launches.get(key)
        if launch is not None:
            if launch.problem is None:
                self._observe_direct(launch, record, inventory if launch.finished_at is None else None)
            return
        try:
            if self.observer is None:
                raise OSError(getattr(self, "observer_error", "Process observation unavailable"))
            observed = self.observer(record["executable"])
            seen = set()
            for instance in observed:
                identity = (instance["pid"], instance["created"])
                if (type(identity[0]) is not int or type(identity[1]) is not int or identity[0] <= 0
                        or identity[1] < 0 or path_key(instance["executable"]) != path_key(record["executable"])
                        or identity in seen):
                    raise ValueError("Invalid or ambiguous observed process instance")
                seen.add(identity)
            if record["baseline_ids"] is None:
                record["baseline_ids"] = sorted(seen)
            elif seen - {tuple(item) for item in record["baseline_ids"]}:
                record["observed_after_launch"] = True
            if any(instance.get("children_observed", False) for instance in observed):
                record["tree_uncertainty"] = True
            record["instances"] = list(observed)
            record["observation_error"] = None
        except Exception as error:
            # Preserve last known instances and block; failure is not absence.
            record["observation_error"] = f"{type(error).__name__}: {error}"

    def _observe_skse(self, skse, record):
        checking = record["completion_state"] == "checking_survivors"
        waiting = record["completion_state"] == "waiting_for_process_exits"
        proved_exits = record["callback_exit_evidence"] or record["late_exit_evidence"]
        late_completed = False
        try:
            instances, evidence, survivors = skse.observe(
                callback_evidence=proved_exits if checking else None)
            if skse.early_finish_at is not None:
                skse.verify_late_exit_times(evidence)
            if waiting and not instances:
                # The first snapshot may have started before the last exit.
                # Collect completion/ancestry again with both exits known.
                instances, evidence, survivors = skse.observe(callback_evidence=evidence)
                skse.verify_late_exit_times(evidence)
                record["late_exit_evidence"] = evidence
                record["completion_state"] = "checking_survivors"
                checking = late_completed = True
        except Exception as error:
            self._reject_skse(skse, record, f"{type(error).__name__}: {error}", observation=True)
            return
        record["instances"] = instances
        record["last_observed_processes"] = evidence
        record["observed_after_launch"] = bool(evidence)
        record["tree_uncertainty"] = bool(evidence) and not skse.paired
        record["baseline_owner_exclusions"] = skse.baseline_owner_exclusions
        if checking:
            was_waiting = record["finish_uncertainty"] is not None and not late_completed
            record["completion_survivor_count"] = len(survivors)
            record["completion_survivor_pids"] = sorted(survivors)[:16]
            record["completion_survivor_details"] = skse.lineage.survivor_details(record["completion_survivor_pids"])
            record["steam_bootstrap_excluded_pids"] = sorted(skse.steam_excluded)[:65]
            if late_completed:
                self._skse_event("late_exits_verified", record)
            record["tree_uncertainty"] = bool(survivors)
            if survivors:
                reason = "Waiting for processes linked or potentially linked to the MO2 or SKSE launch"
                record["first_uncertainty"] = record["first_uncertainty"] or reason
                record["finish_uncertainty"] = reason
                if not was_waiting:
                    self._skse_event("waiting_for_survivors", record)
            else:
                record["finish_uncertainty"] = None
                record["completion_state"] = "verified"
                self._skse_event("recovered" if was_waiting or late_completed else "verified", record)

    def _names(self):
        names = set(self.manual)
        for key, record in list(self.records.items()):
            self._observe(key, record)
            if record["instances"]:
                names.add(record["executable"])
            if (record["pending_attempts"] > len(record["instances"]) or record["observation_error"]
                    or record["finish_uncertainty"] or record.get("completion_state") in _PENDING_COMPLETION_STATES):
                names.add(record["executable"] + " [launch outcome unconfirmed]")
            self._discard_closed(key, record)
        if self.global_uncertainty:
            names.add("[launch tracking unconfirmed] " + self.global_uncertainty)
        return names

    def __bool__(self):
        with self._exclusive() as ready:
            return not ready or bool(self._names())

    def __iter__(self):
        with self._exclusive() as ready:
            return iter(self._names() if ready else {"[launch tracking unconfirmed] observation in progress"})

    def describe(self, *, include_launch_details=True):
        with self._exclusive() as ready:
            if not ready:
                return {"running_applications": ["[launch tracking unconfirmed] observation in progress"],
                        "uncertainty": "Launch observation unavailable", "launches": []}
            return self._describe(include_launch_details)

    def _describe(self, include_launch_details):
        # _names observes the live processes and can retire a verified launch.
        # Both views must describe the same observation, even during exit.
        names = sorted(self._names())
        if not include_launch_details:
            summaries = []
            for record in islice(reversed(self.records.values()), 5):
                summary = {field: record[field] for field in (
                    "executable", "launch_number", "tracking", "completion_state", "pending_attempts",
                    "observation_error", "finish_uncertainty", "completion_survivor_count",
                ) if record.get(field) is not None}
                summary["instance_count"] = len(record["instances"])
                if record["tree_uncertainty"]:
                    summary["tree_uncertainty"] = True
                if record.get("missing_launch_evidence"):
                    summary["missing_launch_evidence"] = list(record["missing_launch_evidence"])
                summaries.append(summary)
            result = {"running_applications": names, "uncertainty": self.global_uncertainty,
                      "launch_count": len(self.records), "launches": summaries,
                      "omitted_launches": len(self.records) - len(summaries)}
            if names:
                result["details_request"] = {"action": "status", "params": {"include_launch_details": True}}
            return result
        return {"running_applications": names,
                "scope": "MO2 callback launches; exact executable instances observed read-only on Windows",
                "external_launches_certified": False, "pid_identity": "PID plus process creation time and full path",
                "cancellation_observable": False, "arbitrary_descendant_tree_certified": False,
                "skse_tracking": "standard managed Skyrim SE loader and directly launched game; "
                                 "require verified exits and check launch-linked or corroborated orphan workers",
                "command_wrapper_tracking": "MO2 2.5.2 direct cmd.exe launch with exact Windows "
                                            "identity, matching exit callback and observed descendants",
                "direct_tool_tracking": "MO2 2.5.2 direct executable with exact Windows identity, "
                                        "matching exit callback and observed descendants",
                "virtualized_tool_tracking": "MO2 2.5.2 helper for an executable or working directory under Mods; "
                                            "requires both paths, the physical tool child and matching exits",
                "unconfirmed_policy": "block changes; no time-based expiry or guessed cancellation",
                "restart_required_for_unobservable_canceled_launch": True,
                "uncertainty": self.global_uncertainty,
                "launches": deepcopy(list(self.records.values()))}
