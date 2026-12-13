"""Lossless text-format detection and deliberate configuration conversion."""
import io
import json
import os
import re
from itertools import islice

from .common import digest
from .nexus_archive import _fingerprint, _read_handle

_BOMS = {'utf-8': b'\xef\xbb\xbf', 'utf-16-le': b'\xff\xfe', 'utf-16-be': b'\xfe\xff'}
_ENCODINGS = {'utf-8', 'utf-8-sig', 'utf-16', 'utf-16-le', 'utf-16-be', 'cp1252'}
_FILE_LIMIT = 1024 * 1024
_FRAGMENT_LIMIT = 16 * 1024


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


def read_configuration(path, params):
    """Always hash and decode the entire file, even for one line."""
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
    # Keep the original open mode for unqualified full reads.
    guarded = focused or expected is not None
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
