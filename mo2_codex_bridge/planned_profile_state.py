"""Bounded saved-profile observations for planned mod changes."""
from pathlib import Path

from .common import atomic_write, digest, safe_existing_name
from .persistence import plugin_file_lines, require_known_activations, saved_plugin_rows_match
from .plugin_identity import plugin_filename_key, windows_name_key
from .profile_usage import MAX_TOTAL_BYTES, _read_saved, _safe_stat

PROFILE_FILES = ('modlist.txt', 'plugins.txt', 'loadorder.txt')


def read_profile_files(folder, names=PROFILE_FILES, budget=None, *, file_limit=None):
    folder = Path(folder)
    if not folder.is_absolute():
        raise ValueError('An absolute profile path is required')
    _safe_stat(folder, directory=True)
    if budget is None:
        budget = [MAX_TOTAL_BYTES]
    try:
        return {name: _read_saved(folder / name, budget, file_limit=file_limit) for name in names}
    except OSError as error:
        raise ValueError('Could not read the expected saved profile files: ' + str(error)) from error


def profile_file_hashes(files):
    return {name: digest(data) for name, data in files.items()}


def keep_profile_files(backup, files, *, file_limit=None):
    for name, data in files.items():
        atomic_write(backup / name, data)
        if _read_saved(backup / name, [max(MAX_TOTAL_BYTES, file_limit or 0)], file_limit=file_limit) != data:
            raise RuntimeError('Recovery copy could not be verified: ' + name)


def modlist_rows(data):
    rows, seen = [], set()
    for line in data.decode('utf-8-sig').split('\n'):
        line = line.strip(' \t\r\v\f')
        if not line or line.startswith('#'):
            continue
        if line[0] not in '+-*' or not line[1:] or line[1:] != line[1:].strip():
            raise ValueError('Unsupported saved modlist entry')
        name = line[1:]
        key = windows_name_key(name)
        if key in seen or any(ord(char) < 32 for char in name):
            raise ValueError('Ambiguous saved modlist entry')
        seen.add(key)
        rows.append((line[0], name))
    return rows


def expected_modlist(mods):
    # The native writer saves highest priority first and uses the translated
    # display name for foreign rows only.
    return [('*' if mod['foreign'] else '+' if mod['active'] else '-',
             mod['display_name'] if mod['foreign'] else mod['name'])
            for mod in reversed(mods)]



def check_saved_plugins(organizer, files, plugins, *, allow_inactive_unavailable=False):
    require_known_activations(plugins)
    game = organizer.managedGame()
    if game.gameShortName().casefold() != 'skyrimse':
        raise ValueError('Planned mod changes support verified Skyrim SE profile lists only')
    primary = set(map(plugin_filename_key, game.primaryPlugins()))
    expected = [plugin_filename_key(row['name']) for row in plugins]
    states = {plugin_filename_key(row['name']): row['active'] for row in plugins}
    if len(states) != len(expected):
        raise ValueError('Live plugin names are ambiguous')
    loadorder = plugin_file_lines(files['loadorder.txt'])
    saved = plugin_file_lines(files['plugins.txt'])
    if allow_inactive_unavailable:
        # MO2 2.5.2 writes a deactivated mod's plugins as unstarred before
        # removing those rows from its visible list. Both saved lists must
        # agree on these rows before excluding them from the comparison.
        order_keys = list(map(plugin_filename_key, loadorder))
        unavailable = set(order_keys) - states.keys()
        if unavailable:
            saved_keys = [plugin_filename_key(row.removeprefix('*')) for row in saved]
            saved_by_key = dict(zip(saved_keys, saved))
            if (len(order_keys) != len(set(order_keys)) or len(saved_keys) != len(saved_by_key)
                    or unavailable & primary
                    or saved_keys != [key for key in order_keys if key in saved_by_key]):
                raise ValueError('Saved plugin lists disagree on unavailable plugin rows')
            for name in loadorder:
                key = plugin_filename_key(name)
                if key not in unavailable:
                    continue
                if saved_by_key.get(key, '').startswith('*') or key not in saved_by_key:
                    raise ValueError('Unavailable plugin is not explicitly inactive in both lists: ' + name)
                if not safe_existing_name(name).lower().endswith(('.esp', '.esm', '.esl')):
                    raise ValueError('Unexpected saved plugin row: ' + name)
            loadorder = [name for name, key in zip(loadorder, order_keys) if key not in unavailable]
            saved = [row for row, key in zip(saved, saved_keys) if key not in unavailable]
    matches, reason = saved_plugin_rows_match(loadorder, saved, expected, states, primary)
    if not matches:
        raise ValueError('Saved plugin state differs from the current MO2 profile: ' + reason)
