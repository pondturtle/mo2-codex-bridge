"""Verify the native removal target using only directory and file metadata."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import stat
from time import monotonic

from .archive_worker import _parents
from .common import safe_existing_name
from .conflict_scan import _TreeWatch, _directory_stamp
from .nexus_archive import _DOWNLOAD_CHANGES, _linked
from .nexus_file_identity import pin_directory, windows_files
from .plugin_identity import plugin_filename_key, windows_name_key


_MAX_ENTRIES = 100_000
_MAX_DEPTH = 128
_MAX_SECONDS = 6


@dataclass(frozen=True, slots=True)
class _RemovalTargetEvidence:
    root: Path
    identity: tuple[str, str]
    portable_facts: dict | None
    root_plugins: frozenset[str]


def _identity(root):
    dev, ino, *_ = _directory_stamp(root)
    return str(dev), str(ino)


def _require_identity(root, expected):
    if _identity(root) != tuple(expected):
        raise ValueError('Removal target directory changed before native removal')


@contextmanager
def _hold_ancestors(root):
    if not root.is_absolute() or '..' in root.parts or root == Path(root.anchor):
        raise ValueError('Removal requires an exact local mod folder')
    if os.name == 'nt' and windows_files().GetDriveTypeW(root.anchor) != 3:
        raise ValueError('Removal target requires a fixed local NTFS volume')
    ancestry = _parents(root)
    with ExitStack() as held:
        for parent in reversed(root.parents):
            if parent != Path(root.anchor):
                held.enter_context(pin_directory(parent))
        if _parents(root) != ancestry:
            raise ValueError('Removal target ancestry changed before verification')
        yield


def validate_removal_target(root, identity, cancelled=None):
    """Reject unsafe descendants without opening file contents, even on large mods."""
    seen = 0
    root_plugins = set()
    deadline = monotonic() + _MAX_SECONDS
    # Windows watches supply the post-worker proof. The non-Windows fallback
    # is also used by portable tests which lack native MO2 and Windows watches.
    portable_facts = {} if os.name != 'nt' else None

    def check_budget():
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError('Removal target verification was cancelled before native removal')
        if seen > _MAX_ENTRIES or monotonic() >= deadline:
            raise ValueError('Removal target exceeds the metadata verification budget')

    def scan(folder, depth):
        nonlocal seen
        check_budget()
        if depth > _MAX_DEPTH:
            raise ValueError('Removal target exceeds the directory depth limit')
        with pin_directory(folder):
            before = _directory_stamp(folder)
            if depth == 0 and tuple(map(str, before[:2])) != tuple(identity):
                raise ValueError('Removal target directory changed before native removal')
            names = set()
            with os.scandir(folder) as listing:
                for entry in listing:
                    seen += 1
                    check_budget()
                    name = safe_existing_name(entry.name)
                    key = windows_name_key(name)
                    if key in names:
                        raise ValueError('Ambiguous file names prevent verified mod removal')
                    names.add(key)
                    child = folder / name
                    info = child.lstat()
                    if _linked(info) or not info.st_ino:
                        raise ValueError('Links or unverifiable entries prevent verified mod removal')
                    if portable_facts is not None:
                        portable_facts[child] = (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                                                 info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)
                    if stat.S_ISDIR(info.st_mode):
                        scan(child, depth + 1)
                    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError('Linked or nonregular files prevent verified mod removal')
                    elif depth == 0 and child.suffix.lower() in {'.esp', '.esm', '.esl'}:
                        root_plugins.add(plugin_filename_key(name))
            if _directory_stamp(folder) != before:
                raise ValueError('Removal target changed during verification')

    # The worker owns its pins independently of the GUI wait. A timeout can
    # release the GUI scope before a cancelled worker finishes unwinding.
    with _hold_ancestors(root):
        scan(root, 0)
        check_budget()
    return _RemovalTargetEvidence(root, tuple(identity), portable_facts, frozenset(root_plugins))


def _require_empty_separator(root):
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.name.lower() == 'meta.ini':
                info = (root / entry.name).lstat()
                if stat.S_ISREG(info.st_mode) and not _linked(info) and info.st_nlink == 1:
                    continue
            raise ValueError('Separator contains unexpected files; removal refused')


@contextmanager
def observe_empty_separator(root):
    """Keep ancestors pinned across native removal, releasing only the target."""
    with _hold_ancestors(root), ExitStack() as handoff:
        pin = handoff.enter_context(ExitStack())
        if not pin.enter_context(pin_directory(root, verify_filesystem=True)):
            raise ValueError('Separator removal requires verified directory change tracking')
        watch = None
        if os.name == 'nt':
            watch = _TreeWatch(root, changes=_DOWNLOAD_CHANGES)
            handoff.callback(watch.close)
        stamp = _directory_stamp(root)
        _require_empty_separator(root)

        def finish():
            _require_empty_separator(root)
            # Check through release of the target handle. MO2 must be able to
            # delete that directory. Its own deletion is unconditional.
            pin.close()
            if _directory_stamp(root) != stamp or (watch is not None and not watch.current()):
                raise ValueError('Separator changed before removal')
            handoff.close()

        yield finish


@contextmanager
def observe_removal_target(root, identity):
    """Keep the verified target pinned and watched up to the native call."""
    root = Path(root)
    with _hold_ancestors(root), ExitStack() as handoff:
        stable = handoff.enter_context(pin_directory(root, verify_filesystem=True))
        if not stable:
            raise ValueError('Removal target requires verified NTFS change tracking')
        _require_identity(root, identity)
        watch = None
        if os.name == 'nt':
            watch = _TreeWatch(root, changes=_DOWNLOAD_CHANGES)
            handoff.callback(watch.close)

        def finish(worker_proof):
            if (not isinstance(worker_proof, _RemovalTargetEvidence)
                    or (worker_proof.root, worker_proof.identity) != (root, tuple(identity))):
                raise ValueError('Removal target verification did not return matching evidence')
            _require_identity(root, identity)
            if watch is None:
                if validate_removal_target(root, identity) != worker_proof:
                    raise ValueError('Removal target changed during the final verification')
            elif not watch.current():
                raise ValueError('Removal target changed during the final verification')
            # MO2 must be able to remove the root. After the final permission
            # check, release these handles and call MO2 without pumping Qt.
            handoff.close()

        yield finish
