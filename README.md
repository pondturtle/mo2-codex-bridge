# MO2 Codex Bridge

An independent fork of the local bridge for inspecting and managing Mod Organizer 2 through Codex. Version `0.2.0` supports MO2 2.5.2 on Windows.

[Upstream project](https://github.com/shadowpendant69/mo2-codex-bridge) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)

## What this fork adds

- **Nexus downloads through MO2.** Find exact files, queue Premium downloads through MO2’s account, verify archive hashes, and track or retry a transfer after restart.
- **Mod change previews.** Preview placement, renames, optional-plugin impact and staged replacements. Inspect cross-profile mod usage and MO2’s native backup inventory.
- **Launch tracking fixes.** Fix several cases where writes stayed blocked after Skyrim or an MO2-launched tool exited. Keep the guard active for running tools and unresolved exits.
- **Safer writes and recovery.** Recheck permissions, approved archive hashes and saved profile state. Link interrupted jobs to their backups and inspect staged ZIP updates before recovery.
- **In-place upgrades.** Keep a permanent connector path for existing chats and verify rollback copies of both components.

## Install and upgrade

Use MO2 2.5.2 with Python plugin support and an external Python. The client was tested on Python 3.13 and 3.15. Extract the release to a staging folder and close MO2. Replace the example path with your installation.

```powershell
python setup.py --mo2 'C:\Tools\MO2' --dry-run
python setup.py --mo2 'C:\Tools\MO2' --register-codex
```

Setup installs the connector at `%USERPROFILE%\.mo2-codex-bridge\connector\mo2_bridge.pyz`. Keep this permanent path across releases. It serves one MO2 installation per Windows user. For manual registration, use the generated `.mcp.json` beside the connector.

To upgrade, finish pending jobs, close MO2 and its connector clients, and run `python setup.py --mo2 'C:\Tools\MO2'` from the new release. Existing registration stays in place. Setup verifies separate rollback copies of the previous connector and MO2 component. Restore both together for an intentional rollback.

An upgrade from a `-local` build to a public release requires `--expected-current-manifest`. Verify the installed files and version against a trusted copy before supplying a manifest in the format of the installed component’s `.bridge-install.json`. Resolve unexpected differences before retrying setup.

Use `--component-only` for a separately managed connector. Migrate versioned registrations explicitly and keep any older launchers that resumed chats still call until you verify that they forward correctly.

## Working with the bridge

1. Open MO2 and check `mo2_inspect` with `status`. Confirm the bridge version and active profile. Compare the connector version through MCP discovery when available.
2. Before an approved write, take a fresh `snapshot` and use its exact `expected_profile` and `expected_revision`. Configuration edits also require the current file hash. Check affected dependencies, providers and saved state. Shared mod folders can affect other profiles.
3. After a timeout, interruption or partial result, check the original `job_id` with `mo2_job` and inspect its recovery record before any further changes. A definite pre-send failure or `queue_full` with no job ID means the request was never submitted.

The write guard holds while Skyrim or related tools are running or their exits are uncertain. A zero SKSE loader exit code alone is insufficient. Supported Windows process-identity APIs allow verified exits and unrelated survivors, including eligible Steam helpers, to be handled without a restart.

If an existing chat has a stale tool list, query `api_capabilities`. Reuse the result until the bridge version changes or a required action is unavailable. Verify discovery with a read-only call. Supported native installer dialogs use `installer_state` and `installer_choose` with the current dialog identifiers.

## Nexus downloads

1. Use `nexus_files` with a public Nexus mod or file URL. Select the exact file ID and version. If the exact metadata request times out, `retry_lookup: true` requests fresh metadata.
2. To check for an existing archive, use `nexus_find_archive` with the exact file URL or a mod URL and `file_id`. A verified result identifies the archive using MO2’s metadata and gives its local byte count and SHA-256.
3. To request a file, use `nexus_download` with the exact file and a current profile and revision. `premium` uses the Nexus account signed into MO2. `manual` offers the browser’s **Mod Manager Download** link after checking for duplicates. Credentials stay with MO2 and the browser.
4. Follow `next_read_only_check` while pending. A `provisional_download_id` is an attempt without a tracking receipt. Keep the actual `download_id` and check it with `nexus_download_status`. Collect a completed result before it expires. A new check after collection can read the entire archive again.

Premium starts and retries share a five-second minimum in each MO2 instance after the previous start is confirmed. Transfers may overlap. For `waiting_for_previous_download`, check the separate `previous_download_id`. Honor `retry_after_seconds` when present. The bridge may defer submission while the current Downloads folder or the identity of an existing file is uncertain.

MO2 handles pause, resume and cancel. When the exact archive is absent and MO2’s queue is idle, the bridge can report `no_archive`. With separate approval, call `nexus_download_retry` with the original ID and a fresh snapshot. A retry requires one open MO2 instance and no unfinished transfers. Repeating an accepted retry returns the same successor ID.

Download and installation are separate operations. Pass the approved archive’s SHA-256 as `expected_sha256` to `install_archive` or `update_archive`. The bridge checks the source again before the native installer opens.

## Previews and recovery

- `file_conflict` checks one Data path. `mod_conflicts` pages through a mod’s loose files and reports winners, inactive overlaps, uncertain results and skipped paths.
- `native_mod_backups` lists MO2 backup metadata and likely originals. `mod_profile_usage` shows saved cross-profile usage and live plugin relationships for the active profile.
- `preview_optional_plugin` shows the current provider, alternatives, masters and active dependents. `preview_mod_replacement` forecasts a switch to an exact disabled replacement and checks related plugin providers and limits.
- Before `place_mod` or `rename_mod`, use `preview_mod_change`. Apply the approved arguments with its `plan_token` and a fresh profile and revision. Rename requires `acknowledge_shared_folder: true`. Previews expire after ten minutes or on restart. Review external references to a renamed mod.
- `inspect_staged_update` checks the original `update_archive` job and the staged files for a direct-layout ZIP. It is read-only. Verify the staged payload independently before manual recovery.

## Known Issues

- **Heavy reads can run during gameplay.** Conflict pages repeat earlier directory traversal on MO2’s UI thread. Fresh archive checks can hash the same file again, and lookup and status may do so concurrently. Delivery also checks file identities on the UI thread. Finish bulk scans and hashes before starting Skyrim.
- **Recovery can require manual review.** A staged preview can become stale if files change after hashing. Large mod removal can delay the interface while making its recovery copy.
- **MO2 can leave a zero-byte transfer on Canceling.** Inspect the native queue before retrying. An unrelated archive with missing metadata can also block safe retry verification.
- **A resumed chat can retain an old tool list.** Compare component and connector versions, then use `api_capabilities` and a read-only check.
- **Exit evidence may remain incomplete.** Keep writes blocked until the related tools are closed. Automatic SKSE exit recovery uses process-identity support on Windows 11 build 26100.4770 or later.
- **Coverage limits.** Native backup creation and restoration, physical optional-plugin hiding, and plugin-record or archive-content conflict analysis are outside the current bridge. Live verification of free-account download handoff and Pandora after a full generation is still pending.

## Verification

Live checks on MO2 2.5.2 covered exact archive verification, duplicate-start and retry refusal, and unchanged profile files. Run `python -B -m unittest discover -s tests -v` in a disposable fixture workspace for the offline suite.

See [agent guidance](AGENTS.md). Keep session configuration, audit logs, recovery data and backup files private.

To uninstall, close MO2, preserve its recovery data, remove the bridge component from `plugins`, and remove its connector registration.
