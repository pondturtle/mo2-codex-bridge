"""Bounded archive verification without organizer access from the worker."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
import hashlib
import os
from pathlib import Path
import re
import stat
from threading import Event
from time import monotonic

from .nexus_archive import (
    _ARCHIVE_CHUNK, _MAX_META_BYTES, _UNFINISHED, _metadata, _metadata_bytes, _root,
    INSTALLABLE_ARCHIVE_EXTENSIONS,
    _download_signature,
    _file_info,
    _handle_signature,
    _linked,
    _plain_filename,
    _stable_read,
    _windows_files,
)
from .nexus_file_identity import pinned_path_change_signature, supports_archive_hash_reuse

_MAX_WAIT_MS = 15 * 60 * 1000


class ArchiveEvidenceChanged(ValueError):
    """The archive no longer matches an observed identity or size."""


def archive_path(value):
    """Validate the request spelling without following its path."""
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Specify an absolute local mod archive path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Specify an absolute local mod archive path")
    if os.name == "nt" and (not re.fullmatch(r"[A-Za-z]:\\", path.anchor)
                            or any(":" in part for part in path.parts[1:])):
        raise ValueError("The mod archive must be on a local drive")
    if not _plain_filename(path.name) or path.suffix.casefold() not in INSTALLABLE_ARCHIVE_EXTENSIONS:
        raise ValueError("Specify an existing local mod archive")
    return path


def _archive_conflict(*, unfinished):
    error = ValueError('Another download uses this archive name. Check Downloads. '
                       'Use a uniquely named external archive and verify its checksum before retrying.')
    error.bridge_failure = {'reason': 'archive_name_conflict',
                            'detail': 'unfinished_name_collision' if unfinished else 'archive_name_collision'}
    return error


def check_install_source(archive, downloads, *, preflight=False):
    """MO2 2.5.2 adds installedFiles by basename, even for an external path.

    Check just the two possible payload paths. An unfinished download has
    the final name in MO2's index. Never refresh the queue or open its files.
    """
    try:
        root, identity = _root(downloads)
    except (ValueError, OSError) as exc:
        # _root's validation messages are fixed text. Never relay an OS path.
        problem = str(exc) if isinstance(exc, ValueError) else 'Cannot inspect the MO2 download directory'
        error = ValueError(f'{problem}. Even external installs require an accessible Downloads folder '
                           'on a fixed local drive without links or junctions to rule out name collisions.')
        error.bridge_failure = {'reason': 'archive_origin_unknown', 'detail': 'downloads_directory_unverified'}
        raise error from exc
    try:
        local = archive.parent == root
        if local:
            parent = archive.parent.lstat()
            local = identity == [str(parent.st_dev), str(parent.st_ino)]
        for leaf in (archive.name, archive.name + _UNFINISHED):
            if local and leaf == archive.name:
                continue
            try:
                (root / leaf).lstat()
            except FileNotFoundError:
                continue
            raise _archive_conflict(unfinished=leaf != archive.name)
        # InstallationManager reads the sibling even for external archives.
        # Inspect the entry only. MO2 owns reading and updating the companion.
        try:
            if not local:
                _parents(archive)
            # Avoid a recovery write for an absent source. The actual input
            # is still pinned and hashed at use, independently of this hint.
            if preflight:
                _file_info(archive)
        except FileNotFoundError as exc:
            error = ValueError('The source archive is missing. Check the exact file path before installing.')
            error.bridge_failure = {'reason': 'source_archive_missing'}
            raise error from exc
        try:
            _file_info(archive.with_name(archive.name + '.meta'))
        except FileNotFoundError:
            pass
        return local
    except (ValueError, OSError) as exc:
        if hasattr(exc, 'bridge_failure'):
            raise
        error = ValueError('Cannot verify the archive source. Check Downloads and the archive .meta file before installing.')
        error.bridge_failure = {'reason': 'archive_origin_unknown'}
        raise error from exc


def _installed_ids(raw):
    """Read only the native array for a fresh, non-merged install."""
    inside = seen = False
    values = {}
    for line in raw.decode('utf-8-sig').replace('\r', '\n').split('\n'):
        line = line.strip(' \t')
        if line.startswith('['):
            inside = line.casefold() == '[installedfiles]'
            if not inside and line[1:].partition(']')[0].strip().casefold() == 'installedfiles':
                raise ValueError('Ambiguous installedFiles section')
            if inside and seen:
                raise ValueError('Repeated installedFiles section')
            seen |= inside
        elif inside and line and not line.startswith((';', '#')):
            key, _, value = line.partition('=')
            key = key.strip().casefold()
            if key in values or not re.fullmatch(r'-?[0-9]{1,10}', value.strip()):
                raise ValueError('Invalid installedFiles entry')
            values[key] = int(value)
    if not values or values == {'size': 0}:
        return None
    if set(values) != {'size', r'1\modid', r'1\fileid'} or values['size'] != 1:
        raise ValueError('Unexpected installedFiles entries')
    return values[r'1\modid'], values[r'1\fileid']


def _origin_failure(detail, *, oversized=None):
    message = (f'{oversized} exceeds the 1 MiB verification limit after installation.' if oversized else
               'Cannot confirm the installed archive source.')
    error = RuntimeError(f'{message} Inspect the original job with mo2_job and check the staged mod '
                         'and Downloads before changing activation. Do not reinstall.')
    error.bridge_failure = {'reason': 'installed_archive_origin_unverified', 'detail': detail}
    if oversized:
        error.bridge_failure.update(limit_bytes=_MAX_META_BYTES)
    return error


def _read_origin_file(path, evidence, parse):
    installed = parse is _installed_ids
    kind = 'installed_meta' if installed else 'download_meta'
    try:
        with _stable_read(path, _MAX_META_BYTES) as (stream, size):
            evidence[path] = _download_signature(stream)
            raw = _metadata_bytes(stream, size, [size])
            try:
                return parse(raw)
            except ValueError as exc:
                raise _origin_failure(kind + '_malformed') from exc
    except FileNotFoundError as exc:
        raise _origin_failure(kind + '_missing') from exc
    except ValueError as exc:
        # Obtain the actual limit diagnosis only on the failed path.
        if _file_info(path).st_size > _MAX_META_BYTES:
            raise _origin_failure(kind + '_too_large', oversized='meta.ini' if installed else 'Download .meta') from exc
        raise _origin_failure(kind + '_unverified') from exc


def _origin_metadata(archive, downloads, path, cancelled):
    evidence = {}
    try:
        local = check_install_source(archive, downloads)
        _parents(path)
        ids = _read_origin_file(path, evidence, _installed_ids)
        # MO2 may persist the ID array later. An empty array or a pair
        # of sentinel IDs cannot establish any particular Nexus identity.
        if ids is not None:
            if not local:
                raise _origin_failure('external_zero_ids' if ids == (0, 0) else 'external_inherited_ids')
            if max(ids) > 0:
                if min(ids) <= 0 or max(ids) > 2147483647:
                    raise _origin_failure('invalid_download_ids')
                companion = archive.with_name(archive.name + '.meta')
                meta = _read_origin_file(companion, evidence, _metadata)
                if (str(ids[0]), str(ids[1])) != (meta.get('modid'), meta.get('fileid')):
                    raise _origin_failure('download_ids_disagree')
            else:
                ids = None
        return local, (path, ids, evidence)
    except (OSError, ValueError, RuntimeError) as exc:
        if getattr(exc, 'bridge_failure', {}).get('reason') == 'installed_archive_origin_unverified':
            raise
        detail = getattr(exc, 'bridge_failure', {}).get('detail', 'origin_metadata_unavailable')
        raise _origin_failure(detail) from exc


def installed_identity(archive, downloads, folder, cancelled):
    """Reuse the post-install hash worker. Do not interpret descriptive MO2 fields."""
    actual = archive_identity(archive, cancelled)
    return actual, *_origin_metadata(archive, downloads, folder / 'meta.ini', cancelled)


class InstallOrigin:
    """Transient evidence for one native install. Never reusable across jobs."""

    def __init__(self, archive, downloads, local, evidence):
        self.archive, self.downloads, self.local = archive, downloads, local
        self.path, self.ids, self.files = evidence

    def _current(self):
        try:
            return all(pinned_path_change_signature(p, download=True) == sig for p, sig in self.files.items())
        except (OSError, ValueError, RuntimeError) as exc:
            raise _origin_failure('metadata_identity_unavailable') from exc

    def refresh(self, verifier):
        """Only changed metadata needs another worker. Recheck all guards after any wait."""
        if self._current():
            return
        try:
            local, (_, ids, files) = verifier.run(_origin_metadata, self.archive, self.downloads, self.path,
                                                   retry_interrupted=True)
        except ArchiveVerificationError as exc:
            raise _origin_failure(exc.reason) from exc
        # MO2 may save IDs late. Once confirmed they cannot disappear or
        # change, even if both files are edited to match each other.
        if local != self.local:
            raise _origin_failure('download_location_changed')
        if self.ids is not None and ids != self.ids:
            raise _origin_failure('confirmed_ids_changed')
        self.ids, self.files = ids, files

    def check(self, mod):
        """Non-yielding check immediately before a setter or successful completion."""
        try:
            reported = mod.installationFile()
        except (OSError, ValueError, RuntimeError, AttributeError, TypeError) as exc:
            raise _origin_failure('native_source_unavailable') from exc
        if not isinstance(reported, str) or not reported:
            raise _origin_failure('native_source_unavailable')
        expected = Path(self.archive.name) if self.local else self.archive
        if Path(reported) != expected:
            raise _origin_failure('native_basename_only' if Path(reported) == Path(self.archive.name)
                                  else 'native_source_mismatch')
        try:
            local = check_install_source(self.archive, self.downloads)
        except (OSError, ValueError, RuntimeError) as exc:
            detail = getattr(exc, 'bridge_failure', {}).get('detail', 'downloads_unverified')
            raise _origin_failure(detail) from exc
        if self.local != local:
            raise _origin_failure('download_location_changed')
        if not self._current():
            raise _origin_failure('metadata_changed')
        return 'download_ids_match' if self.ids else 'path_only'


def _parents(path):
    if os.name == "nt" and _windows_files().GetDriveTypeW(path.anchor) not in {2, 3, 5, 6}:
        raise ValueError("The mod archive must be on a local drive")
    signatures = []
    for parent in reversed(path.parents):
        info = parent.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode) or not info.st_ino:
            raise ValueError("The mod archive has a linked or unverifiable parent directory")
        signatures.append([str(info.st_dev), str(info.st_ino)])
    return signatures


@contextmanager
def _pinned_archive(path):
    parents = _parents(path)
    # Use the current size as the maximum for this read and reject growth,
    # rather than imposing a different supported archive size.
    maximum = _file_info(path).st_size
    with _stable_read(path, maximum) as (stream, size):
        signature = _handle_signature(stream)
        if _parents(path) != parents:
            raise ArchiveEvidenceChanged("Archive directory changed during verification")
        facts = {"path": str(path), "bytes": size, "mtime_ns": os.fstat(stream.fileno()).st_mtime_ns,
                 "file_identity": signature, "parent_identity": parents}
        yield stream, facts
        if _handle_signature(stream) != signature or _parents(path) != parents:
            raise ArchiveEvidenceChanged("Archive changed during verification")


def validate_archive(value):
    path = archive_path(value)
    with _pinned_archive(path):
        pass
    return path


def archive_identity(path, cancelled=None, *, inspect=None):
    if cancelled is not None and cancelled.is_set():
        raise RuntimeError("Archive verification cancelled")
    with _pinned_archive(path) as (stream, facts):
        remaining = facts["bytes"]
        digest = hashlib.sha256()
        while remaining:
            if cancelled is not None and cancelled.is_set():
                raise RuntimeError("Archive verification cancelled")
            chunk = stream.read(min(_ARCHIVE_CHUNK, remaining))
            if not chunk:
                raise ArchiveEvidenceChanged("Archive changed during verification")
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1):
            raise ArchiveEvidenceChanged("Archive changed during verification")
        identity = {**facts, "sha256": digest.hexdigest()}
        if inspect is not None:
            inspect(stream, identity, cancelled)
        return identity


@contextmanager
def pin_install_archive(path):
    """Keep the original file pinned across preflight only on supported Windows volumes."""
    if os.name == 'nt':
        with _pinned_archive(path) as (stream, facts):
            if supports_archive_hash_reuse(stream.fileno()):
                # The read handle denies writers and renames. The worker uses
                # its own compatible read handle for the initial full hash.
                yield facts
                return
    yield None


def require_matching_archive_identity(facts, expected):
    if facts != {key: value for key, value in expected.items() if key != "sha256"}:
        raise ArchiveEvidenceChanged("Archive changed since preflight; inspect before retrying")


def verify_archive_identity(path, expected):
    # Native installers may need their own sharing mode. Close this identity
    # handle before handing the path to MO2 and confirm SHA-256 afterward.
    with _pinned_archive(path) as (_, facts):
        require_matching_archive_identity(facts, expected)


class ArchiveVerificationError(RuntimeError):
    """A wait failure distinguishable from the archive worker's own error."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


class ArchiveVerifier:
    def __init__(self, wait_until, *, prepare_rearm=None):
        self._wait_until = wait_until
        self._prepare_rearm = prepare_rearm
        self._executor = None
        self._future = None
        self._cancelled = None
        self._closed = False

    @property
    def worker_active(self):
        return self._future is not None and not self._future.done()

    def hash(self, path, *, retry_interrupted=False, inspect=None):
        task = archive_identity if inspect is None else partial(archive_identity, inspect=inspect)
        return self.run(task, path, retry_interrupted=retry_interrupted)

    def run(self, task, *args, retry_interrupted=False, interrupt=None):
        """Run a bounded filesystem verification with no organizer calls."""

        def wait_failure(reason, message):
            if retry_interrupted or interrupt is not None:
                return ArchiveVerificationError(reason, message)
            return RuntimeError(message)

        def interrupted():
            return interrupt is not None and interrupt.is_set()

        def check_interruption():
            if interrupted():
                raise ArchiveVerificationError("archive_verification_interrupted_for_launch",
                                               "A tool launch interrupted archive verification")

        closed_message = "Archive verification cancelled because the bridge is closing"
        if self._closed:
            raise wait_failure("archive_verification_cancelled", closed_message)
        check_interruption()
        if self._wait_until is None:
            result = task(*args, interrupt)
            check_interruption()
            return result
        if self.worker_active:
            raise wait_failure("archive_verification_worker_busy", "A previous archive verification is still stopping")
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="MO2Archive")
        cancelled = Event()
        future = self._executor.submit(task, *args, cancelled)
        self._future, self._cancelled = future, cancelled
        try:
            deadline = monotonic() + _MAX_WAIT_MS / 1000

            def finished():
                return self._closed or interrupted() or future.done()

            for attempt in range(2 if retry_interrupted else 1):
                try:
                    if not attempt:
                        self._wait_until(finished, _MAX_WAIT_MS)
                    else:
                        # Let the GUI owner finish handling shutdown before a
                        # new nested wait. Keep the original deadline and worker.
                        if self._prepare_rearm is not None:
                            self._prepare_rearm()
                        wait_ms = int((deadline - monotonic()) * 1000)
                        if wait_ms > 0 and not finished():
                            self._wait_until(finished, wait_ms)
                except Exception as error:
                    check_interruption()
                    if not retry_interrupted:
                        raise
                    if self._closed:
                        raise wait_failure("archive_verification_cancelled", closed_message) from error
                    raise ArchiveVerificationError("archive_verification_wait_failed", str(error)) from error
                if self._closed:
                    raise wait_failure("archive_verification_cancelled", closed_message)
                check_interruption()
                # The GUI wait can return before its poll has seen a completed
                # future. Read the actual worker result (including its error).
                if future.done():
                    return future.result()
                remaining = deadline - monotonic()
                if remaining <= 0 or (retry_interrupted and remaining < 0.001):
                    raise wait_failure("archive_verification_timeout",
                                       "Archive verification timed out; inspect the job before retrying")
            raise wait_failure("archive_verification_wait_interrupted",
                               "Archive verification wait was interrupted before the worker finished. "
                               "Inspect the job before retrying.")
        finally:
            cancelled.set()
            future.cancel()
            if future.done():
                self._future, self._cancelled = None, None

    def close(self):
        self._closed = True
        if self._cancelled is not None:
            self._cancelled.set()
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
