"""Verify an MO2 2.5.2 Nexus download without installing or modifying it."""
from contextlib import contextmanager, ExitStack
import hashlib
import os
from pathlib import Path
import re
import stat
import unicodedata

from .conflict_scan import _TreeWatch
from .nexus_file_identity import (
    download_signature, file_handle_signature, open_windows_file, path_change_signature, pinned_path_change_signature,
    supports_archive_hash_reuse,
    windows_files as _windows_files,
)


INSTALLABLE_ARCHIVE_EXTENSIONS = frozenset({".zip", ".7z", ".rar", ".omod", ".fomod"})
_UNFINISHED = ".unfinished"
_META = ".meta"
_ARCHIVE_SUFFIXES = tuple(INSTALLABLE_ARCHIVE_EXTENSIONS)
# DownloadManager::refreshList recognizes every .unfinished suffix,
# even "unknown.unfinished" and a leading-dot stem.
_INVENTORY_SUFFIXES = (*_ARCHIVE_SUFFIXES, ".001", _UNFINISHED, _META)
_MAX_DIRECTORY_ENTRIES = 8192
_MAX_META_BYTES = 1024 * 1024
_MAX_SCAN_META_BYTES = 64 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 128 * 1024 ** 3
_ARCHIVE_CHUNK = 1024 * 1024
_MAX_BLOCKERS = 8
_REPARSE_POINT = 0x400
_DOWNLOAD_NAME_CHANGES = 0x001 | 0x002
# Names, attributes, size, last write, creation and security can affect evidence.
_DOWNLOAD_CHANGES = _DOWNLOAD_NAME_CHANGES | 0x004 | 0x008 | 0x010 | 0x040 | 0x100
_FIELDS = {"gamename", "modid", "fileid", "repository", "paused", "removed"}
_WINDOWS_DEVICE = re.compile(r"(?i)^(?:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])$")


def _plain_filename(name):
    return (name == name.strip() and 0 < len(name) <= 255 and not name.endswith(".")
            and not _WINDOWS_DEVICE.fullmatch(name.split(".", 1)[0].rstrip(" "))
            and not any(c in '<>:"/\\|?*' or ord(c) < 32 or ord(c) == 127 for c in name))


def _lexical(path):
    return os.path.normcase(os.path.normpath(str(path)))


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _root(downloads_root):
    path = Path(downloads_root)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("The MO2 download directory must be an absolute local path")
    if os.name == "nt" and not re.fullmatch(r"[A-Za-z]:\\", path.anchor):
        raise ValueError("The MO2 download directory must be on a local drive")
    if os.name == "nt" and _windows_files().GetDriveTypeW(path.anchor) != 3:  # DRIVE_FIXED
        raise ValueError("The MO2 download directory must be on a fixed local drive")
    for parent in reversed((path, *path.parents)):
        info = parent.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("The MO2 download directory has a linked or unsafe path component")
    if not info.st_ino:
        raise ValueError("The MO2 download directory does not expose a stable identity")
    return path, [str(info.st_dev), str(info.st_ino)]


def _file_info(path):
    info = path.lstat()
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise ValueError("Linked or nonregular download files are not read")
    return info


def _fingerprint(info):
    signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)
    # Windows handle/path ctime semantics can differ on supported Pythons.
    return signature if os.name == "nt" else (*signature, info.st_ctime_ns)


class DownloadDirectoryLimit(ValueError):
    def __init__(self):
        super().__init__(f'The MO2 download directory exceeds the verification entry limit '
                         f'({_MAX_DIRECTORY_ENTRIES} entries before filtering). '
                         'Check Downloads in MO2. Do not infer absence or queue another copy.')

    def report(self):
        return {'status': 'unverified', 'reason': 'downloads_directory_limit',
                'coverage': 'incomplete', 'entries_seen_at_least': _MAX_DIRECTORY_ENTRIES + 1,
                'entry_limit': _MAX_DIRECTORY_ENTRIES, 'message': str(self)}


class _VerificationCancelled(RuntimeError):
    pass


class NexusArchiveBlocker(ValueError):
    """An exact absence check stopped on identifiable local entries."""

    def __init__(self, message, entries):
        super().__init__(message)
        self.blockers_truncated = len(entries) > _MAX_BLOCKERS
        self.blockers = []
        for name, reason in entries[:_MAX_BLOCKERS]:
            if _plain_filename(name) and not any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
                                                 for char in name):
                self.blockers.append({"name": name, "reason": reason})
            else:
                self.blockers.append({"reason": "unsafe_filename"})


class IncompleteDownloadIdentity(NexusArchiveBlocker):
    """A competing payload has metadata whose contents cannot be ruled out."""

    def report(self):
        return {"status": "unverified", "reason": "download_identity_unverified",
                "coverage": "incomplete", "message": str(self), "blockers": self.blockers,
                "blockers_truncated": self.blockers_truncated}


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled():
        raise _VerificationCancelled


def _read_handle(path, *, share_write=False):
    if os.name != "nt":
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    # Archive verification refuses writers. Log tails explicitly allow appends.
    return open_windows_file(path, access=0x80000000, sharing=1 | (2 if share_write else 0))

@contextmanager
def _stable_read(path, limit):
    before = _file_info(path)
    if not 0 < before.st_size <= limit:
        raise ValueError("Download file is empty or exceeds its verification limit")
    signature = _fingerprint(before)
    fd = _read_handle(path)
    try:
        # Newer Python versions may otherwise allocate 128 KiB per pinned
        # stream. Hashing already reads in full-sized chunks.
        stream = os.fdopen(fd, "rb", buffering=8192)
    except BaseException:
        os.close(fd)
        raise
    with stream:
        if _fingerprint(os.fstat(fd)) != signature:
            raise ValueError("Download file changed before it could be read")
        yield stream, before.st_size
        if (_fingerprint(os.fstat(fd)) != signature
                or _fingerprint(_file_info(path)) != signature):
            raise ValueError("Download file changed while being read")


def _handle_signature(stream):
    return file_handle_signature(stream.fileno())


def _download_signature(stream):
    return download_signature(stream.fileno(), _handle_signature(stream))


def _directory_signature(root, identity):
    if _root(root)[1] != identity:
        raise ValueError("The MO2 download directory changed during archive verification")
    info = root.lstat()
    if _linked(info) or not stat.S_ISDIR(info.st_mode) or [str(info.st_dev), str(info.st_ino)] != identity:
        raise ValueError("The MO2 download directory changed during archive verification")
    return [*identity, str(info.st_mtime_ns), str(info.st_ctime_ns)]


def _metadata_bytes(stream, size, budget):
    if budget[0] < size:
        raise RuntimeError("Download metadata scan exceeds its read budget")
    raw = stream.read(size + 1)
    budget[0] -= len(raw)
    if len(raw) != size:
        raise ValueError("Download metadata changed while being read")
    return raw


def _metadata_proof(stream, raw):
    # A same-size in-place rewrite can retain both Windows timestamps.
    return {"file": _download_signature(stream), "sha256": hashlib.sha256(raw).hexdigest()}


def _read_meta(path, budget, proof=None):
    with _stable_read(path, _MAX_META_BYTES) as (stream, size):
        raw = _metadata_bytes(stream, size, budget)
        evidence = _metadata_proof(stream, raw) if proof is not None else None
    values = _metadata(raw)
    if proof is not None:
        proof[path.name.casefold()] = evidence
    return values


def _metadata(raw):
    # QSettings IniFormat stores the root keys in [General]. The identity
    # fields are canonical ASCII values. Ignore URLs and arbitrary QVariant
    # payloads rather than interpreting them as part of the receipt.
    inside = False
    seen_general = False
    values = {}
    # QSettings separates physical lines at CR/LF only. Unicode separators
    # inside a description cannot introduce another section or identity key.
    for line in raw.decode("utf-8-sig").replace("\r", "\n").split("\n"):
        line = line.strip(" \t")
        if line.startswith("["):
            inside = line == "[General]"
            if not inside and line[1:].partition("]")[0].strip().casefold() == "general":
                raise ValueError("Ambiguous General section in download metadata")
            if inside and seen_general:
                raise ValueError("Duplicate General section in download metadata")
            seen_general = seen_general or inside
        elif inside and not line.startswith(("#", ";")):
            key, sep, value = line.partition("=")
            field = key.strip().casefold()
            if sep and field in _FIELDS:
                if field in values:
                    raise ValueError("Duplicate identity field in download metadata")
                value = value.strip(" \t")
                if len(value) >= 2 and value[0] == value[-1] == '"':
                    value = value[1:-1]
                # Only simple scalars are needed here. An INI escape, list,
                # inline comment or ambiguous quote cannot prove a nonmatch.
                if any(c in value for c in ('"', '\\', ';', ',', '@', '\0')):
                    raise ValueError("Ambiguous download identity field")
                values[field] = value
    return values


def _selector(target):
    game, short = target["game"], target["game_short"]
    mod_id, file_id = target["mod_id"], target["file_id"]
    if (not isinstance(game, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", game)
            or not isinstance(short, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", short)
            or any(type(n) is not int or not 1 <= n <= 2147483647 for n in (mod_id, file_id))):
        raise ValueError("An exact MO2 Nexus game, mod ID and file ID are required")
    size = target.get("size_bytes")
    if size is not None and (type(size) is not int or not 0 < size <= _MAX_ARCHIVE_BYTES):
        raise ValueError("Invalid expected Nexus archive byte count")
    return {game, short.casefold()}, str(mod_id), str(file_id)


def _nexus_identity(values):
    """Project a potential key once per row. Only canonical fields can prove a match."""
    repository = values.get("repository", "")
    if repository and repository.casefold() != "nexus":
        return None
    game = values.get("gamename", "")
    mod = values.get("modid", "")
    file = values.get("fileid", "")
    # MO2 2.5.2 DownloadInfo::createFromMeta defaults a missing repository
    # to Nexus and reads IDs as integers. Never promote these looser aliases
    # into positive attribution. Compare against canonical decimal text to
    # avoid unbounded integer conversion or a second general INI parser.
    ids = mod.strip().removeprefix("+").lstrip("0"), file.strip().removeprefix("+").lstrip("0")
    return game, ids, repository == "Nexus" and ids == (mod, file)


def _matches(values, selector):
    games, mod, file = selector
    identity = _nexus_identity(values)
    if identity is None:
        return False
    game, ids, canonical = identity
    return canonical and game.casefold() in games and ids == (mod, file)


def _has_identity(identity):
    """A complete different identity can rule out a rival, never authorize a path."""
    if identity is None:  # explicit other repository
        return True
    game, ids, _ = identity
    return (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", game) is not None
            and all(re.fullmatch(r"[1-9][0-9]{0,9}", value) and int(value) <= 2147483647
                    for value in ids))


def _download_name(name):
    return name.casefold().removesuffix(_META).removesuffix(_UNFINISHED)


def _download_files(path, cancelled=None, *, discovery=None):
    files = {}
    other = []
    have_meta = False
    with os.scandir(path) as entries:
        for count, entry in enumerate(entries, start=1):
            _check_cancelled(cancelled)
            if count > _MAX_DIRECTORY_ENTRIES:
                raise DownloadDirectoryLimit()
            name = entry.name
            folded = name.casefold()
            # Only discovery (including the empty fragment) may narrow the
            # index. Transfer identity needs all rivals and their sidecars.
            if discovery is not None:
                if discovery not in folded or not folded.endswith(_ARCHIVE_SUFFIXES):
                    continue
            elif not folded.endswith(_INVENTORY_SUFFIXES):
                other.append(name)
                continue
            if folded in files:
                raise ValueError("The download directory contains ambiguous case-equivalent names")
            files[folded] = name
            if not have_meta and folded.endswith(_META):
                have_meta = True
    # Installer-specific extensions still compete for identity. Pair them in
    # either enumeration order without opening unrelated files or allowing
    # unsupported formats through the installer.
    if not have_meta:
        return files
    for name in other:
        folded = name.casefold()
        if folded + _META in files or folded + _UNFINISHED + _META in files:
            if folded in files:
                raise ValueError("The download directory contains ambiguous case-equivalent names")
            files[folded] = name
    return files


def download_rows(folder, fragment, cancelled):
    """Bounded filename discovery. No archive reads or Nexus identity claims."""
    from .nexus_file_identity import pin_directory

    def stop():
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError('Downloads listing cancelled')

    stop()
    root, identity = _root(folder)
    with pin_directory(root):
        stamp = _directory_signature(root, identity)
        try:
            files = _download_files(root, stop, discovery=fragment)
        except DownloadDirectoryLimit:
            return None, [], 0
        # The cursor covers exactly the sorted names and metadata returned by
        # this query. Include identity and write time to catch replacements.
        fingerprint = hashlib.sha256(repr(stamp).encode())
        rows = []
        skipped = 0
        for key in sorted(files):
            stop()
            name = files[key]
            if not _plain_filename(name):
                skipped += 1
                continue
            try:
                info = (root / name).lstat()
            except OSError:
                skipped += 1
                continue
            if _linked(info):
                skipped += 1
            elif stat.S_ISDIR(info.st_mode):
                continue
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
                skipped += 1
            else:
                rows.append((name, info.st_size))
                fingerprint.update(repr((name, _fingerprint(info))).encode())
        stop()
        if stamp != _directory_signature(root, identity):
            raise ValueError('Downloads changed during inspection')
        return fingerprint.hexdigest(), rows, skipped


def _expected_archive_name(name):
    if name is None:
        return None
    if (not isinstance(name, str) or not _plain_filename(name)
            or Path(name).suffix.casefold() not in INSTALLABLE_ARCHIVE_EXTENSIONS):
        raise ValueError("The exact Nexus archive filename is unsafe or unsupported")
    return name.casefold()


def _expected_alias(alias, expected):
    # MO2 can add a numeric prefix when the original filename already exists.
    number, _, tail = alias.partition("_")
    return expected is not None and (alias == expected or
                                     (tail == expected and number.isascii() and number.isdecimal()))


def _sidecar_key(name):
    return name if name.endswith(_META) else name + _META


def _sidecar_blockers(files, keys, reason):
    return [(files.get(key.removesuffix(_META), files.get(key, key)), reason) for key in sorted(keys)]


def _paired(key, files):
    alias = key[:-len(_META)].removesuffix(_UNFINISHED)
    return alias in files or alias + _UNFINISHED in files


def _empty_sidecar(path):
    try:
        return _file_info(path).st_size == 0
    except (OSError, ValueError):
        return False


def _scan(path, selector, **options):
    files, groups = _scan_targets(path, [selector], **options)
    return files, groups[0]


def _scan_targets(path, selectors, *, cancelled=None, previous_names=None, expected=None,
                  expected_only=False, proof=None, blockers=None, partial_flags=None):
    files = _download_files(path, cancelled)
    groups = [{} for _ in selectors]
    if selectors == [None]:
        return files, groups
    # A validated batch contains distinct (mod, file) pairs for one game.
    by_id = {(mod, file): i for i, (_, mod, file) in enumerate(selectors)}
    required = set()
    if previous_names is not None:
        for name in files:
            alias = _download_name(name)
            relevant = _expected_alias(alias, expected)
            if relevant or (not expected_only and alias not in previous_names):
                required.add(_sidecar_key(name))
    unclassified = required.copy()
    unreadable = set()
    uncertain = []
    rivals = [[] for _ in selectors]
    budget = [_MAX_SCAN_META_BYTES]
    for name_key, name in files.items():
        _check_cancelled(cancelled)
        if not name_key.endswith(_META):
            continue
        archive_key = _download_name(name)
        if proof is not None:
            proof[name_key] = None
        try:
            if not _plain_filename(name):
                raise ValueError("Unsafe MO2 download metadata name")
            values = (_read_meta(path / name, budget) if proof is None
                      else _read_meta(path / name, budget, proof))
        except (OSError, ValueError):
            # A stable exclusion is not a negative match. A readable empty
            # sidecar has no identity bytes. Never open an unsafe name.
            if (_paired(name_key, files) and len(uncertain) <= _MAX_BLOCKERS
                    and (not _plain_filename(name) or not _empty_sidecar(path / name))):
                uncertain.append((name, "unverified_metadata"))
            if name_key in required:
                unreadable.add(name_key)
            continue
        identity = _nexus_identity(values)
        if name_key in required:
            if not _has_identity(identity):
                unreadable.add(name_key)
            else:
                unclassified.discard(name_key)
        if identity is None:
            continue
        game, ids, canonical = identity
        index = by_id.get(ids)
        if index is None or (game and game.casefold() not in selectors[index][0]):
            continue
        if not canonical or not game:
            if len(rivals[index]) <= _MAX_BLOCKERS:
                rivals[index].append((name, "ambiguous_identity"))
            continue
        rows = groups[index]
        if partial_flags is not None and name_key.endswith(_UNFINISHED + _META):
            # Only a single matching row can use this observation. Do not
            # retain arbitrary sidecar values, even in a private worker result.
            flags = {"true": True, "false": False}
            partial_flags.update(key=archive_key, paused=flags.get(values.get("paused")),
                                 removed=flags.get(values.get("removed")))
        ready = (Path(archive_key).suffix in INSTALLABLE_ARCHIVE_EXTENSIONS
                 and name_key == archive_key + _META and archive_key in files
                 and archive_key + _UNFINISHED not in files
                 and values.get("paused") == "false" and values.get("removed") == "false")
        if ready or archive_key not in rows:
            # MO2 can leave the old .unfinished.meta after renaming its
            # payload. A finished sidecar plus no unfinished payload wins.
            rows[archive_key] = (files.get(archive_key, name[:-len(_META)]), ready)
    if uncertain:
        raise IncompleteDownloadIdentity(
            "Download metadata could not be identified safely. Inspect MO2 Downloads for unreadable, "
            "unusually named or oversized .meta files (1 MiB limit). Resolve them and recheck before "
            "using an archive or starting another download.", uncertain)
    for index, blocked in enumerate(rivals):
        if blocked:
            error = IncompleteDownloadIdentity(
                "Possible duplicate in MO2 Downloads. Check ambiguous Nexus metadata "
                "before using the archive or starting another download.", blocked)
            if len(selectors) == 1:
                raise error
            groups[index] = error
    if unclassified:
        error = NexusArchiveBlocker(
            "Relevant MO2 download metadata could not be identified safely" if unreadable else
            "A newer or expected download has no readable identifying metadata",
            _sidecar_blockers(files, unreadable, "unverified_metadata")
            + _sidecar_blockers(files, unclassified - unreadable, "missing_metadata"))
        if blockers is None:
            raise error
        # A tracked read can report progress despite unrelated gaps. Only its
        # optional proof of absence requires complete new/expected identities.
        blockers.append(error)
    return files, groups


def _metadata_matches(root, files, proof, *, cancelled=None, verified_sidecars=()):
    """Recheck the whole inventory without reparsing metadata or opening payloads."""
    sidecars = {key for key in files if key.endswith(_META)}
    if sidecars != set(proof):
        return False
    budget = [_MAX_SCAN_META_BYTES]
    for key in sorted(sidecars):
        _check_cancelled(cancelled)
        actual = None
        name = files[key]
        # A previously empty sidecar can grow beyond the read limit, or
        # an ignored orphan can acquire a payload before admission.
        if (proof[key] is None and _paired(key, files)
                and (not _plain_filename(name) or not _empty_sidecar(root / name))):
            return False
        # Only a fully verified read with a second, pinned GUI handoff can
        # reuse unrelated sidecar bytes. Require the exact Windows file ID,
        # change time and USN under a fresh writer-denying handle. Continue
        # reading every selected sidecar, all unjournaled files and all
        # admission, absence, partial and standalone verification evidence.
        if (os.name == "nt" and verified_sidecars and key not in verified_sidecars
                and proof[key] is not None and _plain_filename(name)):
            signature = proof[key]["file"]
            if len(signature) == 7 and signature[-1] is not None:
                if pinned_path_change_signature(root / name, download=True) != signature:
                    return False
                continue
        if _plain_filename(name):
            try:
                with _stable_read(root / name, _MAX_META_BYTES) as (stream, size):
                    actual = _metadata_proof(stream, _metadata_bytes(stream, size, budget))
            except (OSError, ValueError):
                actual = None
        if actual != proof[key]:
            return False
    return True


def capture_archive_baseline(downloads_root, target=None, *, cancelled=None):
    """Capture existing aliases and exact-file rows before queueing or clicking."""
    _check_cancelled(cancelled)
    root, identity = _root(downloads_root)
    files, rows = _scan(root, _selector(target) if target is not None else None, cancelled=cancelled)
    if _root(root)[1] != identity:
        raise ValueError("The MO2 download directory changed during baseline capture")
    return _baseline(root, identity, files, rows)


def _baseline(root, identity, files, rows):
    # An existing archive or either sidecar reserves the base name. Neither
    # adding an exact metadata file to an old archive nor finishing a
    # pre-request partial should make it a new, attributable result.
    return {
        "root": str(root), "root_identity": identity,
        "names": sorted({_download_name(name) for name in files}),
        "existing": [{"name": name, "state": "complete" if ready else "incomplete"}
                     for name, ready in rows.values()],
    }


def _result(status, message):
    return {"status": status, "message": message}


def _matching_root(downloads_root, baseline):
    root, identity = _root(downloads_root)
    if (_lexical(root) != _lexical(baseline["root"]) or identity != baseline["root_identity"]
            or not isinstance(baseline["names"], list) or len(baseline["names"]) > _MAX_DIRECTORY_ENTRIES
            or any(not isinstance(name, str) for name in baseline["names"])):
        raise ValueError("The MO2 download directory no longer matches this request")
    return root, identity


def _classification_proof(files, sidecars, directory):
    return {"directory": directory, "files": files, "sidecars": sidecars}


def _excluded_sidecar(path):
    info = path.lstat()
    if (_linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not 0 < info.st_size <= _MAX_META_BYTES):
        return (*_fingerprint(info), info.st_mode, getattr(info, "st_file_attributes", 0))
    return None


@contextmanager
def _watch_handoff(root, handoff):
    # A final proof exists only for this delivery attempt. Keep the Windows
    # watch in that transient proof when it succeeds, never in a cached or
    # durable download observation.
    if handoff is None or os.name != 'nt':
        yield None
        return
    watch = _TreeWatch(root, changes=_DOWNLOAD_CHANGES)
    try:
        yield watch
    except BaseException:
        if handoff.get('_watch') is watch:
            handoff.pop('_watch')
        watch.close()
        raise
    else:
        if handoff.get('_watch') is not watch:
            watch.close()


class _DeliveryPins(ExitStack):
    """Only for the short-lived handoff on Windows leaves without USN evidence."""
    def __del__(self):
        self.close()


def _pin_unjournaled(root, signatures, sidecars, held, cancelled):
    # Verified payloads are already pinned from the worker's second hash.
    # Extend their pin and compare each sidecar's bytes under its own pin.
    # Do this only on the worker, never from the owner-thread check.
    budget = [_MAX_SCAN_META_BYTES]
    for name, signature in signatures.items():
        if signature[-1] is not None:
            continue
        _check_cancelled(cancelled)
        path = root / name
        if pinned_path_change_signature(path, download=True, held=held) != signature:
            return False
        if name.casefold().endswith(_META):
            with _stable_read(path, _MAX_META_BYTES) as (stream, size):
                if _metadata_proof(stream, _metadata_bytes(stream, size, budget)) != sidecars[name.casefold()]:
                    return False
    return True


def _finish_inventory_check(root, identity, directory, files, *, cancelled=None, handoff=None,
                            sidecars=None, archive=None, partial=None, watch=None, archives=()):
    _check_cancelled(cancelled)
    if _directory_signature(root, identity) != directory or _download_files(root, cancelled) != files:
        return False
    if handoff is not None:
        signatures, excluded = {}, {}
        for key, proof in sidecars.items():
            name = files[key]
            # A name the parser always excludes cannot become a candidate
            # without changing the inventory. An ordinary unreadable file
            # can only be excluded when its file attributes prove why.
            if not _plain_filename(name):
                continue
            if proof is None:
                stamp = _excluded_sidecar(root / name)
                if stamp is None or (_paired(key, files) and stamp[2] != 0):
                    return False
                excluded[name] = stamp
            else:
                signatures[name] = proof["file"]
        if archive is not None:
            name, signature = archive
            signatures[name] = signature
        signatures.update(archives)
        with _DeliveryPins() as pins:
            if (os.name == 'nt' and any(sig[-1] is None for sig in signatures.values())):
                if not _pin_unjournaled(root, signatures, sidecars, pins, cancelled):
                    return False
                handoff["_pins"] = pins.pop_all()
        if watch is not None and not watch.current():
            handoff.pop("_pins", None)
            return False
        handoff.update(directory=directory, files=files, signatures=signatures, excluded=excluded, partial=partial)
        if watch is not None:
            handoff['_watch'] = watch
    return True


def _classification_matches(root, identity, proof, *, cancelled=None, handoff=None):
    _check_cancelled(cancelled)
    with _watch_handoff(root, handoff) as watch:
        before = _directory_signature(root, identity)
        files = _download_files(root, cancelled)
        return (before == proof["directory"] and files == proof["files"]
                and _metadata_matches(root, files, proof["sidecars"], cancelled=cancelled)
                and _finish_inventory_check(root, identity, before, files, cancelled=cancelled,
                                            handoff=handoff, sidecars=proof["sidecars"], watch=watch))


def current_nexus_start_root(downloads_root, baseline):
    """Check the exact Downloads root without opening any archive or sidecar."""
    try:
        _matching_root(downloads_root, baseline)
        return True
    except (KeyError, OSError, TypeError, ValueError):
        return False


def release_nexus_pins(witnesses):
    """Release fallback pins even when a pending handoff was abandoned."""
    for _, _, handoff in witnesses:
        pins = handoff.pop("_pins", None)
        if pins is not None:
            pins.close()


def current_nexus_handoffs(witnesses, *, read_only=False, raise_on_limit=False, retain_pins=False):
    """Check every witness under the same change observation window."""
    current = False
    prepared = []
    try:
        watches = {}
        prior_watches = []
        with ExitStack() as held:
            for downloads_root, baseline, handoff in witnesses:
                root, identity = _matching_root(downloads_root, baseline)
                prepared.append((root, identity, handoff))
                prior = handoff.get('_watch')
                if prior is not None:
                    if not prior.current():
                        return False
                    prior_watches.append(prior)
                elif os.name == 'nt' and root not in watches:
                    watch = _TreeWatch(root, changes=_DOWNLOAD_CHANGES)
                    held.callback(watch.close)
                    watches[root] = watch
            # The target and predecessor normally use one Downloads directory.
            # Sample shared leaves once, while all roots remain watched.
            sampled = {}
            current = (all(_current_nexus_handoff(*witness, sampled=sampled, read_only=read_only, held=held)
                           for witness in prepared)
                       and all(watch.current() for watch in prior_watches)
                       and all(watch.current() for watch in watches.values()))
            return current
    except (KeyError, OSError, TypeError, ValueError) as error:
        if raise_on_limit and isinstance(error, DownloadDirectoryLimit):
            raise
        return False
    finally:
        if not current or not retain_pins:
            release_nexus_pins(prepared)


def current_nexus_handoff(downloads_root, baseline, handoff, *, read_only=False, raise_on_limit=False):
    """Check the worker's file observations at handoff without reading contents."""
    return current_nexus_handoffs(((downloads_root, baseline, handoff),), read_only=read_only,
                                  raise_on_limit=raise_on_limit)


def _current_nexus_handoff(root, identity, handoff, *, sampled, read_only, held):
    directory = handoff["directory"]
    if _directory_signature(root, identity) != directory:
        return False
    for name, signature in handoff["signatures"].items():
        if signature[-1] is None and "_pins" not in handoff:
            return False
        path = root / name
        if path not in sampled:
            # Keep sampled leaves pinned until the whole group has passed:
            # directory notifications can miss a late memory-mapped edit.
            sampled[path] = (pinned_path_change_signature(path, download=True, held=held) if read_only
                             else path_change_signature(path, deny_writers=True, download=True, held=held))
        if sampled[path] != signature:
            return False
    if any(_excluded_sidecar(root / name) != stamp for name, stamp in handoff["excluded"].items()):
        return False
    partial = handoff["partial"]
    if partial is not None:
        name, known_identity, minimum, limit = partial
        info = _file_info(root / name)
        if (info.st_dev, info.st_ino) != known_identity or not minimum <= info.st_size <= limit:
            return False
    observation = handoff.get("_partial_sample")
    if observation is not None:
        # A status sample is informational only. Sample the latest size
        # under the same metadata and inventory checks, without opening it.
        try:
            info = _file_info(root / observation["name"])
            observation["stamp"] = _fingerprint(info)
        except (OSError, ValueError):
            observation["stamp"] = None
    return _finish_inventory_check(root, identity, directory, handoff["files"])


def capture_retry_baseline(downloads_root, target, previous_baseline, *, expected_name=None, cancelled=None):
    """Exclude only an exact leftover temporary sidecar from a fresh attempt's baseline."""
    _check_cancelled(cancelled)
    root, identity = _matching_root(downloads_root, previous_baseline)
    selector = _selector(target)
    previous_names = set(previous_baseline["names"])
    expected = _expected_archive_name(expected_name)
    before = _directory_signature(root, identity)
    sidecars = {}
    files, rows = _scan(root, selector, previous_names=previous_names, expected=expected, proof=sidecars,
                        cancelled=cancelled)
    return _retry_baseline(root, identity, selector, previous_names, expected, before, files, rows,
                           sidecars, cancelled)


def _retry_baseline(root, identity, selector, previous_names, expected, before, files, rows,
                    sidecars, cancelled):
    """Use one classification, then independently check the complete sidecar and inventory proof."""
    names = {_download_name(name) for name in files}
    if len(rows) > 1:
        raise ValueError("Multiple downloads have the requested Nexus file identity")
    if rows:
        key = next(iter(rows))
        orphan_key = key + _UNFINISHED + _META
        if (Path(key).suffix not in INSTALLABLE_ARCHIVE_EXTENSIONS or key in previous_names or orphan_key not in files
                or any(candidate in files for candidate in (key, key + _UNFINISHED, key + _META))):
            raise ValueError("The exact Nexus download still has an archive, partial file, or unsafe metadata in MO2")
        orphan_proof = {}
        values = _read_meta(root / files[orphan_key], [_MAX_META_BYTES], orphan_proof)
        if (orphan_proof[orphan_key] != sidecars[orphan_key]
                or not _matches(values, selector) or values.get("removed") != "false"
                or values.get("paused") not in ("true", "false")):
            raise ValueError("The leftover MO2 download metadata could not be confirmed")
        names.remove(key)
    aliases = [(name, "expected_filename") for key, name in sorted(files.items())
               if _download_name(key) in names and _expected_alias(_download_name(key), expected)]
    if aliases:
        raise NexusArchiveBlocker("The expected Nexus filename is already present in MO2 Downloads", aliases)
    proof = _classification_proof(files, sidecars, before)
    if not _classification_matches(root, identity, proof, cancelled=cancelled):
        raise ValueError("The download directory changed during retry verification")
    proof.update(selector=[sorted(selector[0]), *selector[1:]], expected=expected,
                 previous_names=sorted(previous_names))
    return {"root": str(root), "root_identity": identity, "names": sorted(names), "existing": [],
            "_directory_proof": before, "_classification_proof": proof}


def revalidate_retry_baseline(downloads_root, target, previous_baseline, absence, *, expected_name=None,
                              cancelled=None, handoff=None, raise_on_limit=False):
    """Check that a worker's canceled-transfer absence evidence still holds."""
    try:
        if handoff is not None:
            handoff.clear()
        root, identity = _matching_root(downloads_root, previous_baseline)
        selector = _selector(target)
        proof = absence["_classification_proof"]
        return (absence["root_identity"] == identity and _lexical(absence["root"]) == _lexical(root)
                and proof["selector"] == [sorted(selector[0]), *selector[1:]]
                and proof["previous_names"] == sorted(set(previous_baseline["names"]))
                and proof["expected"] == _expected_archive_name(expected_name)
                and _classification_matches(root, identity, proof, cancelled=cancelled, handoff=handoff))
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        if raise_on_limit and isinstance(error, DownloadDirectoryLimit):
            raise
        return False


def inspect_nexus_submission(downloads_root, target, *, expected_name=None, cancelled=None):
    """Collect a baseline and private evidence in one worker scan."""
    _check_cancelled(cancelled)
    root, identity = _root(downloads_root)
    selector = _selector(target)
    expected = _expected_archive_name(expected_name)
    before = _directory_signature(root, identity)
    sidecars = {}
    files, rows = _scan(root, selector, cancelled=cancelled, proof=sidecars)
    if _directory_signature(root, identity) != before:
        raise ValueError("The download directory changed during preflight")
    baseline = _baseline(root, identity, files, rows)
    proof = _classification_proof(files, sidecars, before)
    proof.update(selector=selector, expected=expected, root_identity=identity,
                 existing=baseline["existing"])
    return baseline, proof


def revalidate_nexus_start_baseline(downloads_root, target, baseline, evidence, *, expected_name=None,
                                    cancelled=None, handoff=None):
    """Confirm both existing-file and absence handoff paths without reparsing sidecars."""
    try:
        if handoff is not None:
            handoff.clear()
        if evidence["existing"] != baseline["existing"]:
            return False
        if not evidence["existing"]:
            return revalidate_nexus_submission(downloads_root, target, baseline, expected_name=expected_name,
                                               evidence=evidence, cancelled=cancelled, handoff=handoff)
        root, identity = _matching_root(downloads_root, baseline)
        return (evidence["selector"] == _selector(target) and evidence["root_identity"] == identity
                and evidence["expected"] == _expected_archive_name(expected_name)
                and _classification_matches(root, identity, evidence, cancelled=cancelled, handoff=handoff))
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


def capture_nexus_submission(downloads_root, target, baseline, *, expected_name=None, cancelled=None):
    """Capture the absence of an exact download before an initial native request."""
    try:
        _check_cancelled(cancelled)
        root, identity = _matching_root(downloads_root, baseline)
        selector = _selector(target)
        expected = _expected_archive_name(expected_name)
        before = _directory_signature(root, identity)
        proof = {}
        files, rows = _scan(root, selector, proof=proof, cancelled=cancelled)
        if (rows or any(_expected_alias(_download_name(name), expected) for name in files)
                or _directory_signature(root, identity) != before):
            return None
        return {"selector": selector, "expected": expected, "root_identity": identity, "sidecars": proof}
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None


def revalidate_nexus_submission(downloads_root, target, baseline, *, expected_name=None, evidence=None,
                                cancelled=None, handoff=None):
    """Verify a preflight absence proof again before handing off to MO2."""
    if handoff is not None:
        handoff.clear()
    if evidence is None:
        evidence = capture_nexus_submission(downloads_root, target, baseline, expected_name=expected_name,
                                            cancelled=cancelled)
        if evidence is None:
            return False
    try:
        root, identity = _matching_root(downloads_root, baseline)
        expected = _expected_archive_name(expected_name)
        _check_cancelled(cancelled)
        if (evidence["selector"] != _selector(target) or evidence["expected"] != expected
                or evidence["root_identity"] != identity):
            return False
        with _watch_handoff(root, handoff) as watch:
            before = _directory_signature(root, identity)
            files = _download_files(root, cancelled)
            return (not any(_expected_alias(_download_name(name), expected) for name in files)
                    and _metadata_matches(root, files, evidence["sidecars"], cancelled=cancelled)
                    and _finish_inventory_check(root, identity, before, files, cancelled=cancelled,
                                                handoff=handoff, sidecars=evidence["sidecars"], watch=watch))
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


def _transfer_paths(root, files, key, ready):
    payload_key = key if ready else key + _UNFINISHED
    meta_key = payload_key + _META
    if (Path(key).suffix not in INSTALLABLE_ARCHIVE_EXTENSIONS or payload_key not in files or meta_key not in files
            or (not ready and (key in files or key + _META in files))
            or (ready and key + _UNFINISHED in files)
            or not _plain_filename(files[payload_key])):
        raise ValueError("The exact transfer payload and metadata are not paired")
    return root / files[payload_key], root / files[meta_key]


def _transfer_size(size, target, ready):
    expected = target.get("size_bytes")
    return 0 < size <= _MAX_ARCHIVE_BYTES and (
        expected is None or (size == expected if ready else size <= expected))


def capture_nexus_transfer_start(downloads_root, target, baseline, *, expected_name=None, cancelled=None):
    """Capture exact MO2 start evidence without opening either payload."""
    watch = None
    try:
        _check_cancelled(cancelled)
        selector = _selector(target)
        root, identity = _matching_root(downloads_root, baseline)
        # Windows directory times can match even when a name changes. Watch
        # names only here so the native transfer can keep growing its partial.
        if os.name == 'nt':
            watch = _TreeWatch(root, changes=_DOWNLOAD_NAME_CHANGES)
        before = _directory_signature(root, identity)
        previous = set(baseline["names"])
        expected = _expected_archive_name(expected_name)
        files, rows = _scan(root, selector, cancelled=cancelled, previous_names=previous,
                            expected=expected, expected_only=True)
        if len(rows) != 1:
            return None
        key, (_, ready) = next(iter(rows.items()))
        if key in previous:
            return None
        payload, meta = _transfer_paths(root, files, key, ready)
        first = _file_info(payload)
        if not _transfer_size(first.st_size, target, ready):
            return None

        # Read the sidecar briefly before and after looking for competing
        # evidence so MO2 can update its metadata while the scan runs.
        values = _read_meta(meta, [_MAX_META_BYTES])
        if (not _matches(values, selector)
                or values.get("paused") != "false" or values.get("removed") != "false"):
            return None
        proof = {}
        if _scan(root, selector, cancelled=cancelled, previous_names=previous, expected=expected,
                 expected_only=True, proof=proof) != (files, rows):
            return None
        if _read_meta(meta, [_MAX_META_BYTES]) != values or not _metadata_matches(root, files, proof, cancelled=cancelled):
            return None

        last = _file_info(payload)
        if ready:
            if _fingerprint(last) != _fingerprint(first):
                return None
        elif ((last.st_dev, last.st_ino) != (first.st_dev, first.st_ino)
              or first.st_size > last.st_size or not _transfer_size(last.st_size, target, False)):
            return None
        _check_cancelled(cancelled)
        if (not _finish_inventory_check(root, identity, before, files, cancelled=cancelled)
                or (watch is not None and not watch.current())):
            return None
        return {"archive_key": key, "ready": ready, "payload": _fingerprint(last), "sidecars": proof}
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None
    finally:
        if watch is not None:
            watch.close()


def revalidate_nexus_transfer_start(downloads_root, target, baseline, evidence, *, expected_name=None,
                                    cancelled=None, handoff=None):
    """Recheck the predecessor's live MO2 state without rehashing or reading payload bytes."""
    try:
        if handoff is not None:
            handoff.clear()
        _check_cancelled(cancelled)
        root, identity = _matching_root(downloads_root, baseline)
        selector = _selector(target)
        expected = _expected_archive_name(expected_name)
        before = _directory_signature(root, identity)
        files = _download_files(root, cancelled)
        key, ready = evidence["archive_key"], evidence["ready"]
        sidecars = evidence["sidecars"]
        if (key in baseline["names"]
                or any(_expected_alias(_download_name(name), expected) and
                       not sidecars.get(_sidecar_key(name)) for name in files)):
            return False
        payload, meta = _transfer_paths(root, files, key, ready)
        if not _metadata_matches(root, files, sidecars, cancelled=cancelled):
            return False
        proof = {}
        values = _read_meta(meta, [_MAX_META_BYTES], proof)
        if (proof[meta.name.casefold()] != sidecars[meta.name.casefold()]
                or not _matches(values, selector) or values.get("paused") != "false"
                or values.get("removed") != "false"):
            return False
        info = _file_info(payload)
        previous_payload = evidence["payload"]
        stable = (_fingerprint(info) == previous_payload if ready else
                  (info.st_dev, info.st_ino) == previous_payload[:2] and
                  info.st_size >= previous_payload[2])
        if not stable or not _transfer_size(info.st_size, target, ready):
            return False
        final_archive = partial = None
        if handoff is not None:
            if ready:
                signature = path_change_signature(payload, download=True)
                if tuple(signature[:5]) != tuple(map(str, _fingerprint(info)[:5])):
                    return False
                final_archive = (payload.name, signature)
            else:
                # MO2 may keep writing this exact partial while other files
                # are being checked. Permit growth within the known bound.
                partial = (payload.name, (info.st_dev, info.st_ino), info.st_size,
                           target.get("size_bytes") or _MAX_ARCHIVE_BYTES)
        return _finish_inventory_check(root, identity, before, files, cancelled=cancelled,
                                       handoff=handoff, sidecars=sidecars, archive=final_archive, partial=partial)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


def inspect_nexus_archive(downloads_root, target, baseline, *, cancelled=None, digests=None,
                          include_absence=False, expected_name=None):
    """Read the exact new final archive and return a stable local SHA-256."""
    try:
        return _inspect_archive(downloads_root, target, baseline, cancelled, digests,
                                include_absence=include_absence, expected_name=expected_name)
    except IncompleteDownloadIdentity as error:
        return error.report()
    except _VerificationCancelled:
        return _result("cancelled", "Archive verification was interrupted.")


def inspect_existing_nexus_archive(downloads_root, target, *, cancelled=None, digests=None,
                                   defer_warm_recheck=False):
    """Identify a completed local archive without attributing it to a bridge request.

    Only defer a warm sidecar recheck when delivery calls revalidate_existing_archive.
    """
    try:
        _check_cancelled(cancelled)
        root, identity = _root(downloads_root)
        # This scan is explicitly for existing files. It has no pre-request names
        # and never creates or updates a download reservation.
        baseline = {"root": str(root), "root_identity": identity, "names": []}
        result = _inspect_archive(root, target, baseline, cancelled, digests, verify_initial_scan=True,
                                  defer_warm_recheck=defer_warm_recheck)
        return baseline, result
    except (DownloadDirectoryLimit, IncompleteDownloadIdentity) as error:
        return None, error.report()
    except _VerificationCancelled:
        return None, _result("cancelled", "Archive verification was interrupted.")
    except (OSError, RuntimeError, ValueError):
        return None, _result("unverified", "MO2's Downloads directory could not be checked safely.")


def _batch_selectors(targets):
    if not isinstance(targets, (list, tuple)) or not 1 <= len(targets) <= 8:
        raise ValueError("Expected one to eight exact Nexus targets")
    selectors = [_selector(target) for target in targets]
    if (any(games != selectors[0][0] for games, _, _ in selectors)
            or len({(mod, file) for _, mod, file in selectors}) != len(selectors)):
        raise ValueError("Expected distinct Nexus targets for a single game")
    return selectors


def inspect_existing_nexus_archives(downloads_root, targets, *, cancelled=None, digests=None,
                                    defer_warm_recheck=False):
    """One bounded classification for an ordered set of local queries. No reservation or cross-call cache."""
    try:
        _check_cancelled(cancelled)
        selectors = _batch_selectors(targets)
        root, identity = _root(downloads_root)
        baseline = {"root": str(root), "root_identity": identity, "names": []}
        before = _directory_signature(root, identity)
        sidecars = {}
        files, groups = _scan_targets(root, selectors, cancelled=cancelled, proof=sidecars)
        classification = _classification_proof(files, sidecars, before)
        results, signatures = [], []
        check_all = False
        # An observation watch denies no writes. Release each payload pair
        # before hashing another, and independently check all identities
        # again before returning. Delivery acquires its own fresh watch.
        with _watch_handoff(root, {}) as watch:
            def observe(name, signature, check_sidecars):
                nonlocal check_all
                signatures.append((name, signature))
                check_all |= check_sidecars

            for target, selector, rows in zip(targets, selectors, groups):
                _check_cancelled(cancelled)
                if isinstance(rows, IncompleteDownloadIdentity):
                    results.append(rows.report())
                    continue
                result = _inspect_rows(root, identity, target, baseline, selector, classification, rows,
                                       cancelled=cancelled, digests=digests, verify_initial_scan=True,
                                       defer_warm_recheck=defer_warm_recheck, observe=observe)
                if result["status"] == "verified":
                    result["_proof"].update(files=files, target=dict(target))
                results.append(result)
            if ((check_all and not _metadata_matches(root, files, sidecars, cancelled=cancelled))
                    or not _finish_inventory_check(root, identity, before, files, cancelled=cancelled)
                    or any(pinned_path_change_signature(root / name, download=True) != signature
                           for name, signature in signatures)
                    or (watch is not None and not watch.current())):
                return None, _result("unverified", "Archive evidence changed during the check. Repeat the exact lookup.")
        _check_cancelled(cancelled)
        return baseline, results
    except (DownloadDirectoryLimit, IncompleteDownloadIdentity) as error:
        return None, error.report()
    except _VerificationCancelled:
        return None, _result("cancelled", "Archive verification was interrupted.")
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None, _result("unverified", "MO2's Downloads directory could not be checked safely.")


def revalidate_existing_archive(downloads_root, target, baseline, evidence, *, cancelled=None, handoff=None,
                                raise_on_limit=False):
    """Recheck a read-only archive observation before delivering it."""
    try:
        if handoff is not None:
            handoff.clear()
        _check_cancelled(cancelled)
        if evidence["status"] == "verified":
            return _revalidate_group(downloads_root, [target], baseline, [evidence], cancelled, handoff,
                                     single=True, read_only=True, raise_on_limit=raise_on_limit)
        root, identity = _matching_root(downloads_root, baseline)
        proof = evidence["_classification_proof"]
        if handoff is not None and "_partial_sample" in evidence:
            handoff["_partial_sample"] = evidence["_partial_sample"]
        return (proof["status"] == evidence["status"] and proof["target"] == target
                and _classification_matches(root, identity, proof, cancelled=cancelled, handoff=handoff))
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        if raise_on_limit and isinstance(error, DownloadDirectoryLimit):
            raise
        return False


def _hash_payload(stream, size, cancelled):
    digest = hashlib.sha256()
    hashed = 0
    while True:
        _check_cancelled(cancelled)
        chunk = stream.read(_ARCHIVE_CHUNK)
        if not chunk:
            break
        hashed += len(chunk)
        if hashed > size:
            raise ValueError("The matching archive grew while being hashed")
        digest.update(chunk)
    if hashed != size:
        raise ValueError("The matching archive shrank while being hashed")
    _check_cancelled(cancelled)
    return digest.hexdigest()


def _inspect_archive(downloads_root, target, baseline, cancelled, digests, *, verify_initial_scan=False,
                     defer_warm_recheck=False, include_absence=False, expected_name=None):
    _check_cancelled(cancelled)
    selector = _selector(target)
    root, identity = _matching_root(downloads_root, baseline)
    before = _directory_signature(root, identity)
    sidecars = {}
    expected = None
    if include_absence:
        try:
            expected = _expected_archive_name(expected_name)
        except ValueError:
            include_absence = False  # Still report ordinary progress, never infer absence.
    blockers = []
    previous = set(baseline["names"]) if include_absence else None
    partial_flags = {} if include_absence else None
    files, rows = _scan(root, selector, cancelled=cancelled, proof=sidecars,
                        previous_names=previous, expected=expected, blockers=blockers, partial_flags=partial_flags)
    result = _inspect_rows(root, identity, target, baseline, selector, _classification_proof(files, sidecars, before),
                           rows, cancelled=cancelled, digests=digests, verify_initial_scan=verify_initial_scan,
                           defer_warm_recheck=defer_warm_recheck)
    if partial_flags and not blockers and result["status"] == "incomplete":
        try:
            payload, meta = _transfer_paths(root, files, partial_flags.pop("key"), False)
            result["_partial_sample"] = dict(partial_flags, name=payload.name,
                                             meta=sidecars[meta.name.casefold()])
        except ValueError:
            pass  # An incomplete row does not necessarily have an exact partial pair.
    if include_absence and result["status"] in {"waiting", "metadata_only"}:
        try:
            if blockers:
                raise blockers[0]
            result["_absence"] = _retry_baseline(root, identity, selector, previous, expected,
                                                 before, files, rows, sidecars, cancelled)
        except NexusArchiveBlocker as error:
            result["_absence_blocker"] = {"blockers": error.blockers,
                                          "blockers_truncated": error.blockers_truncated}
        except (_VerificationCancelled, DownloadDirectoryLimit):
            raise
        except (OSError, ValueError, RuntimeError):
            pass  # An incomplete scan cannot establish absence.
    return result


def _inspect_rows(root, identity, target, baseline, selector, classification, rows, *,
                  cancelled, digests, verify_initial_scan, defer_warm_recheck, observe=None):
    files, sidecars, before = classification["files"], classification["sidecars"], classification["directory"]

    def classified(status, message):
        return {**_result(status, message), "_directory_proof": before,
                "_classification_proof": {**classification, "status": status, "target": dict(target)}}

    if not rows:
        if verify_initial_scan:
            return classified("not_found", "No local archive with matching readable MO2 Nexus metadata was found.")
        return classified("waiting", "No download with the requested Nexus file identity is visible yet.")
    if len(rows) != 1:
        return classified("ambiguous", "Multiple downloads have the requested Nexus file identity.")
    archive_key, (name, ready) = next(iter(rows.items()))
    if Path(archive_key).suffix not in INSTALLABLE_ARCHIVE_EXTENSIONS:
        return _result("unverified", "Matching MO2 metadata identifies a split or unsupported archive. "
                       "Inspect its files in Downloads before proceeding.")
    if archive_key in baseline["names"]:
        return _result("preexisting", "This download name was already present before the request.")
    if not ready:
        if archive_key not in files and archive_key + _UNFINISHED not in files:
            return classified("metadata_only", "MO2 has identifying metadata but no archive or partial file for this request.")
        return classified("incomplete", "MO2 has no ready archive for this Nexus file yet.")
    if not _plain_filename(name):
        return _result("unverified", "The matching download has an unsafe filename.")
    path = root / name
    meta = path.with_name(path.name + _META)
    _check_cancelled(cancelled)
    try:
        # Release metadata before a potentially long payload hash. Verify
        # the same bytes and inventory again before publishing the result.
        with _stable_read(path, _MAX_ARCHIVE_BYTES) as (stream, size):
            _check_cancelled(cancelled)
            with _stable_read(meta, _MAX_META_BYTES) as (meta_stream, meta_size):
                raw = meta_stream.read(meta_size + 1)
                metadata = _metadata_proof(meta_stream, raw)
            values = _metadata(raw)
            if (len(raw) != meta_size or not _matches(values, selector)
                    or values.get("paused") != "false" or values.get("removed") != "false"):
                raise ValueError("The matching download metadata changed")
            if target.get("size_bytes") not in (None, size):
                return _result("unverified", "The archive byte count differs from the Nexus file list.")
            signature = _download_signature(stream)

            hashed_payload = False

            def hash_pinned_file():
                nonlocal hashed_payload
                hashed_payload = True
                digest = _hash_payload(stream, size, cancelled)
                if _download_signature(stream) != signature:
                    raise ValueError("The archive changed while being hashed")
                return digest

            if digests is not None and signature[-1] is not None and supports_archive_hash_reuse(stream.fileno()):
                # The digest describes the pinned payload only. The sidecar
                # still needs fresh attribution and handoff validation below.
                key = (tuple(identity), _lexical(path), tuple(signature))
                digest = digests.resolve(key, hash_pinned_file, lambda: _check_cancelled(cancelled))
            else:
                digest = hash_pinned_file()

            if not verify_initial_scan:
                # A tracked transfer still takes a fresh classification.
                before = _directory_signature(root, identity)
                sidecars = {}
                files, seen = _scan(root, selector, cancelled=cancelled, proof=sidecars)
                if seen != rows:
                    raise ValueError("Download evidence changed during archive verification")
            # For a reused digest, find_archive independently rechecks
            # every sidecar in its delivery worker. Keep the
            # immediate full check when this worker hashed a payload,
            # or when the caller can use the result without delivery.
            check_sidecars = not defer_warm_recheck or hashed_payload
            if sidecars.get(meta.name.casefold()) != metadata:
                raise ValueError("The exact sidecar changed during verification")
            if observe is not None:
                observe(name, signature, check_sidecars)
            elif ((check_sidecars and not _metadata_matches(root, files, sidecars, cancelled=cancelled))
                  or not _finish_inventory_check(root, identity, before, files, cancelled=cancelled)
                  or _download_signature(stream) != signature):
                if verify_initial_scan:
                    return _result("unverified", "Archive evidence changed during the check. Repeat the exact lookup.")
                raise ValueError("Download evidence changed during archive verification")
            proof = {"directory": before, "archive": signature, "metadata": metadata, "sidecars": sidecars}
    except DownloadDirectoryLimit:
        raise
    except (OSError, ValueError):
        return _result("unverified", "The matching archive or metadata could not be read and verified safely.")
    _check_cancelled(cancelled)
    return {
        "status": "verified",
        "message": "Verified the completed MO2 Nexus archive.",
        "archive": {"name": name, "path": str(path), "bytes": size, "sha256": digest},
        "_proof": proof,
    }


def revalidate_verified_archive(downloads_root, target, baseline, evidence, *, cancelled=None, handoff=None,
                                raise_on_limit=False):
    """Repin worker-verified evidence before publication."""
    return _revalidate_group(downloads_root, [target], baseline, [evidence], cancelled, handoff,
                             single=True, read_only=False, raise_on_limit=raise_on_limit)


def revalidate_existing_archives(downloads_root, targets, baseline, results, *, cancelled=None, handoff=None,
                                 raise_on_limit=False):
    """Reject the entire delivery if any archive or shared classification has drifted."""
    return _revalidate_group(downloads_root, targets, baseline, results, cancelled, handoff,
                             single=False, read_only=True, raise_on_limit=raise_on_limit)


def _pin_verified_archive(held, root, target, selector, baseline, evidence, cancelled):
    candidate, proof = evidence["archive"], evidence["_proof"]
    name = candidate["name"]
    if (not _plain_filename(name) or Path(name).suffix.casefold() not in INSTALLABLE_ARCHIVE_EXTENSIONS
            or name.casefold() in baseline["names"] or not re.fullmatch(r"[a-f0-9]{64}", candidate["sha256"])
            or _lexical(root / name) != _lexical(candidate["path"])):
        raise ValueError("Invalid archive evidence")
    path = root / name
    meta = path.with_name(name + _META)
    stream, size = held.enter_context(_stable_read(path, _MAX_ARCHIVE_BYTES))
    signature = _download_signature(stream)
    if signature != proof["archive"]:
        raise ValueError("Archive evidence changed before delivery")
    if signature[-1] is None and _hash_payload(stream, size, cancelled) != candidate["sha256"]:
        raise ValueError("Archive bytes changed before delivery")
    with _stable_read(meta, _MAX_META_BYTES) as (meta_stream, meta_size):
        raw = meta_stream.read(meta_size + 1)
        metadata = _metadata_proof(meta_stream, raw)
    values = _metadata(raw)
    if (size != candidate["bytes"] or target.get("size_bytes") not in (None, size)
            or len(raw) != meta_size or not _matches(values, selector)
            or values.get("paused") != "false" or values.get("removed") != "false"
            or _download_signature(stream) != signature
            or metadata != proof["metadata"]
            or proof["sidecars"].get(meta.name.casefold()) != proof["metadata"]):
        raise ValueError("Archive evidence changed before delivery")
    return name


def _revalidate_group(downloads_root, targets, baseline, results, cancelled, handoff, *, single, read_only,
                      raise_on_limit):
    try:
        if handoff is not None:
            handoff.clear()
        _check_cancelled(cancelled)
        selectors = _batch_selectors(targets)
        if len(results) != len(selectors) or (not single and baseline["names"]):
            return False
        root, identity = _matching_root(downloads_root, baseline)
        with _watch_handoff(root, handoff) as watch, ExitStack() as held:
            before = _directory_signature(root, identity)
            files = _download_files(root, cancelled)
            sidecars = None
            archives = {}
            for target, selector, evidence in zip(targets, selectors, results):
                _check_cancelled(cancelled)
                status = evidence["status"]
                if status == "verified":
                    proof = evidence["_proof"]
                elif single or "archive" in evidence:
                    return False
                elif status == "unverified":
                    continue  # No archive or classification claim to publish.
                else:
                    proof = evidence["_classification_proof"]
                    if status != proof["status"]:
                        return False
                if before != proof["directory"] or (not single and (
                        target != proof["target"] or files != proof["files"])):
                    return False
                if sidecars is None:
                    sidecars = proof["sidecars"]
                elif proof["sidecars"] is not sidecars and proof["sidecars"] != sidecars:
                    return False
                if status == "verified":
                    if evidence["archive"]["name"] in archives:
                        return False
                    name = _pin_verified_archive(held, root, target, selector, baseline, evidence, cancelled)
                    archives[name] = proof["archive"]
            selected = ({name.casefold() + _META for name in archives}
                        if read_only and watch is not None and len(archives) == len(results) else ())
            if sidecars is None or not _metadata_matches(root, files, sidecars, cancelled=cancelled,
                                                         verified_sidecars=selected):
                return False
            for name in archives:
                try:
                    (root / (name + _UNFINISHED)).lstat()
                except FileNotFoundError:
                    pass
                else:
                    return False
            return _finish_inventory_check(root, identity, before, files, cancelled=cancelled,
                                           handoff=handoff, sidecars=sidecars, archives=archives, watch=watch)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        if raise_on_limit and isinstance(error, DownloadDirectoryLimit):
            raise
        return False
