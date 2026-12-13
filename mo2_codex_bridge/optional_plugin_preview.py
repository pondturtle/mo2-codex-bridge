"""Read the current MO2 evidence for one plugin before a possible toggle."""
from pathlib import Path

from .common import safe_existing_name
from .plugin_identity import plugin_filename_key, windows_name_key
from .profile_usage import (
    MAX_DEPENDENTS, MAX_MODS, MAX_PLUGINS, _bounded, _lexical, _plain_name, _safe_stat,
)

_PLUGIN_SUFFIXES = {".esp", ".esm", ".esl"}
_MAX_MASTERS = 512
_MAX_ORIGINS = 128


def _plugin_name(name):
    try:
        return Path(safe_existing_name(name)).suffix.lower() in _PLUGIN_SUFFIXES
    except ValueError:
        return False


def _names(values, limit, label):
    names = _bounded(values, limit, label)
    if not all(_plugin_name(name) for name in names) or len(set(map(plugin_filename_key, names))) != len(names):
        raise ValueError(label + " contains invalid or ambiguous plugin names")
    return names


def _same_path_identity(first, second, *, directory=False):
    # Normalized spelling is not enough if a filesystem allows distinct
    # case variants. Require aliases to refer to the same ordinary entry.
    first_info = _safe_stat(first, directory=directory)
    second_info = _safe_stat(second, directory=directory)
    return (first_info.st_ino and (first_info.st_dev, first_info.st_ino)
            == (second_info.st_dev, second_info.st_ino))


def _provider_folder(organizer, winner, active_flag):
    # MO2's indexed origins name the game Data origin and Overwrite separately
    # from the internal mod names used by ModList.getMod().
    key = windows_name_key(winner)
    mod_list = organizer.modList()
    names = _bounded(mod_list.allMods(), MAX_MODS, "MO2 mod inventory")
    matches = [name for name in names if isinstance(name, str) and windows_name_key(name) == key]
    if key == "data":
        if matches:
            raise ValueError("A mod name collides with the game Data origin")
        return Path(organizer.managedGame().dataDirectory().absolutePath())

    if len(matches) != 1:
        raise ValueError("The indexed provider does not identify one mod")
    name = matches[0]
    mod = mod_list.getMod(name)
    if mod is None or mod.name() != name:
        raise ValueError("The mod record does not identify the indexed provider")
    folder = Path(mod.absolutePath())
    if key == "overwrite" and mod.isOverwrite():
        expected = Path(organizer.overwritePath())
    elif key != "overwrite" and not any((mod.isOverwrite(), mod.isForeign(),
                                        mod.isBackup(), mod.isSeparator())):
        if not mod_list.state(name) & active_flag:
            raise ValueError("MO2 reports a disabled mod as the winning provider")
        root = Path(organizer.modsPath())
        if not root.is_absolute():
            raise ValueError("The Mods folder is not absolute")
        expected = root / name
    else:
        raise ValueError("The mod record is not a supported physical provider")

    if not folder.is_absolute() or not expected.is_absolute() or _lexical(folder) != _lexical(expected):
        raise ValueError("The provider folder does not match MO2's configured location")
    if str(folder) != str(expected) and not _same_path_identity(folder, expected, directory=True):
        raise ValueError("The provider folder alias cannot be verified")
    return expected


def _verify_provider_location(folder, name, resolved):
    expected = folder / name
    actual = Path(resolved)
    if (not folder.is_absolute() or not actual.is_absolute()
            or _lexical(actual.parent) != _lexical(folder)
            or plugin_filename_key(actual.name) != plugin_filename_key(name)):
        raise ValueError("The resolved plugin path is outside the indexed provider folder")
    if str(actual) == str(expected):
        _safe_stat(expected)
    elif not _same_path_identity(actual, expected):
        raise ValueError("The plugin path alias cannot be verified")


def _provider(organizer, plugins, name, *, active_mod_flag=None, origin_key=windows_name_key):
    facts = {"status": "unknown", "plugin_origin": None, "reported_winner": None,
             "resolved_path": None, "same_name_alternatives": None}
    reason = "MO2 did not provide consistent current provider evidence"
    try:
        origin = plugins.origin(name)
        if _plain_name(origin):
            facts["plugin_origin"] = origin
        resolved = organizer.resolvePath(name)
        if (not isinstance(resolved, str) or not Path(resolved).is_absolute()
                or plugin_filename_key(Path(resolved).name) != plugin_filename_key(name)):
            raise ValueError("MO2 did not resolve an absolute winning plugin path")
        facts["resolved_path"] = resolved
        origins = _bounded(organizer.getFileOrigins(name), _MAX_ORIGINS, "Indexed file origins")
        if not origins or not all(_plain_name(row) for row in origins):
            raise ValueError("MO2 did not report valid indexed file origins")
        facts["reported_winner"] = origins[0]
        if facts["plugin_origin"] is None or origin_key(origins[0]) != origin_key(facts["plugin_origin"]):
            raise ValueError("The plugin list origin and indexed winner do not agree")
        if len({origin_key(row) for row in origins}) != len(origins):
            raise ValueError("The indexed origin list is ambiguous")
        if active_mod_flag is not None:
            reason = "The reported winner is not a verified active provider in its configured folder"
            folder = _provider_folder(organizer, origins[0], active_mod_flag)
            _verify_provider_location(folder, name, resolved)
        facts.update(status="observed", same_name_alternatives=origins[1:])
    except Exception:
        facts["reason"] = reason
    return facts


def _activation(plugins, plugin_state, names):
    result = {}
    for name in names:
        key = plugin_filename_key(name)
        try:
            state = plugins.state(name)
            result[key] = (True if state == plugin_state.ACTIVE else
                           False if state == plugin_state.INACTIVE else None)
        except Exception:
            result[key] = None
    return result


def _dependency_evidence(plugins, name, names, states):
    key = plugin_filename_key(name)
    try:
        masters = _names(plugins.masters(name), _MAX_MASTERS, "Required masters")
        required = []
        for master in masters:
            master_key = plugin_filename_key(master)
            state = ("absent" if master_key not in states else
                     {True: "active", False: "inactive", None: "unknown"}[states[master_key]])
            required.append({"name": master, "state": state})
    except Exception:
        required = None
    dependents = []
    unknown_count = 0
    for other in names:
        state = states[plugin_filename_key(other)]
        if other == name or state is False:
            continue
        try:
            masters = _names(plugins.masters(other), _MAX_MASTERS, "Plugin masters")
            if key in set(map(plugin_filename_key, masters)):
                if state is True:
                    dependents.append(other)
                else:
                    unknown_count += 1
        except Exception:
            unknown_count += 1
    return {"masters": required,
            "active_dependents": sorted(dependents, key=str.casefold)[:MAX_DEPENDENTS],
            "active_dependent_count": len(dependents),
            "active_dependents_truncated": len(dependents) > MAX_DEPENDENTS,
            "active_dependent_evidence_complete": unknown_count == 0,
            "unresolved_dependent_checks": unknown_count}


def _game_membership(game, method, name):
    try:
        rows = _names(getattr(game, method)(), MAX_PLUGINS, "Managed game plugins")
        return plugin_filename_key(name) in set(map(plugin_filename_key, rows))
    except Exception:
        return None


def preview_optional_plugin(ops, params):
    from .plugin_order_locks import deactivation_impact
    if set(params) != {"plugin"}:
        raise ValueError("Supply only an exact visible plugin name")
    name = params["plugin"]
    if not _plugin_name(name):
        raise ValueError("Supply an exact visible ESP, ESM, or ESL name")

    organizer = ops.o
    profile = (organizer.profileName(), organizer.profilePath())
    if not profile[0] or not Path(profile[1]).is_absolute():
        raise ValueError("Current MO2 profile identity is unavailable")
    plugins = organizer.pluginList()
    names = _names(plugins.pluginNames(), MAX_PLUGINS, "Visible plugin list")
    if name not in names:
        raise ValueError("Plugin is not present under that exact name in the current profile")
    states = _activation(plugins, ops.m.PluginState, names)
    dependencies = _dependency_evidence(plugins, name, names, states)
    provider = _provider(organizer, plugins, name, active_mod_flag=ops.m.ModState.ACTIVE)

    game = organizer.managedGame()
    primary = _game_membership(game, "primaryPlugins", name)
    forced = _game_membership(game, "enabledPlugins", name)
    active = states[plugin_filename_key(name)]
    blockers = []
    if primary is True:
        blockers.append("primary_game_plugin")
    if forced is True:
        blockers.append("force_enabled_by_game")
    if dependencies["active_dependent_count"]:
        blockers.append("active_dependents")
    lock_effect = deactivation_impact(ops, name, profile, names, states)
    if active and lock_effect['status'] == 'blocked':
        blockers.append('native_plugin_order_locked')
    if blockers:
        assessment = "blocked"
    elif active is False:
        assessment = "already_inactive"
    elif (active is None or primary is None or forced is None or lock_effect["status"] == "unverified"
          or not dependencies["active_dependent_evidence_complete"]):
        assessment = "unknown"
    else:
        assessment = "no_known_plugin_list_blocker"

    if (organizer.profileName(), organizer.profilePath()) != profile:
        raise ValueError("The active profile changed during plugin observation")

    return {"profile": profile[0], "plugin": name, "active": active, "primary_game_plugin": primary,
            "force_enabled_by_game": forced, "provider": provider, **dependencies,
            "order_locks": lock_effect,
            "deactivation": {"status": assessment, "blockers": blockers},
            "scope": "Current profile plugin-list and indexed MO2 file evidence. Optionality, "
                     "asset and save effects, and other profiles require separate evidence."}

