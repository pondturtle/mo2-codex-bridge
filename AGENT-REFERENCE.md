# Agent reference

Use this reference with the [README](README.md) and [repository instructions](AGENTS.md). Keep session configuration, audit logs, recovery data and backup files private.

## Installation details

- Upgrades from a `-local` build to a public release require `--expected-current-manifest`. Check the installed files and version against a trusted copy before supplying a manifest in the format of the installed component’s `.bridge-install.json`.
- Use `--component-only` for a separately managed connector. Migrate versioned registrations explicitly and keep older forwarders while checking resumed chats.
- If the existing registration’s Python executable is unavailable, setup reports it and preserves the registration for an explicit repair.

## Working with the bridge

1. Open MO2 and check `mo2_inspect` with `status`. Confirm the bridge version and active profile. Compare the connector version through MCP discovery when available.
2. Before an approved write, take a fresh `snapshot` and use its exact `expected_profile` and `expected_revision`. Pass `{"compact": true}` for counts in place of the mod and plugin inventories. Both forms use the same revision. Configuration edits also require the current file hash. Check affected dependencies, providers and saved state. Shared mod folders can affect other profiles.
3. After a timeout, interruption or partial result, check the original `job_id` with `mo2_job` and inspect its recovery record before any further changes. `job_not_found` means the receipt is unavailable and prior effects still need checking. A definite pre-send failure or `queue_full` with no job ID means the request was never submitted.

With the current connector and bridge, set an optional `request_id` inside `mo2_change`'s `params` before submitting an approved write. Choose a new ID of 1–80 ASCII letters, digits or hyphens, including at least one letter or digit. If the reply is lost, use that value as `job_id` in `mo2_job`. Reusing the ID requires the exact original action and parameters. `attempt_submitted: false` describes the latest attempt, while `outcome: unknown` means an earlier submission under the same ID still needs checking.

One MO2 process can own a bridge data directory at a time. If the panel reports another owner, exit that process before starting the replacement. The local listener bounds concurrent connections. After a lost connection, check the original job before retrying.

For storage operations, `mo2_job` can show the active phase and its elapsed time. Completed phases in `phase_timings_ms` distinguish verification, native removal, MO2 refresh, and saved-list checks. A Nexus lookup that returns `checking_archive` can continue on a background worker between job receipts.

An oversized terminal receipt may return `receipt_compacted: true` after eviction or restart. Use the original job ID and its linked backup to inspect the full result.

The write guard holds while Skyrim or related tools are running or their exits are uncertain. A zero SKSE loader exit code alone is insufficient. Supported Windows process-identity APIs allow verified exits and unrelated survivors, including eligible Steam helpers, to be handled without a restart.

While a tracked launch is active or unresolved, broad conflict scans and archive verification return `deferred`. Check `status` and repeat the same read-only action when launch tracking clears. MO2's own downloads continue.

An approved archive or recovery write gets priority over optional disk verification. A deferred read includes `next_read_only_check` with the exact request to repeat. `disk_work_still_stopping` means the write stopped before creating its backup. In `status`, `disk_work.last_contention` reports the latest wait in this session. Check the current activity fields and the operation’s own receipt before taking a fresh snapshot for another approved write.

Direct plugin order changes must preserve masters, required dependencies, and MO2 2.5.2’s refresh order. The bridge refuses direct reordering when MO2 has active or unverified order locks. Unsupported orders and missing profiles are refused at preflight, before a backup or native write.

If an existing chat has a stale tool list, query `api_capabilities`. The bridge reports its loaded version and actions. A current connector adds `connector_health` with its loaded version, accepted actions, and any differences. If the versions or action lists differ, check the installed pair and reopen the connection before retrying. Codex controls the tool list shown to each chat. Reuse the capability result until the bridge version changes or a required action is unavailable.

Supported native installer dialogs use `installer_state` and `installer_choose` with the current dialog identifiers.

## Nexus downloads

1. Use `nexus_files` with a public Nexus mod or file URL. Select the exact file ID and version. If the exact metadata request times out, `retry_lookup: true` requests fresh metadata.
2. To check for an existing archive, use `nexus_find_archive` with the exact file URL or a mod URL and `file_id`. A verified result identifies the archive using MO2’s metadata and gives its local byte count and SHA-256.
3. To request a file, use `nexus_download` with the exact file and a current profile and revision. `premium` uses the Nexus account signed into MO2. `manual` offers the browser’s **Mod Manager Download** link after checking for duplicates. Credentials stay with MO2 and the browser.
4. Follow `next_read_only_check` while pending. A `provisional_download_id` is an attempt without a tracking receipt. Keep the actual `download_id` and check it with `nexus_download_status`. Collect a completed result before it expires. Recent checks can reuse an unchanged NTFS archive's SHA-256 after a sidecar edit. Each check independently verifies current Nexus metadata and competing files.

Premium starts and retries share a five-second minimum in each MO2 instance after the previous start is confirmed. Transfers may overlap. For `waiting_for_previous_download`, check the separate `previous_download_id`. Honor `retry_after_seconds` when present. The bridge may defer submission while Downloads is changing, another bridge disk check is stopping, or the identity of an existing file is uncertain.

MO2 handles pause, resume and cancel. When the exact archive is absent and MO2’s queue is idle, the bridge can report `no_archive`. With separate approval, call `nexus_download_retry` with the original ID and a fresh snapshot. A retry requires one open MO2 instance and no unfinished transfers. Repeating an accepted retry returns the same successor ID.

Download and installation are separate operations. Pass the approved archive’s SHA-256 as `expected_sha256` to `install_archive` or `update_archive`. The bridge verifies the approved source at native handoff and hashes it again after installation. Supported NTFS files can use a retained read handle and unchanged-file evidence during preflight. If post-install verification is interrupted, check the original job with `mo2_job` and inspect its linked backup before retrying.

Archive installs, updates and removals require the saved profile lists to agree with MO2. If the check refuses the operation, use `profile_state_diff` to inspect the disagreement before making a new request. For verified ZIP updates, the bridge checks the staged files again before disabling the original.

The bridge services the exact Quick Install dialog during native installation. If `installer_state` reports `user_action_required`, inspect the dialog in MO2 and keep checking the original install job.

## Previews and recovery

- `file_conflict` checks one Data path against the indexed provider. `mod_conflicts` pages through a mod’s loose files and reports winners, inactive overlaps, uncertain results and skipped paths. If the winner cannot be verified, `current_winner` is empty. Follow `next_read_only_check` and keep each scan’s ID separate. A stateless continuation rescans when directory notifications are unavailable. Enumeration stops when the scan budget is exceeded. `scan_limit_reached` returns partial results with no continuation. Use `file_conflict` for specific known paths.
- `native_mod_backups` lists MO2 backup metadata and likely originals. `mod_profile_usage` shows saved cross-profile usage and live plugin relationships for the active profile.
- `preview_optional_plugin` shows the current provider, alternatives, masters and active dependents. `preview_mod_replacement` forecasts a switch to an exact disabled replacement and checks related plugin providers and limits.
- Before `place_mod` or `rename_mod`, use `preview_mod_change`. Apply the approved arguments with its `plan_token` and a fresh profile and revision. Rename requires `acknowledge_shared_folder: true`. Previews expire after ten minutes or on restart. If a rename preview defers during a launch or disk operation, follow `next_read_only_check` after the guard clears. Review external references to a renamed mod.
- `search_recovery_history` finds interrupted updates by exact mod or profile and reports the original job and backup IDs. Follow `next_read_only_check` to continue through older backups. If the backup directory changes, start again with the same filters. `profile_state_diff` compares the active profile’s saved lists with live order and activation.
- `recovery_storage` reports file counts and known logical bytes for this instance's bridge backups, mutation receipts, Nexus tracking, setup files and audit log. Run it on demand. Check `complete` and each category's `omissions` before using the totals. MO2's native mod backups, external backups and connector rollback files outside the instance are outside its scope. The report leaves recovery files in place.
- `preview_recovery_cleanup` gives a read-only estimate on local NTFS. Pass `older_than_days` as an integer from 1 to 3650. It checks archived activation and order against the backup snapshot and keeps the newest verified ordinary install backup per profile, including ties. Legacy removal copies, staged or unverified recovery, and durable receipts stay protected. A partial report proposes nothing. Sizes are logical bytes. Use `verified_at_utc` to date the result and `next_read_only_check` for a fresh observation. Replaying a job returns its earlier snapshot. The preview yields to a tool launch. This version only previews cleanup.
- Use `inspect_staged_update` with the original job ID to recheck a direct-layout ZIP. Review the result and get approval before passing that ID, the resume token, profile and revision to `resume_staged_update`. Keep the separate resume job ID returned by the bridge and use it with `mo2_job` to check progress. The bridge reuses the staged copy and keeps the original installed. New verified checkpoints allow unrelated available-version notices to change. If approval expires before activation, inspect again for a fresh token. If inspection defers during a tool run, follow `next_read_only_check` after the tool closes.
- An already-satisfied regular mod toggle returns `no_op: true` without creating a backup after checking both live and saved state. Keep its job ID for the durable outcome.
- `remove_mod` removes the shared mod folder through MO2. **Allow permanent mod removal** defaults to off, including on upgrade. Both it and **Allow changes** must be enabled. Use `mod_profile_usage` to review the exact folder and saved usage across profiles. After approval, pass `removal_scope.revision` as `expected_removal_scope` and acknowledge the shared folder. The bridge rechecks both permissions and the approved scope at native removal. It keeps saved profile and job records. Keep your own backup of the mod files for recovery. Windows Recycle Bin behavior depends on MO2 and Windows. Removal requires a verified local NTFS target. Use `mo2_job` with the original ID to inspect pending or interrupted removal.
