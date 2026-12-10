"""Compare archived Skyrim SE profile lists with their pre-install snapshot."""

from collections import Counter

from .common import safe_existing_name
from .persistence import plugin_file_lines, saved_plugin_rows_match
from .planned_profile_state import expected_modlist, modlist_rows
from .plugin_identity import plugin_filename_key, windows_name_key


_CORE = frozenset({'skyrim.esm', 'update.esm', 'dawnguard.esm', 'hearthfires.esm', 'dragonborn.esm'})
_CC_PREFIX = 'creation club: '
_PLUGIN_SUFFIXES = ('.esp', '.esm', '.esl')


def _ordered(rows):
    priorities = [row['priority'] for row in rows]
    if any(type(priority) is not int or priority < 0 for priority in priorities) or len(set(priorities)) != len(rows):
        raise ValueError('Archived profile priorities are ambiguous')
    return sorted(rows, key=lambda row: row['priority'])


def _plugin_key(name):
    key = plugin_filename_key(safe_existing_name(name))
    if not key.endswith(_PLUGIN_SUFFIXES):
        raise ValueError('Archived plugin name is invalid')
    return key


def _primary_plugins(mods, order):
    # MO2 sets this internal name prefix on foreign rows only when the
    # unmanaged reference file is in the game's Creation Club catalogue.
    # Legacy snapshots omit the catalogue; use a unique archived stem only.
    # See modorganizer v2.5.2 modinfo.cpp and modinfoforeign.cpp.
    cc_stems = set()
    for row in mods:
        name = windows_name_key(row['name'])
        if row['foreign'] and name.startswith(_CC_PREFIX):
            cc_stems.add(name.removeprefix(_CC_PREFIX))
    stems = Counter(key[:-4] for key in order)
    return _CORE | {key for key in order if key[:-4] in cc_stems and stems[key[:-4]] == 1}


def validate_recovery_saved_profile(saved, before):
    """Require archived activation and ordering without consulting the live profile."""
    if any(b'\0' in raw for raw in saved.values()):
        raise ValueError('Archived profile lists contain a NUL')
    try:
        mods = before['mods']
        if any(type(row['foreign']) is not bool or type(row['overwrite']) is not bool for row in mods):
            raise ValueError('Archived mod identity is incomplete')
        mods = _ordered([row for row in mods if not row['overwrite']])
        expected = [(marker, windows_name_key(name)) for marker, name in expected_modlist(mods)]
        actual = [(marker, windows_name_key(name)) for marker, name in modlist_rows(saved['modlist.txt'])]
        if not actual or actual != expected:
            raise ValueError('Archived mod order or activation differs from the snapshot')

        plugins = _ordered(before['plugins'])
        order = [_plugin_key(row['name']) for row in plugins]
        states = {key: row['active'] for key, row in zip(order, plugins)}
        if not order or len(order) != len(states) or any(type(active) is not bool for active in states.values()):
            raise ValueError('Archived plugin identity is ambiguous')
        primary = _primary_plugins(mods, order)

        order_keys = [_plugin_key(name) for name in plugin_file_lines(saved['loadorder.txt'])]
        saved_rows = plugin_file_lines(saved['plugins.txt'])
        saved_keys = [_plugin_key(line.removeprefix('*')) for line in saved_rows]
        saved_active = {key: line.startswith('*') for key, line in zip(saved_keys, saved_rows)}
        if (len(order_keys) != len(set(order_keys)) or len(saved_keys) != len(saved_active)
                or saved_keys != [key for key in order_keys if key in saved_active]):
            raise ValueError('Archived plugin lists disagree')

        # Native MO2 can retain previously visible plugins after a provider is
        # disabled. Accept only the same unstarred entry in both saved lists.
        unavailable = set(order_keys) - states.keys()
        if unavailable & primary or any(saved_active.get(key) is not False for key in unavailable):
            raise ValueError('Archived plugin lists have an unverified unavailable row')
        if any(key in primary and not active and key not in saved_active for key, active in states.items()):
            raise ValueError('An omitted primary disagrees with the snapshot activation')
        matches, _ = saved_plugin_rows_match([key for key in order_keys if key not in unavailable],
                                             [line for key, line in zip(saved_keys, saved_rows) if key not in unavailable],
                                             order, states, primary)
        if not matches:
            raise ValueError('Archived plugin order or activation differs from the snapshot')
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError('Archived profile metadata is incomplete') from error
