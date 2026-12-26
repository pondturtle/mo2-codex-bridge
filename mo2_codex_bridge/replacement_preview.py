"""Read-only plugin-impact forecast for an already staged replacement."""
import json
from pathlib import Path

from .mod_placement import checked_mod_folder, ordered_mods
from .plugin_identity import plugin_filename_key, windows_name_key
from .planned_profile_state import check_saved_plugins, expected_modlist, modlist_rows, read_profile_files
from .profile_usage import MAX_MODS, MAX_PLUGINS, _plain_name
from .prospective_plugins import (
    ProviderIndex, activation_provider_keys, activation_providers, comparison_mods, facts, plan_activation, read_headers,
)

_MAX_AFFECTED = 256
_MAX_REPORT_BYTES = 512 * 1024


def _plugin_view(row):
    return {"name": row["name"], "origin": row["origin"], "masters": list(row["masters"]),
            "master": row["master"], "light": row["light"]}


def _after_view(row, projection, replacement, header):
    if projection is None:
        return None
    source = header if projection["origin"] == windows_name_key(replacement) else row
    return {**_plugin_view(source), "active": projection["active"]}


def _read_evidence(ops, name):
    try:
        return read_headers(ops, name, preview=True)
    except OSError as error:
        raise ValueError("Replacement plugin headers could not be read safely") from error


def preview_mod_replacement(ops, params):
    if set(params) != {"mod", "replacement"} or not all(_plain_name(value) for value in params.values()):
        raise ValueError("Specify exact mod and replacement names")
    previous, replacement = params["mod"], params["replacement"]
    if windows_name_key(previous) == windows_name_key(replacement):
        raise ValueError("The active mod and staged replacement must be different")
    before = ops.snapshot(include_version_notices=False)
    if len(before["mods"]) > MAX_MODS or len(before["plugins"]) > MAX_PLUGINS:
        raise ValueError("MO2's current inventory exceeds the preview limits")
    old_folder = checked_mod_folder(ops, previous)
    new_folder = checked_mod_folder(ops, replacement)
    if old_folder[1] == new_folder[1]:
        raise ValueError("The active mod and replacement folders are not distinct")
    native_mods = ordered_mods(before)
    by_name = {row["name"]: row for row in native_mods}
    if previous not in by_name or replacement not in by_name:
        raise ValueError("Both exact mod names must be visible in the current profile")
    if by_name[previous]["active"] is not True or by_name[replacement]["active"] is not False:
        raise ValueError("The previous mod must be active and the staged replacement disabled")

    folder = Path(before["profile_path"])
    saved = read_profile_files(folder, organizer=ops.o)
    mods = comparison_mods(ops, native_mods, saved_modlist=saved["modlist.txt"])
    if modlist_rows(saved["modlist.txt"]) != expected_modlist(mods):
        raise ValueError("The saved modlist differs from the current profile")
    check_saved_plugins(ops.o, saved, before["plugins"])
    snapshot = {**before, "mods": mods}
    headers = _read_evidence(ops, replacement)
    original = {plugin_filename_key(row["name"]): row for row in before["plugins"]}
    old_key = windows_name_key(previous)
    # Both forecasts share this snapshot's names. Recheck paths and winners in each plan.
    index = ProviderIndex(mods)
    current_facts = {key: facts(row, index, ops.o.resolvePath) for key, row in original.items()}
    replacement_key = windows_name_key(replacement)
    if any(row["origin"] == replacement_key for row in current_facts.values()):
        raise ValueError("MO2 reports a disabled replacement as a current plugin provider")
    old_plugins = {key for key, row in current_facts.items() if row["origin"] == old_key}
    provider_keys = activation_provider_keys(ops, mods, original, current_facts, headers, previous)
    affected = sorted(set(headers) | set(provider_keys))
    if len(affected) > _MAX_AFFECTED:
        raise ValueError("The number of affected plugins exceeds the preview limit")

    priority = [row["name"] for row in native_mods if row["name"] != replacement].index(previous)
    plans = {}
    blockers = []
    providers = activation_providers(ops, original, current_facts, mods, provider_keys)
    for key, provider in providers.items():
        if provider["status"] != "observed":
            blockers.append({"stage": "current_provider", "plugin": original[key]["name"],
                             "reason": provider["reason"]})
    if not blockers:
        for stage, disabling in (("final", previous), ("both_enabled", None)):
            try:
                plans[stage] = plan_activation(ops, snapshot, snapshot, replacement, headers,
                                               disabling=disabling, target_priority=priority, preview_index=index)
            except ValueError as error:
                blockers.append({"stage": stage, "reason": str(error)})
    if (checked_mod_folder(ops, previous) != old_folder or checked_mod_folder(ops, replacement) != new_folder
            or _read_evidence(ops, replacement) != headers or read_profile_files(folder, organizer=ops.o) != saved
            or activation_provider_keys(ops, mods, original, current_facts, headers, previous) != provider_keys
            or activation_providers(ops, original, current_facts, mods, provider_keys) != providers
            or ops.snapshot(include_version_notices=False)["revision"] != before["revision"]):
        raise ValueError("MO2 state or replacement evidence changed during the preview")

    if not blockers:
        from .managed_operations import check_activation_locks
        try:
            check_activation_locks(ops, before, *plans.values())
        except ValueError as error:
            blockers.append({"stage": "plugin_order_locks", "reason": str(error)})
    forecast = plans["final"]["expected"] if not blockers else {}

    plugins = []
    for key in affected:
        old, staged = original.get(key), headers.get(key)
        after = _after_view(old, forecast.get(key), replacement, staged)
        old_state = None if old is None else {**_plugin_view(old), "active": old["active"]}
        staged_view = None if staged is None else _plugin_view(staged)
        change = {"before": old_state, "staged": staged_view, "after": after}
        provider = providers.get(key)
        if provider is not None:
            observed = provider["status"] == "observed"
            change["current_provider"] = {"status": provider["status"],
                                          "winner": provider["reported_winner"] if observed else None}
        if after is not None:
            previous_masters = {} if old is None else {plugin_filename_key(n): n for n in old["masters"]}
            next_masters = {plugin_filename_key(n): n for n in after["masters"]}
            change.update(masters_added=[n for k, n in next_masters.items() if k not in previous_masters],
                          masters_removed=[n for k, n in previous_masters.items() if k not in next_masters])
        plugins.append(change)

    report = {"profile": before["profile"], "revision": before["revision"], "mod": previous,
            "replacement": replacement, "placement": "immediately_before_previous",
            "projected_priority": priority, "status": "blocked" if blockers else "modeled",
            "blockers": blockers, "plugins": plugins,
            "previous_plugins_missing_from_replacement": [original[key]["name"] for key in affected
                                                           if key in old_plugins and key not in headers],
            "scope": "Current-profile plugin providers, headers and enabled states. New plugin enabled "
                     "defaults, asset winners, records and effects on saves require separate evidence."}
    # This models a final state. A standalone toggle has a stricter rule
    # when the retiring winner would have multiple unranked fallbacks.
    # Reuse the revalidated inputs. Absence of a warning grants no approval.
    if not blockers:
        for key in affected:
            if key not in old_plugins:
                continue
            alternatives = providers[key]["same_name_alternatives"]
            incoming = key in headers and all(windows_name_key(n) != replacement_key for n in alternatives)
            if len(alternatives) + incoming > 1:
                report["standalone_disable"] = {
                    "reason": "multiple_fallback_providers", "plugin": original[key]["name"],
                    "message": "Stop before placement. If the old mod still wins after enabling, "
                               "a separate disable would refuse. Review provider order and asset winners.",
                }
                break
    if len(json.dumps(report, ensure_ascii=True).encode("ascii")) > _MAX_REPORT_BYTES:
        raise ValueError("The replacement preview exceeds the report size limit")
    return report

