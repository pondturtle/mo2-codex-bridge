"""Verify a disabled staged tree against a plain ZIP without extracting it."""

from contextlib import contextmanager, ExitStack, nullcontext
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import zipfile
import zlib

from .archive_worker import _parents, _pinned_archive, archive_path
from .common import _validate_existing_component
from .conflict_scan import _TreeWatch
from .nexus_archive import _ARCHIVE_CHUNK, _file_info, _fingerprint, _linked, _read_handle
from .nexus_file_identity import content_signature, pinned_path_change_signature as path_change_signature


_MAX_ENTRIES = 4096
_MAX_BYTES = 512 * 1024 * 1024
_MAX_ZIP_DIRECTORY = 4 * 1024 * 1024
_MAX_DEPTH = 32
_MAX_RELATIVE_UNITS = 1024
_END = struct.Struct('<4s4H2IH')
_LOCAL_HEADER = struct.Struct('<4s5H3I2H')
_ZIP_END_SIGNATURE = b'PK\x05\x06'
_ZIP_LOCAL_SIGNATURE = b'PK\x03\x04'
_ZIP64_LOCATOR = b'PK\x06\x07'
_EXTRA_FIELDS = {0x0001, 0x000A, 0x5455, 0x7875}  # ZIP64, time stamps, Unix UID/GID
_ZIP_FLAGS = 0x080E  # UTF-8, data descriptor and Deflate options
_META = 'meta.ini'
# Notice namespace, attribute, size, last-write, creation-time and security changes.
_STAGED_TREE_CHANGES = 0x001 | 0x002 | 0x004 | 0x008 | 0x010 | 0x040 | 0x100
STAGED_PAYLOAD_MISMATCH = 'Staged files do not match the direct ZIP payload'


class StagedPayloadMismatch(ValueError):
    """The staged files differ from the expected direct ZIP layout or bytes."""


class StagedPayloadUnsupportedLayout(ValueError):
    """Recognized installer layouts that require native FOMOD interpretation."""


class StagedPayloadEvidenceChanged(ValueError):
    """The staged file evidence could not be kept current through its check."""


@dataclass(frozen=True)
class _StagedEvidence:
    root_state: tuple
    listed: tuple
    signatures: dict
    watch: _TreeWatch | None
    pins: ExitStack

    def close(self):
        self.pins.close()
        if self.watch is not None:
            self.watch.close()

    def __del__(self):
        # Also release results abandoned during a worker interruption.
        self.close()


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise RuntimeError('Staged payload verification was cancelled')


def _payload_chunks(stream, size, cancelled):
    remaining = size
    while remaining:
        _check_cancelled(cancelled)
        chunk = stream.read(min(_ARCHIVE_CHUNK, remaining))
        if not chunk:
            raise ValueError('Payload size changed during verification')
        remaining -= len(chunk)
        yield chunk
    if stream.read(1):
        raise ValueError('Payload exceeds its recorded size')


def _read_digest(stream, size, cancelled):
    digest = hashlib.sha256()
    for chunk in _payload_chunks(stream, size, cancelled):
        digest.update(chunk)
    return digest.hexdigest()


def _directory_info(path):
    info = path.lstat()
    if _linked(info) or not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise ValueError('A staged path is not a verifiable ordinary directory')
    return info


def _stage_path(stage):
    path = Path(stage)
    if not path.is_absolute() or '..' in path.parts or '\0' in str(path):
        raise ValueError('The staged directory must have an absolute local path')
    if os.name == 'nt' and (not re.fullmatch(r'[A-Za-z]:\\', path.anchor)
                            or any(':' in part for part in path.parts[1:])):
        raise ValueError('The staged directory must be on a local drive')
    return path


def _directory_id(path):
    info = _directory_info(path)
    return [str(info.st_dev), str(info.st_ino)]


def _stage_root(stage):
    path = _stage_path(stage)
    parents = _parents(path)
    return path, _directory_id(path), parents


def staged_directory_identity(path):
    """Identify a directory and reject linked or unverifiable ancestors."""
    return _stage_root(path)[1]


def verify_update_folders(checkpoint, *, before_install=False):
    """Bind both native destinations independently of ZIP payload verification."""
    original_path, original, _ = _stage_root(checkpoint['original']['path'])
    if not original or original != checkpoint['original_identity']:
        raise ValueError('The original mod folder identity changed')
    if before_install:
        return
    # Siblings share one ancestor walk only within this uninterrupted check.
    # Check each leaf independently and never carry evidence across a callback.
    path = _stage_path(checkpoint['replacement']['path'])
    if path.parent.parts != original_path.parent.parts:
        _parents(path)
    stage = _directory_id(path)
    # Older verified journals recorded only the worker's stage identity.
    proof = checkpoint.get('proof')
    expected = checkpoint.get('replacement_identity', (proof or {}).get('stage_identity'))
    if (not stage or stage == original or stage != expected
            or proof is not None and stage != proof.get('stage_identity')):
        raise ValueError('The staged mod folder identity changed')


def _parts(relative):
    parts = relative.split('/')
    if len(parts) > _MAX_DEPTH or any(not part or part in {'.', '..'} or part.endswith((' ', '.'))
                                     for part in parts):
        raise ValueError('Unsafe path in staged payload')
    for part in parts:
        _validate_existing_component(part)
    if len(relative.encode('utf-16-le')) // 2 > _MAX_RELATIVE_UNITS:
        raise ValueError('Staged payload path exceeds its verification limit')
    return parts


def _remember_entry(entries, name, directory):
    key = name.casefold()
    if entries.setdefault(key, (name, directory)) != (name, directory):
        raise ValueError('Staged payload contains ambiguous file names')
    if len(entries) > _MAX_ENTRIES:
        raise ValueError('Staged payload has too many entries for verification')


def _zip_footer(stream, size):
    # Bound what ZipFile can allocate for the directory before it parses it.
    tail_size = min(size, _END.size + 65535)
    stream.seek(size - tail_size)
    tail = stream.read(tail_size)
    start = tail.rfind(_ZIP_END_SIGNATURE)
    if start < 0 or start + _END.size > len(tail):
        raise ValueError('The source has no complete ZIP directory')
    _, disk, directory_disk, local_count, count, length, offset, comment = _END.unpack_from(tail, start)
    end_position = size - tail_size + start
    if (disk or directory_disk or local_count != count or not 1 <= count <= _MAX_ENTRIES
            or not count * 46 <= length <= _MAX_ZIP_DIRECTORY or offset + length != end_position
            or start + _END.size + comment != len(tail)):
        raise ValueError('The source is not a supported single-directory ZIP')
    if end_position >= 20:
        stream.seek(end_position - 20)
        if stream.read(4) == _ZIP64_LOCATOR:
            raise ValueError('ZIP64 directory layout needs manual review')
    return count, offset


def check_zip_activation_capacity(stream, identity, cancelled, *, expected_hash):
    """Check declared budgets on the hash worker. This grants no activation authority."""
    if expected_hash is not None and identity['sha256'] != expected_hash:
        return  # The caller rejects the checksum first.
    _check_cancelled(cancelled)
    size = identity['bytes']
    if size > _MAX_BYTES:
        detail, amount, label = 'zip_source_too_large', size, 'Source ZIP'
    else:
        try:
            count, offset = _zip_footer(stream, size)
            with zipfile.ZipFile(stream) as archive:
                if len(archive.infolist()) != count or archive.start_dir != offset:
                    raise ValueError('Conflicting ZIP directory records')
                total = sum(member.file_size for member in archive.infolist())
        except (ValueError, zipfile.BadZipFile, struct.error, NotImplementedError, EOFError) as exc:
            error = ValueError('Cannot establish the ZIP verification budget. No installation was attempted.')
            error.bridge_failure = {'reason': 'zip_activation_directory_unverified'}
            raise error from exc
        if total <= _MAX_BYTES:
            return
        detail, amount, label = 'zip_unpacked_too_large', total, 'ZIP unpacked payload'
    error = ValueError(f'{label} exceeds its verification limit. Nothing was installed. '
                       'Request disabled staging separately for manual review.')
    error.bridge_failure = {'reason': 'zip_activation_capacity_exceeded', 'detail': detail,
                            'limit_bytes': _MAX_BYTES, 'source_bytes': size}
    if detail == 'zip_unpacked_too_large':
        error.bridge_failure['unpacked_bytes'] = amount
    raise error


def _safe_extra(data):
    offset = 0
    seen = set()
    while offset < len(data):
        if len(data) - offset < 4:
            raise ValueError('Malformed ZIP extra metadata')
        code, size = struct.unpack_from('<HH', data, offset)
        if code not in _EXTRA_FIELDS or code in seen:
            raise ValueError('ZIP extra metadata needs manual review')
        seen.add(code)
        offset += 4 + size
    if offset != len(data):
        raise ValueError('Truncated ZIP extra metadata')


def _reachable_fomod(entries, files):
    # InstallerFomod::findFomodDirectory stops at the first FOMOD directory
    # and otherwise descends through a sole child directory. Include explicit
    # empty siblings as well as implicit parents. A layout alone never proves
    # which installer handled the request.
    children = {}
    for path, (_, directory) in entries.items():
        parent, _, name = path.rpartition('/')
        children.setdefault(parent, {})[name] = directory
    parent = ''
    while True:
        siblings = children.get(parent, {})
        prefix = parent + '/' if parent else ''
        if siblings.get('fomod'):
            config = entries.get(prefix + 'fomod/moduleconfig.xml')
            return bool(config and not config[1] and files[config[0]].file_size)
        if len(siblings) != 1:
            return False
        name, directory = next(iter(siblings.items()))
        if not directory:
            return False
        parent = prefix + name


def _zip_entries(stream, archive, count, directory_offset):
    members = archive.infolist()
    if len(members) != count or archive.start_dir != directory_offset:
        raise ValueError('The source ZIP has conflicting directory records')
    entries, files, declared = {}, {}, set()
    total = 0
    has_fomod_directory = False
    for info in members:
        raw = info.orig_filename
        directory = info.is_dir()
        name = raw[:-1] if directory else raw
        parts = _parts(name)
        if raw != info.filename or parts[0].casefold() == _META or name.casefold() in declared:
            raise ValueError('ZIP archive contains a duplicate, normalized, or reserved file name')
        declared.add(name.casefold())
        mode = stat.S_IFMT(info.external_attr >> 16)
        if (mode not in {0, stat.S_IFDIR if directory else stat.S_IFREG}
                or info.external_attr & 0x408 or (not directory and info.external_attr & 0x10)
                or info.flag_bits & ~_ZIP_FLAGS or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                or directory and info.file_size):
            raise ValueError('ZIP includes unsafe or unsupported file types or metadata')
        _safe_extra(info.extra)
        if not 0 <= info.header_offset <= directory_offset - _LOCAL_HEADER.size:
            raise ValueError('ZIP local header is outside its expected bounds')
        stream.seek(info.header_offset)
        header = _LOCAL_HEADER.unpack(stream.read(_LOCAL_HEADER.size))
        name_size, extra_size = header[-2:]
        if (header[0] != _ZIP_LOCAL_SIGNATURE or header[2] != info.flag_bits or header[3] != info.compress_type
                or stream.tell() + name_size + extra_size + info.compress_size > directory_offset):
            raise ValueError('ZIP local and directory metadata disagree')
        local_name = stream.read(name_size)
        if local_name != raw.encode('utf-8' if info.flag_bits & 0x800 else 'cp437'):
            raise ValueError('ZIP contains conflicting local and directory names')
        extra = stream.read(extra_size)
        if len(extra) != extra_size:
            raise ValueError('ZIP extra metadata is incomplete')
        _safe_extra(extra)
        for depth in range(1, len(parts)):
            _remember_entry(entries, '/'.join(parts[:depth]), True)
        _remember_entry(entries, name, directory)
        folded_parts = [part.casefold() for part in parts]
        if 'fomod' in (folded_parts if directory else folded_parts[:-1]):
            has_fomod_directory = True
        if not directory:
            total += info.file_size
            if total > _MAX_BYTES:
                raise ValueError('ZIP unpacked payload exceeds its verification limit')
            files[name] = info
    if has_fomod_directory and not _reachable_fomod(entries, files):
        raise ValueError('The ZIP contains FOMOD metadata without a recognized installer configuration. '
                         'Review the staged files before activation.')
    if not files:
        raise ValueError('The source archive has no verifiable payload files')
    return entries, files, total, has_fomod_directory


def _zip_payload(path, expected_identity, cancelled, *, source_pinned=False, layout_only=False):
    if path.suffix.casefold() != '.zip':
        raise ValueError('Only direct-layout ZIP payloads can be verified')
    with _pinned_archive(path) as (stream, facts):
        if facts != {key: value for key, value in expected_identity.items() if key != 'sha256'}:
            raise ValueError('Source archive identity changed before staged verification')
        if facts['bytes'] > _MAX_BYTES:
            raise ValueError('Source ZIP exceeds its verification limit')
        # A caller-held NTFS pin spans the successful full post-install
        # hash and this worker. In all other cases, hash the raw ZIP again.
        if (not layout_only and not source_pinned
                and _read_digest(stream, facts['bytes'], cancelled) != expected_identity.get('sha256')):
            raise ValueError('Source archive bytes changed before staged verification')
        count, directory_offset = _zip_footer(stream, facts['bytes'])
        try:
            with zipfile.ZipFile(stream) as archive:
                entries, files, total, has_installer_config = _zip_entries(stream, archive, count, directory_offset)
                if layout_only:
                    # This is preflight, never installed-byte proof. Only direct
                    # disabled stages with no plugin anywhere may skip a save.
                    return not has_installer_config and not any(
                        name.casefold().endswith(('.esp', '.esm', '.esl')) for name in files)
                hashes = {}
                for name, info in files.items():
                    _check_cancelled(cancelled)
                    with archive.open(info) as member:
                        if has_installer_config:
                            # ZipExtFile validates the CRC as we read. There is
                            # no staged ZIP proof that needs a member digest.
                            for _ in _payload_chunks(member, info.file_size, cancelled):
                                pass
                        else:
                            hashes[name] = _read_digest(member, info.file_size, cancelled)
        except (zipfile.BadZipFile, struct.error, zlib.error, NotImplementedError, EOFError) as error:
            raise ValueError('Could not verify the source ZIP payload') from error
    # Only use the native fallback once the ZIP and every member's bytes
    # were readable and the source identity was verified on closing the pin.
    if has_installer_config:
        raise StagedPayloadUnsupportedLayout('A FOMOD layout needs manual review')
    return entries, hashes, total


def plugin_free_zip_layout(path, expected_identity, cancelled=None):
    # _install also pins or rehashes the complete source before handoff.
    # Verify identity and directory records here, without hashing it twice.
    return _zip_payload(path, expected_identity, cancelled, layout_only=True)


def _list_staged(root, cancelled):
    entries, files, directories = {}, {}, {root: _fingerprint(_directory_info(root))}
    todo = [root]
    total = 0
    native_metadata = None
    while todo:
        folder = todo.pop()
        _parents(folder)
        if directories[folder] != _fingerprint(_directory_info(folder)):
            raise ValueError('Staged directory changed during verification')
        with os.scandir(folder) as listing:
            for entry in listing:
                _check_cancelled(cancelled)
                path = Path(entry.path)
                relative = path.relative_to(root).as_posix()
                if any(part.casefold() == 'fomod' for part in _parts(relative)):
                    raise ValueError('A staged payload includes FOMOD installer metadata')
                info = entry.stat(follow_symlinks=False)
                if _linked(info):
                    raise ValueError('Links or reparse points cannot be verified in a staged payload')
                if stat.S_ISDIR(info.st_mode):
                    if relative.casefold() == _META:
                        raise ValueError('The staged MO2 metadata is not an ordinary file')
                    _remember_entry(entries, relative, True)
                    directories[path] = _fingerprint(_directory_info(path))
                    todo.append(path)
                else:
                    before = _fingerprint(_file_info(path))
                    if relative.casefold() == _META:
                        if native_metadata is not None:
                            raise ValueError('Staged payload contains ambiguous MO2 metadata')
                        native_metadata = (relative, before)
                        continue
                    _remember_entry(entries, relative, False)
                    total += before[2]
                    if total > _MAX_BYTES:
                        raise ValueError('Staged payload exceeds its verification limit')
                    files[relative] = before
    return entries, files, directories, total, native_metadata


@contextmanager
def _staged_stream(path, expected):
    parents = _parents(path)
    if _fingerprint(_file_info(path)) != expected:
        raise ValueError('Staged file changed before verification')
    fd = _read_handle(path)
    try:
        stream = os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise
    with stream:
        if _fingerprint(os.fstat(fd)) != expected or _parents(path) != parents:
            raise ValueError('Staged path changed before verification')
        signature = content_signature(fd)
        yield stream, signature
        if (content_signature(fd) != signature or _parents(path) != parents
                or _fingerprint(_file_info(path)) != expected):
            raise ValueError('Staged file changed during verification')


def _same_names(root, listed):
    # Every expected leaf is checked separately by handle. A names-only
    # enumeration also catches additions and case changes without rebuilding
    # the manifest or repeating path/attribute queries for every file.
    entries, _, directories, _, metadata = listed
    count = 0
    for folder, stamp in directories.items():
        if _fingerprint(_directory_info(folder)) != stamp:
            return False
        prefix = '' if folder == root else folder.relative_to(root).as_posix() + '/'
        with os.scandir(folder) as listing:
            for entry in listing:
                name = prefix + entry.name
                if (metadata is None or name != metadata[0]) and entries.get(name.casefold(), (None,))[0] != name:
                    return False
                count += 1
    return count == len(entries) + (metadata is not None)


def _confirm_staged_evidence(stage, evidence, cancelled=None, *, before_watch_sample=None, initial=False, held=None):
    root_state, listed = evidence.root_state, evidence.listed
    root, _, _ = root_state
    if _stage_root(stage) != root_state:
        raise StagedPayloadEvidenceChanged('Staged directory changed after it was hashed')
    if initial or evidence.watch is None:
        same = _list_staged(root, cancelled) == listed
    else:
        same = _same_names(root, listed)
    if not same:
        raise StagedPayloadEvidenceChanged('Staged payload changed after it was hashed')
    _, _, directories, _, _ = listed
    # A mapped rewrite can leave both Windows timestamps and the watcher
    # unchanged. Check every file's sequence and keep earlier files pinned
    # through the last check, including the final approval callback.
    with (ExitStack() if held is None else nullcontext(held)) as pins:
        for name, signature in evidence.signatures.items():
            _check_cancelled(cancelled)
            if path_change_signature(root / name, download=True, held=pins) != signature:
                raise StagedPayloadEvidenceChanged('Staged file changed after it was hashed')
        if (_stage_root(stage) != root_state
                or any(_fingerprint(_directory_info(path)) != info for path, info in directories.items())):
            raise StagedPayloadEvidenceChanged('Staged directory changed while its files were checked')
        if before_watch_sample is not None:
            before_watch_sample()
        if evidence.watch is not None:
            _require_quiet_watch(evidence.watch)
        if held is not None:
            # The caller runs lock and permission checks with the leaves pinned.
            # Sample the namespace again after them and before releasing any pin.
            # A refusal in those checks must keep its original error.
            def before_release(kind, error, traceback):
                if kind is None:
                    if evidence.watch is not None:
                        _require_quiet_watch(evidence.watch)
                    elif not _same_names(root, listed):
                        raise StagedPayloadEvidenceChanged('Staged directory changed before activation')

            held.push(before_release)


def _require_quiet_watch(watch):
    try:
        unchanged = watch.current()
    except OSError as error:
        raise StagedPayloadEvidenceChanged('Could not check the staged payload change monitor') from error
    if not unchanged:
        raise StagedPayloadEvidenceChanged('Staged payload changed during final evidence verification')


def _stage_payload(stage, cancelled, *, expected_identity=None):
    _check_cancelled(cancelled)
    root_state = _stage_root(stage)
    root, identity, _ = root_state
    # The source comparison may take a long time. Refuse a different
    # destination before walking or opening any of its contents.
    if expected_identity is not None and identity != expected_identity:
        raise StagedPayloadEvidenceChanged('Staged directory identity changed before verification')
    listed = _list_staged(root, cancelled)
    entries, files, _, total, native_metadata = listed
    watch = None
    if os.name == 'nt':
        try:
            # The first inventory can flush pending installer notifications.
            # Arm before reading any payload bytes and verify that inventory again.
            watch = _TreeWatch(root, changes=_STAGED_TREE_CHANGES)
        except OSError as error:
            raise StagedPayloadEvidenceChanged('Could not monitor the staged payload during verification') from error
    hashes, signatures = {}, {}
    evidence = _StagedEvidence(root_state, listed, signatures, watch, ExitStack())
    try:
        # Without a Windows change sequence, retain a read-only pin from
        # inside the original protected read until the operation ends.
        def remember(name, signature):
            if os.name == 'nt' and signature[-1] is None:
                if path_change_signature(root / name, download=True, held=evidence.pins) != signature:
                    raise StagedPayloadEvidenceChanged('Could not retain the staged file identity')
            signatures[name] = signature

        for name, info in files.items():
            _check_cancelled(cancelled)
            with _staged_stream(root / name, info) as (stream, signature):
                hashes[name] = _read_digest(stream, info[2], cancelled)
                remember(name, signature)
        if native_metadata is not None:
            _check_cancelled(cancelled)
            name, info = native_metadata
            with _staged_stream(root / name, info) as (_, signature):
                remember(name, signature)
        _confirm_staged_evidence(root, evidence, cancelled, initial=True)
        _check_cancelled(cancelled)
        return (entries, hashes, total, identity), evidence
    except BaseException:
        evidence.close()
        raise


def _proof(entries, hashes, total, identity):
    manifest = [[name, None if directory else hashes[name]] for name, directory in sorted(entries.values())]
    digest = hashlib.sha256(json.dumps(manifest, separators=(',', ':')).encode('ascii')).hexdigest()
    return {'payload_sha256': digest, 'file_count': len(hashes), 'bytes': total, 'stage_identity': identity}


def capture_staged_payload_with_evidence(archive, archive_identity, stage, cancelled=None, *,
                                         source_pinned=False, expected_stage_identity=None):
    """Return checkpoint proof and live evidence after comparing every ZIP member."""
    _check_cancelled(cancelled)
    source = _zip_payload(archive_path(str(archive)), archive_identity, cancelled, source_pinned=source_pinned)
    staged, evidence = _stage_payload(stage, cancelled, expected_identity=expected_stage_identity)
    if staged[:3] != source:
        evidence.close()
        # A remapped tree may be intentional, but it does not prove that the
        # direct ZIP installed correctly. Keep it staged for manual review.
        raise StagedPayloadMismatch(STAGED_PAYLOAD_MISMATCH)
    return _proof(*staged), evidence


def verify_staged_payload(stage, proof, cancelled=None):
    """Reconfirm staged bytes and return file evidence for result delivery."""
    if (not isinstance(proof, dict) or set(proof) != {'payload_sha256', 'file_count', 'bytes', 'stage_identity'}
            or not isinstance(proof['payload_sha256'], str) or not re.fullmatch('[a-f0-9]{64}', proof['payload_sha256'])
            or type(proof['file_count']) is not int or not 1 <= proof['file_count'] <= _MAX_ENTRIES
            or type(proof['bytes']) is not int or not 0 <= proof['bytes'] <= _MAX_BYTES
            or not isinstance(proof['stage_identity'], list) or len(proof['stage_identity']) != 2
            or not all(isinstance(part, str) and re.fullmatch('[0-9]{1,39}', part)
                       for part in proof['stage_identity'])):
        raise ValueError('Invalid staged payload proof')
    staged, evidence = _stage_payload(stage, cancelled, expected_identity=proof['stage_identity'])
    if _proof(*staged) != proof:
        evidence.close()
        raise ValueError('Staged payload differs from the verified checkpoint')
    return evidence


def confirm_staged_payload_current(stage, evidence, *, before_watch_sample=None, held=None):
    """Recheck delivered evidence without reopening the ZIP or reading payload bytes."""
    _confirm_staged_evidence(stage, evidence, before_watch_sample=before_watch_sample, held=held)
