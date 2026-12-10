"""Summarize recovery files by sampling local directory metadata on demand."""

from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import stat
from time import monotonic

from .archive_worker import _parents
from .nexus_archive import _linked
from .nexus_file_identity import pin_directory


_DIRECTORIES = {
    'mutation_receipts': 'mutation-receipts',
    'nexus_tracking': 'nexus-download-intents',
    'setup_backups': 'setup-backups',
    'setup_staging': 'setup-staging',
    'mod_backups': 'backups',
}
_ENTRY_LIMIT = 12_000
_DEPTH_LIMIT = 24
_SECONDS_LIMIT = 2


class _ScanLimited(Exception):
    pass


def _file(info, row):
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        row['omissions'].add('linked_or_nonregular_entry')
        return
    row['file_count'] += 1
    row['known_bytes'] += info.st_size


def _inventory(path, row, budget, depth):
    if depth > _DEPTH_LIMIT:
        row['omissions'].add('depth_limit')
        return
    try:
        with pin_directory(path):
            before = path.lstat()
            with os.scandir(path) as entries:
                for entry in entries:
                    budget(count=True)
                    child = path / entry.name
                    try:
                        # Windows DirEntry.stat does not supply a usable link count.
                        info = child.lstat()
                    except OSError:
                        row['omissions'].add('entry_unavailable')
                        continue
                    if not _linked(info) and stat.S_ISDIR(info.st_mode):
                        _inventory(child, row, budget, depth + 1)
                    else:
                        _file(info, row)
            after = path.lstat()
            if (before.st_dev, before.st_ino, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_mtime_ns):
                row['omissions'].add('directory_changed')
    except (OSError, ValueError):
        row['omissions'].add('directory_unavailable')


def summarize_recovery_storage(data, cancelled=None):
    """Count logical sizes in known bridge-owned locations, without opening payloads."""
    root = Path(data)
    categories = {'audit_log': 'audit.jsonl', **_DIRECTORIES}
    rows = {name: {'file_count': 0, 'known_bytes': 0, 'omissions': set()} for name in categories}
    deadline = monotonic() + _SECONDS_LIMIT
    entries = 0
    free = None

    def budget(*, count=False):
        nonlocal entries
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError('Recovery storage report was cancelled')
        if monotonic() >= deadline:
            raise _ScanLimited('time_limit')
        if count:
            if entries == _ENTRY_LIMIT:
                raise _ScanLimited('entry_limit')
            entries += 1

    try:
        if not root.is_absolute() or '..' in root.parts or root == Path(root.anchor):
            raise ValueError('Recovery storage requires a local bridge data directory')
        parent_ids = _parents(root)
        with ExitStack() as held:
            for path in (*reversed(root.parents), root):
                if path != Path(path.anchor):
                    held.enter_context(pin_directory(path))
            if _parents(root) != parent_ids:
                raise ValueError('Recovery storage parents changed before inspection')
            try:
                free = shutil.disk_usage(root).free
            except OSError:
                pass
            for name, leaf in categories.items():
                row = rows[name]
                path = root / leaf
                try:
                    budget()
                    info = path.lstat()
                    if name == 'audit_log':
                        _file(info, row)
                    elif not _linked(info) and stat.S_ISDIR(info.st_mode):
                        _inventory(path, row, budget, 0)
                    else:
                        row['omissions'].add('linked_or_nonregular_entry')
                except FileNotFoundError:
                    continue  # This category has not been created.
                except _ScanLimited as error:
                    row['omissions'].add(str(error))
                except OSError:
                    row['omissions'].add('entry_unavailable')
    except (OSError, ValueError):
        for row in rows.values():
            row['omissions'].add('data_root_unavailable')

    for row in rows.values():
        row['complete'] = not row['omissions']
        row['omissions'] = sorted(row['omissions'])
    complete = all(row['complete'] for row in rows.values())
    return {'status': 'ok' if complete else 'partial', 'complete': complete,
            'scope': 'Bridge recovery data for this MO2 instance. Excludes MO2 native backups, external backups and connector rollback files.',
            'size_basis': 'logical_file_bytes',
            'consistency': 'Observed file sizes during a read-only scan. Files may change during or after the report.',
            'file_count': sum(row['file_count'] for row in rows.values()),
            'known_bytes': sum(row['known_bytes'] for row in rows.values()),
            'volume_free_bytes': free, 'categories': rows}
