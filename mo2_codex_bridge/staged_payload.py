"""Verify a disabled staged tree against a plain ZIP without extracting it."""

from contextlib import contextmanager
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
from .nexus_archive import _ARCHIVE_CHUNK, _file_info, _fingerprint, _handle_signature, _linked, _read_handle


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


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise RuntimeError('Staged payload verification was cancelled')


def _read_digest(stream, size, cancelled):
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        _check_cancelled(cancelled)
        chunk = stream.read(min(_ARCHIVE_CHUNK, remaining))
        if not chunk:
            raise ValueError('Payload size changed during verification')
        remaining -= len(chunk)
        digest.update(chunk)
    if stream.read(1):
        raise ValueError('Payload exceeds its recorded size')
    return digest.hexdigest()


def _directory_info(path):
    info = path.lstat()
    if _linked(info) or not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise ValueError('A staged path is not a verifiable ordinary directory')
    return info


def _stage_root(stage):
    path = Path(stage)
    if not path.is_absolute() or '..' in path.parts or '\0' in str(path):
        raise ValueError('The staged directory must have an absolute local path')
    if os.name == 'nt' and (not re.fullmatch(r'[A-Za-z]:\\', path.anchor)
                            or any(':' in part for part in path.parts[1:])):
        raise ValueError('The staged directory must be on a local drive')
    parents = _parents(path)
    info = _directory_info(path)
    return path, [str(info.st_dev), str(info.st_ino)], parents


def staged_directory_identity(path):
    """Identify a directory and reject linked or unverifiable ancestors."""
    return _stage_root(path)[1]


def _parts(relative):
    parts = relative.split('/')
    if len(parts) > _MAX_DEPTH or any(not part or part in {'.', '..'} or part.endswith((' ', '.'))
                                     for part in parts):
        raise ValueError('Unsafe path in staged payload')
    for part in parts:
        _validate_existing_component(part)
    if len(relative.encode('utf-16-le')) // 2 > _MAX_RELATIVE_UNITS:
        raise ValueError('Staged payload path exceeds its verification limit')
    if any(part.casefold() == 'fomod' for part in parts):
        raise ValueError('A FOMOD layout needs manual review')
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


def _zip_entries(stream, archive, count, directory_offset):
    members = archive.infolist()
    if len(members) != count or archive.start_dir != directory_offset:
        raise ValueError('The source ZIP has conflicting directory records')
    entries, files, declared = {}, {}, set()
    total = 0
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
        if not directory:
            total += info.file_size
            if total > _MAX_BYTES:
                raise ValueError('ZIP unpacked payload exceeds its verification limit')
            files[name] = info
    if not files:
        raise ValueError('The source archive has no verifiable payload files')
    return entries, files, total


def _zip_payload(path, expected_identity, cancelled):
    if path.suffix.casefold() != '.zip':
        raise ValueError('Only direct-layout ZIP payloads can be verified')
    with _pinned_archive(path) as (stream, facts):
        if facts != {key: value for key, value in expected_identity.items() if key != 'sha256'}:
            raise ValueError('Source archive identity changed before staged verification')
        if facts['bytes'] > _MAX_BYTES:
            raise ValueError('Source ZIP exceeds its verification limit')
        if _read_digest(stream, facts['bytes'], cancelled) != expected_identity.get('sha256'):
            raise ValueError('Source archive bytes changed before staged verification')
        count, directory_offset = _zip_footer(stream, facts['bytes'])
        try:
            with zipfile.ZipFile(stream) as archive:
                entries, files, total = _zip_entries(stream, archive, count, directory_offset)
                hashes = {}
                for name, info in files.items():
                    _check_cancelled(cancelled)
                    with archive.open(info) as member:
                        hashes[name] = _read_digest(member, info.file_size, cancelled)
        except (zipfile.BadZipFile, struct.error, zlib.error, NotImplementedError, EOFError) as error:
            raise ValueError('Could not verify the source ZIP payload') from error
        return entries, hashes, total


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
                _parts(relative)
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
        signature = _handle_signature(stream)
        yield stream, signature
        if (_handle_signature(stream) != signature or _parents(path) != parents
                or _fingerprint(_file_info(path)) != expected):
            raise ValueError('Staged file changed during verification')


def _stage_payload(stage, cancelled):
    _check_cancelled(cancelled)
    root, identity, parents = _stage_root(stage)
    listed = _list_staged(root, cancelled)
    entries, files, _, total, _ = listed
    hashes, signatures = {}, {}
    for name, info in files.items():
        _check_cancelled(cancelled)
        with _staged_stream(root / name, info) as (stream, signature):
            hashes[name] = _read_digest(stream, info[2], cancelled)
            signatures[name] = signature
    if _list_staged(root, cancelled) != listed or _stage_root(root) != (root, identity, parents):
        raise ValueError('Staged payload changed during verification')
    # Catch a same-size, same-mtime edit after an earlier file was hashed.
    for name, info in files.items():
        _check_cancelled(cancelled)
        with _staged_stream(root / name, info) as (_, signature):
            if signature != signatures[name]:
                raise ValueError('Staged file changed after it was hashed')
    if _stage_root(root) != (root, identity, parents):
        raise ValueError('Staged root changed during verification')
    return entries, hashes, total, identity


def _proof(entries, hashes, total, identity):
    manifest = [[name, None if directory else hashes[name]] for name, directory in sorted(entries.values())]
    digest = hashlib.sha256(json.dumps(manifest, separators=(',', ':')).encode('ascii')).hexdigest()
    return {'payload_sha256': digest, 'file_count': len(hashes), 'bytes': total, 'stage_identity': identity}


def capture_staged_payload(archive, archive_identity, stage, cancelled=None):
    """Return a JSON proof only after exact source-to-stage comparison."""
    _check_cancelled(cancelled)
    source = _zip_payload(archive_path(str(archive)), archive_identity, cancelled)
    staged = _stage_payload(stage, cancelled)
    if staged[:3] != source:
        raise ValueError('Staged files do not match the direct ZIP payload')
    return _proof(*staged)


def verify_staged_payload(stage, proof, cancelled=None):
    """Reconfirm the same staged directory and bytes without opening the ZIP."""
    if (not isinstance(proof, dict) or set(proof) != {'payload_sha256', 'file_count', 'bytes', 'stage_identity'}
            or not isinstance(proof['payload_sha256'], str) or not re.fullmatch('[a-f0-9]{64}', proof['payload_sha256'])
            or type(proof['file_count']) is not int or not 1 <= proof['file_count'] <= _MAX_ENTRIES
            or type(proof['bytes']) is not int or not 0 <= proof['bytes'] <= _MAX_BYTES
            or not isinstance(proof['stage_identity'], list) or len(proof['stage_identity']) != 2
            or not all(isinstance(part, str) and re.fullmatch('[0-9]{1,39}', part)
                       for part in proof['stage_identity'])):
        raise ValueError('Invalid staged payload proof')
    if staged_directory_identity(stage) != proof['stage_identity']:
        raise ValueError('Staged directory identity changed after verification')
    if _proof(*_stage_payload(stage, cancelled)) != proof:
        raise ValueError('Staged payload differs from the verified checkpoint')
