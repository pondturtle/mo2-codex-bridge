"""Case-insensitive file and directory name identity for Windows."""
import os
from functools import lru_cache

if os.name == 'nt':
    import ctypes

    _upcase = ctypes.WinDLL('ntdll.dll').RtlUpcaseUnicodeChar
    _upcase.argtypes = [ctypes.c_wchar]
    _upcase.restype = ctypes.c_wchar
else:
    def _upcase(value):
        # Portable offline fixtures have no Windows casing table.
        upper = value.upper()
        return upper if len(upper) == 1 else value


@lru_cache(maxsize=2048)
def _ordinal_case(character):
    # Windows compares UTF-16 code units with a one-to-one uppercase table.
    # Keep supplementary characters intact and keep the ASCII keys lowercase.
    if character.isascii():
        return character.lower()
    upper = _upcase(character) if ord(character) <= 0xffff else character
    return upper.lower() if upper.isascii() else upper


def windows_name_key(name):
    """Keep distinct Windows names such as Straße and Strasse separate."""
    if name.isascii():
        return name.lower()
    return ''.join(map(_ordinal_case, name))


plugin_filename_key = windows_name_key
