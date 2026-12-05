# MO2 Codex Bridge

An independent fork of the local bridge for inspecting and managing Mod Organizer 2 through Codex. **0.3** (`0.3.0` in the bridge and installer) targets MO2 2.5.2 on Windows.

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

Setup installs the connector at `%USERPROFILE%\.mo2-codex-bridge\connector\mo2_bridge.pyz`. Keep this permanent path across releases. It serves one MO2 installation per Windows user. Automatic registration requires the Codex CLI. For manual registration, run setup without `--register-codex` and use the generated `.mcp.json` beside the connector.

When checking an existing registration, setup reports a missing Python executable and preserves the registration for an explicit repair.

To upgrade, finish pending jobs, close MO2 and its connector clients, and run `python setup.py --mo2 'C:\Tools\MO2'` from the new release. Existing registration stays in place. Setup verifies separate rollback copies of the previous connector and MO2 component. Restore both together for an intentional rollback.

An upgrade from a `-local` build to a public release requires `--expected-current-manifest`. Verify the installed files and version against a trusted copy before supplying a manifest in the format of the installed component’s `.bridge-install.json`. Resolve unexpected differences before retrying setup.

Use `--component-only` for a separately managed connector. Migrate versioned registrations explicitly and keep any older launchers that resumed chats still call until you verify that they forward correctly.

## Working with the bridge

1. Open MO2 and check `mo2_inspect` with `status`. Confirm the bridge version and active profile. Compare the connector version through MCP discovery when available.
2. Before an approved write, take a fresh `snapshot` and use its exact `expected_profile` and `expected_revision`. Configuration edits also require the current file hash. Check affected dependencies, providers and saved state. Shared mod folders can affect other profiles.
3. After a timeout, interruption or partial result, check the original `job_id` with `mo2_job` and inspect its recovery record before any further changes. A definite pre-send failure or `queue_full` with no job ID means the request was never submitted.

For storage operations, `mo2_job` can show the active phase and its elapsed time. Completed phases in `phase_timings_ms` distinguish verification, native removal, MO2 refresh, and saved-list checks. A Nexus lookup that returns `checking_archive` can continue on a background worker between job receipts.

An oversized terminal receipt may return `receipt_compacted: true` after eviction or restart. Use the original job ID and its linked backup to inspect the full result.

The write guard holds while Skyrim or related tools are running or their exits are uncertain. A zero SKSE loader exit code alone is insufficient. Supported Windows process-identity APIs allow verified exits and unrelated survivors, including eligible Steam helpers, to be handled without a restart.

While a tracked launch is active or unresolved, broad conflict scans and archive verification return `deferred`. Check `status` and repeat the same read-only action when launch tracking clears. MO2's own downloads continue.

An approved archive or recovery write gets priority over optional disk verification. A deferred read includes `next_read_only_check` with the exact request to repeat. `disk_work_still_stopping` means the write stopped before creating its backup. Check `status` for the bridge disk-work state and take a fresh snapshot before a new approved write.

Direct plugin order changes must preserve masters, required dependencies, and MO2 2.5.2’s refresh order. The bridge refuses direct reordering when MO2 has active or unverified order locks. Unsupported orders and missing profiles are refused at preflight, before a backup or native write.

If an existing chat has a stale tool list, query `api_capabilities`. The bridge reports its loaded version and actions. A current connector adds `connector_health` with its loaded version, accepted actions, and any differences. If the versions or action lists differ, check the installed pair and reopen the connection before retrying. Codex controls the tool list shown to each chat. Reuse the capability result until the bridge version changes or a required action is unavailable.

Supported native installer dialogs use `installer_state` and `installer_choose` with the current dialog identifiers.

## Nexus downloads

1. Use `nexus_files` with a public Nexus mod or file URL. Select the exact file ID and version. If the exact metadata request times out, `retry_lookup: true` requests fresh metadata.
2. To check for an existing archive, use `nexus_find_archive` with the exact file URL or a mod URL and `file_id`. A verified result identifies the archive using MO2’s metadata and gives its local byte count and SHA-256.
3. To request a file, use `nexus_download` with the exact file and a current profile and revision. `premium` uses the Nexus account signed into MO2. `manual` offers the browser’s **Mod Manager Download** link after checking for duplicates. Credentials stay with MO2 and the browser.
4. Follow `next_read_only_check` while pending. A `provisional_download_id` is an attempt without a tracking receipt. Keep the actual `download_id` and check it with `nexus_download_status`. Collect a completed result before it expires. Recent checks on NTFS can reuse the same SHA-256 while the archive and its metadata still match. Each check still verifies its own download identity.

Premium starts and retries share a five-second minimum in each MO2 instance after the previous start is confirmed. Transfers may overlap. For `waiting_for_previous_download`, check the separate `previous_download_id`. Honor `retry_after_seconds` when present. The bridge may defer submission while Downloads is changing, another bridge disk check is stopping, or the identity of an existing file is uncertain.

MO2 handles pause, resume and cancel. When the exact archive is absent and MO2’s queue is idle, the bridge can report `no_archive`. With separate approval, call `nexus_download_retry` with the original ID and a fresh snapshot. A retry requires one open MO2 instance and no unfinished transfers. Repeating an accepted retry returns the same successor ID.

Download and installation are separate operations. Pass the approved archive’s SHA-256 as `expected_sha256` to `install_archive` or `update_archive`. The bridge checks the source again before the native installer opens. If post-install verification is interrupted, check the original job with `mo2_job` and inspect its linked backup before retrying.

Archive installs, updates and removals require the saved profile lists to agree with MO2. If the check refuses the operation, use `profile_state_diff` to inspect the disagreement before making a new request. For verified ZIP updates, the bridge checks the staged files again before disabling the original.

The bridge services the exact Quick Install dialog during native installation. If `installer_state` reports `user_action_required`, inspect the dialog in MO2 and keep checking the original install job.

## Previews and recovery

- `file_conflict` checks one Data path. `mod_conflicts` pages through a mod’s loose files and reports winners, inactive overlaps, uncertain results and skipped paths. When MO2’s index, path or activation disagree about the winner, the bridge retains the reported evidence and leaves `current_winner` empty. Follow `next_read_only_check` when a scan ID is available. If MO2 state or the folder changes, restart from the first page.
- `native_mod_backups` lists MO2 backup metadata and likely originals. `mod_profile_usage` shows saved cross-profile usage and live plugin relationships for the active profile.
- `preview_optional_plugin` shows the current provider, alternatives, masters and active dependents. `preview_mod_replacement` forecasts a switch to an exact disabled replacement and checks related plugin providers and limits.
- Before `place_mod` or `rename_mod`, use `preview_mod_change`. Apply the approved arguments with its `plan_token` and a fresh profile and revision. Rename requires `acknowledge_shared_folder: true`. Previews expire after ten minutes or on restart. If a rename preview defers during a launch or disk operation, follow `next_read_only_check` after the guard clears. Review external references to a renamed mod.
- `search_recovery_history` finds interrupted updates by exact mod or profile and reports the original job and backup IDs. Follow `next_read_only_check` to continue through older backups. If the backup directory changes, start again with the same filters. `profile_state_diff` compares the active profile’s saved lists with live order and activation.
- Use `inspect_staged_update` with the original job ID to recheck a direct-layout ZIP. Review the result and get approval before passing that ID, the resume token, profile and revision to `resume_staged_update`. Keep the separate resume job ID returned by the bridge and use it with `mo2_job` to check progress. The bridge reuses the staged copy and keeps the original installed. New verified checkpoints allow unrelated available-version notices to change. If approval expires before activation, inspect again for a fresh token. If inspection defers during a tool run, follow `next_read_only_check` after the tool closes.
- An already-satisfied regular mod toggle returns `no_op: true` without creating a backup after checking both live and saved state. Keep its job ID for the durable outcome.
- `remove_mod` prepares and verifies the recovery copy before asking MO2 to remove the shared mod folder. Check every profile that uses the mod. For a pending removal or staged inspection, use `mo2_job` with its job ID to see the current phase.

## Known Issues

- **Large read-only checks can delay MO2.** Conflict paging uses fresh traversal when a scan cannot be retained. Final staged and download checks still verify file identities on the UI thread.
- **Recovery can require manual review.** Updates with incomplete verification, FOMOD choices or partial activation require manual review. Native removal and final checks run on the UI thread. Removal can still hash file contents at the final check on volumes without supported change evidence.
- **MO2 can leave a zero-byte transfer on Canceling.** Inspect the native queue before retrying. An unrelated archive with missing metadata can also block safe retry verification.
- **A resumed chat can retain an old tool list.** See the capability check under [Working with the bridge](#working-with-the-bridge).
- **Exit evidence may remain incomplete.** Keep writes blocked until the related tools are closed. Automatic SKSE exit recovery uses process-identity support on Windows 11 build 26100.4770 or later.
- **Coverage limits.** Native backup creation and restoration, physical optional-plugin hiding, and plugin-record or archive-content conflict analysis are outside the current bridge. Live verification of free-account download handoff and Pandora after a full generation is still pending.

## Verification

The 0.3 release candidate passed disposable MO2 checks for saved-state changes, backup history, staged recovery after restart, and rename-preview deferral during a tracked tool run. The installer check ran offline. Run `python -B -m unittest discover -s tests -v` in a disposable workspace for the offline suite.

See [agent guidance](AGENTS.md). Keep session configuration, audit logs, recovery data and backup files private.

To uninstall, close MO2, preserve its recovery data, remove the bridge component from `plugins`, and remove its connector registration.
