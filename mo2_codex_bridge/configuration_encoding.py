"""Profile-local configuration evidence and lossless text conversion."""
import io
import json
import os
import re
from itertools import islice
from pathlib import Path

from .common import contained_path, digest, relative_path_parts
from .nexus_archive import _fingerprint, _read_handle
from .profile_usage import _read_saved, _safe_stat, saved_profile_flags

_BOMS = {'utf-8': b'\xef\xbb\xbf', 'utf-16-le': b'\xff\xfe', 'utf-16-be': b'\xfe\xff'}
_ENCODINGS = {'utf-8', 'utf-8-sig', 'utf-16', 'utf-16-le', 'utf-16-be', 'cp1252'}
_FILE_LIMIT = 1024 * 1024
_FRAGMENT_LIMIT = 16 * 1024
_SSE_INIS = {'skyrim.ini', 'skyrimprefs.ini', 'skyrimcustom.ini'}


def is_skyrim_se(name):
    return isinstance(name, str) and name.isascii() and name.lower() == 'skyrimse'


_INVALID_INIS = 'Missing, ambiguous or unsupported Skyrim SE game INI declarations'


def _declared_inis(organizer):
    try:
        return declared_inis(organizer.managedGame())
    except (AttributeError, RuntimeError, TypeError):
        raise ValueError(_INVALID_INIS) from None


def declared_inis(game):
    # MO2 2.5.2 Profile::localSettingsEnabled uses QFileInfo::fileName.
    # Only use a declaration as metadata. Never open its original path.
    try:
        if not is_skyrim_se(game.gameShortName()):
            raise ValueError('Profile game INIs are supported for Skyrim SE only')
        names = game.iniFiles()
    except (AttributeError, RuntimeError, TypeError):
        raise ValueError(_INVALID_INIS) from None
    if not isinstance(names, (list, tuple)) or len(names) != len(_SSE_INIS):
        raise ValueError(_INVALID_INIS)
    declared = {}
    for name in names:
        if not isinstance(name, str):
            raise ValueError(_INVALID_INIS)
        relative = re.sub(r'^[A-Za-z]:[\\/]', '', name)
        leaf = relative_path_parts(relative, existing=True)[-1]
        if not leaf.isascii() or leaf.lower() not in _SSE_INIS or leaf.lower() in declared:
            raise ValueError(_INVALID_INIS)
        declared[leaf.lower()] = leaf
    return declared


def _local_settings_enabled(data):
    return saved_profile_flags(data).get('localsettings') is True


def profile_configuration_path(organizer, filename):
    """Resolve a saved local INI without calling MO2's repair-capable getters."""
    if not isinstance(filename, str) or not filename.isascii() or filename.lower() not in _SSE_INIS:
        raise ValueError('Use a profile-local Skyrim SE game INI filename')
    declared = _declared_inis(organizer)
    root = Path(organizer.profilePath())
    if not root.is_absolute() or '..' in root.parts:
        raise ValueError('An absolute profile path is required for local game INIs')
    try:
        data = _read_saved(root / 'settings.ini', [_FILE_LIMIT], file_limit=_FILE_LIMIT)
        enabled = _local_settings_enabled(data)
    except (OSError, ValueError):
        enabled = False
    if not enabled:
        raise ValueError('Cannot confirm saved profile-specific game settings. Check LocalSettings in MO2. '
                         'Global INIs are never used.')
    for key, leaf in declared.items():
        try:
            info = _safe_stat(root / leaf)
        except FileNotFoundError:
            if key == filename.lower():
                # A known absence is a valid read and inverse recovery state.
                continue
            raise ValueError('Missing profile game INI ' + leaf + '. Check the profile in MO2.') from None
        if info.st_nlink != 1:
            raise ValueError('Linked profile game INIs are not supported')
    return contained_path(root, declared[filename.lower()], text_only=True)


def newline_info(text):
    counts = {'crlf': text.count('\r\n')}
    remaining = text.replace('\r\n', '')
    counts.update(lf=remaining.count('\n'), cr=remaining.count('\r'))
    present = [name for name, count in counts.items() if count]
    return {'newline': present[0] if len(present) == 1 else 'mixed' if present else 'none',
            'newline_counts': counts}


def decode_configuration(data):
    if not isinstance(data, bytes):
        raise TypeError('Configuration input must be bytes')
    if data.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')):
        raise ValueError('UTF-32 configuration is unsupported; refusing an ambiguous conversion')
    codec, bom = None, False
    for candidate, prefix in _BOMS.items():
        if data.startswith(prefix):
            codec, bom = candidate, True
            text = data[len(prefix):].decode(codec)
            break
    else:
        try:
            text, codec = data.decode('utf-8'), 'utf-8'
        except UnicodeError:
            text, codec = data.decode('cp1252'), 'cp1252'
    if '\x00' in text:
        raise ValueError('Configuration contains nulls or an unsupported unmarked text encoding')
    # The returned fixed-endian codec plus BOM flag disambiguates UTF-16 BE.
    # UTF-8-sig remains a supported explicit input, but new reads are precise.
    return {'text': text, 'encoding': codec, 'bom': bom, **newline_info(text)}


def _line_view(result, params, start, count):
    # Universal newline recognition without translation. str.splitlines would
    # also split on characters such as U+2028 inside a JSON string.
    text = result.pop('text')
    total = sum(result.get('newline_counts', {}).values())
    if text and not text.endswith(('\r', '\n')):
        total += 1
    lines = []
    budget = _FRAGMENT_LIMIT
    if start <= total:
        with io.StringIO(text, newline='') as stream:
            for line in islice(stream, start - 1, start - 1 + count):
                # Bound the escaped string, including delimiters within the file.
                if len(line) > budget:
                    break
                budget -= len(json.dumps(line)) - 2
                if budget < 0:
                    break
                lines.append(line)
    remaining = max(0, total - (start - 1) - len(lines))
    result.update(fragment=''.join(lines), start_line=start, returned_lines=len(lines),
                  total_lines=total, remaining=remaining, partial=len(lines) != total,
                  guidance='Use full read_config before editing. Never use a fragment as replacement text.')
    if remaining and lines:
        target = {key: params[key] for key in ('path', 'scope', 'line_count') if key in params}
        if params.get('scope', 'mod') == 'mod':
            target['mod'] = params['mod']
        result['next_read_only_check'] = {
            'action': 'read_config', 'params': {**target, 'start_line': start + len(lines),
                                               'expected_sha256': result['sha256']}}
    elif remaining:
        result.update(oversized_line=start, guidance='Line exceeds 16 KiB escaped. Omit start_line and '
                      'line_count for full read_config with this expected_sha256.')
    return result


def read_configuration(resolve_path, params):
    """Validate the window before querying MO2. Hash and decode the entire file."""
    focused = 'start_line' in params or 'line_count' in params
    start, count = params.get('start_line', 1), params.get('line_count', 50)
    if type(start) is not int or not 1 <= start <= _FILE_LIMIT:
        raise ValueError('start_line must be a positive integer up to 1048576')
    if type(count) is not int or not 1 <= count <= 200:
        raise ValueError('line_count must be an integer from 1 through 200')
    expected = params.get('expected_sha256')
    if 'expected_sha256' in params and (not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected)):
        raise ValueError('Use the full lowercase expected_sha256 from read_config')
    if focused and params.keys() - {'path', 'scope', 'mod', 'start_line', 'line_count', 'expected_sha256'}:
        raise ValueError('Use path, scope, mod, start_line, line_count and optional expected_sha256')
    path = resolve_path(params)
    result = _read_file(path, params, focused, start, count, expected)
    if params.get('scope') == 'profile' and resolve_path(params) != path:
        raise ValueError('Active profile changed during configuration read')
    return result


def _read_file(path, params, focused, start, count, expected):
    try:
        info = path.stat()
    except FileNotFoundError:
        if expected is not None:
            raise ValueError('Configuration changed or disappeared. Discard old fragments and read again.')
        result = {'path': str(path), 'exists': False, 'sha256': None, 'text': ''}
        return _line_view(result, params, start, count) if focused else result
    if info.st_size > _FILE_LIMIT:
        raise ValueError('Configuration file exceeds the 1 MiB limit')
    # Deny concurrent writers on Windows until the requested view is complete.
    # Keep the original open mode for unqualified mod/overwrite full reads.
    guarded = focused or expected is not None or params.get('scope') == 'profile'
    opener = (lambda name, flags: _read_handle(path)) if guarded else None
    with open(path, 'rb', opener=opener) as stream:
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError('Configuration changed during read')
        sha = digest(data)
        if expected is not None and sha != expected:
            raise ValueError('Configuration changed. Discard old fragments and read again.')
        result = {'path': str(path), 'exists': True, 'sha256': sha, **decode_configuration(data)}
        if focused:
            _line_view(result, params, start, count)
        if guarded and not (_fingerprint(info) == _fingerprint(os.fstat(stream.fileno()))
                            == _fingerprint(path.stat())):
            raise ValueError('Configuration changed during read')
        return result


def encode_configuration(old, text, params):
    if not isinstance(text, str) or '\x00' in text:
        raise ValueError('Text must be a string without null characters')
    existing = decode_configuration(old) if old is not None else None
    explicit = params.get('encoding') if 'encoding' in params else None
    if 'encoding' in params and (not isinstance(explicit, str) or explicit not in _ENCODINGS):
        raise ValueError('Unsupported text encoding')
    if explicit is None:
        codec = existing['encoding'] if existing else 'utf-8'
        bom = existing['bom'] if existing else False
    elif explicit == 'utf-8-sig':
        codec, bom = 'utf-8', True
    elif explicit == 'utf-16':
        codec = existing['encoding'] if existing and existing['encoding'].startswith('utf-16-') else 'utf-16-le'
        bom = True
    else:
        codec = explicit
        bom = existing['bom'] if existing and existing['encoding'] == codec else False
    if 'bom' in params:
        if type(params['bom']) is not bool:
            raise ValueError('BOM must be a boolean')
        if params['bom'] is False and explicit == 'utf-8-sig':
            raise ValueError('The explicit signature encoding requires a BOM; use a fixed codec to remove it')
        bom = params['bom']
    if codec in {'utf-16-le', 'utf-16-be'} and not bom:
        raise ValueError('UTF-16 configuration requires a BOM. Set bom=true or choose another encoding.')
    if bom and codec not in _BOMS:
        raise ValueError('This text encoding has no supported byte order mark')
    newline = params.get('newline', 'preserve')
    if newline not in {'preserve', 'lf', 'crlf', 'cr'}:
        raise ValueError('Newline must be preserve, lf, crlf or cr')
    if newline == 'preserve':
        newline = existing['newline'] if existing else 'none'
    if newline in {'lf', 'crlf', 'cr'}:
        normalized = text.replace('\r\n', '\n').replace('\r', '\n')
        text = normalized.replace('\n', {'lf':'\n', 'crlf':'\r\n', 'cr':'\r'}[newline])
    # Mixed/absent existing newlines are left exactly as supplied; no line-by-line
    # guessing or newline translation occurs in binary output.
    encoded = text.encode(codec)
    result = (_BOMS[codec] if bom else b'') + encoded
    return result, {'encoding': codec, 'bom': bom, **newline_info(text)}
