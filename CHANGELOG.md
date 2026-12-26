# Changelog

Each entry compares a published version with the previous published version.

## 0.5.4 Beta

**A full independent review of 0.5.4 has not been completed.** This beta includes the following changes since 0.5.0.

- Numeric priority moves check which mod would supply each affected plugin. The bridge can refuse a move if the new provider needs a missing master.
- Replacement previews warn when several other mods could take over a plugin. File conflict checks recheck the winning mod for individual paths.
- Mod removal and changes to dependent plugins require evidence that MO2 is idle. Shared renames check for ambiguous profile entries and external references.
- Compact diagnostics can summarize plugin problems and show remaining plugin slots. You can also request mod flags and game details.
- Refresh waits use a single deadline. After an interrupted update or partial change, the bridge keeps the original job ID and remaining checks visible.
- Before changing a setup, the bridge checks the managed game and load order method. Changes still require Skyrim Special Edition.

The shared rename limits are unchanged. A missing-master refusal during a priority move can incorrectly say “Restore”. The move is still blocked.

## 0.5

### Performance and token use

- **Substantially lower token use.** A full snapshot of 1,000 mods and 200 plugins used about 20,000 fewer tokens than in 0.4, a 21% drop. The new compact report showed the same 128 file conflicts with about 60% fewer tokens.
- **Lower memory use.** The bridge used roughly half as much temporary memory during that conflict scan.
- **Less disk activity.** Moving, renaming and updating mods takes fewer repeated reads. Asking for a priority a mod already has no longer creates a redundant backup.

These figures come from controlled tests. Savings vary with your mod list and the question you ask.

### New

- Preview what enabling or disabling a mod would do to your plugins.
- Check several mods or file conflicts at once, browse Overwrite and search local downloads.
- Ask MO2 for more detail about mod versions, plugin flags and which profiles use separate saves or settings.

### Fixes

- Updates now catch last-minute changes to files and permissions before moving or enabling the replacement.
- Interrupted updates are easier to investigate. The bridge checks the latest recovery records before offering to continue.
- The bridge waits for MO2 to finish refreshing after a tool exits and does a better job of preserving plugin choices and locked positions.
- Installations stop when Nexus file details conflict. If an installer’s output can’t be verified, activating it requires explicit approval.
- Interrupted upgrades preserve the information needed to recover both the bridge and its connector.

## 0.4

Changes since 3.6 (`0.3.6`). The bridge and installer report `0.4.0`.

### Added

- Search mods and plugins, inspect load order locks and ask the bridge how to use a specific action.
- Check up to eight Nexus files already in Downloads together. Request shorter previews or just the relevant lines of a configuration file.

### Improved

- **Significantly improved token economy.** In testing, tool discovery used roughly 50% fewer tokens, and batch archive checks saved around 30% compared with individual checks.
- Reduced repeated disk reads and memory use during common checks.
- Made new installations read-only by default. The panel now shows connection status and greys out permanent removal when general changes are off.
- Improved checks for locked plugins, shared folders and changes made while MO2 is saving. Partial changes are easier to identify and recover from.
- Strengthened archive matching, Quick Install destination checks and verification of staged updates and renames.
- Made upgrades detect mixed versions and keep both rollback locations available after an interruption.

### Removed

- Retired the backup cleanup preview. The storage report, existing backups and receipts remain available.

## 3.6

Changes since 0.3.0. The bridge and installer report `0.3.6`.

### Added

- Report recovery storage use and preview which older bridge backups could be reviewed for cleanup.
- Add a separate, default-off permission for permanent mod removal. Removal checks the approved folder and its profile usage and keeps only profile and job records.
- Offer a compact profile snapshot and let callers choose a job ID before submitting a write so they can recover its exact outcome after a lost reply.

### Improved

- Reduce repeated disk reads and background verification overhead across archive checks, recovery history, and cleanup previews.
- Make file-conflict reports more reliable when paging large mods or when unrelated files exist in Overwrite.
- Enforce write permissions more consistently, prevent two bridge processes from sharing one instance, and report when a job receipt is unavailable.

## 0.3.0

Changes since the published 0.2.0.

### Added

- Resume eligible staged ZIP updates after fresh verification and approval. Find the original job and backup by exact mod or profile, and continue the search through older backups.
- Compare saved profile lists against live MO2 state. Report job phases and elapsed time, preserve compact terminal receipts, and link large results to recovery data.
- Report the loaded bridge and connector versions and action differences in `api_capabilities`.

### Fixed

- Protect saved-list baselines before archive changes and removal. Reverify staged payloads before activation, accept a fresh approval after a verified pre-activation expiry, and allow unrelated version notices during staged recovery.
- Skip redundant backups for already-satisfied regular mod toggles after verifying saved and live state. Verify large removal backups in the background.
- Continue post-install verification after an early GUI wait return within the original deadline. Defer expensive reads and rename previews during launch or disk blockers, and give approved archive and recovery writes priority over optional disk work.
- Reuse verified archive checksums where file identity can be proven, reject stale Nexus attribution when Downloads changes, and validate the interpreter for preserved manual connector registrations.
- Refuse unsafe plugin orders, master disables, and missing profiles before backup. Report conflicting provider evidence as uncertain and reuse valid conflict scan traversal across pages.
- Improve launch diagnostics for mismatched tool exits and SKSE ancestry, and recover from transient bridge startup failures without retiring another instance’s session.

## 0.2.0

Changes since the published `0.1.3-local.9-candidate.10`.

### Added

- Inspect saved recovery checkpoints for staged direct-layout ZIP updates by the original job ID.
- Accept an approved source SHA-256 for archive installs and updates, with verification before the native installer opens.

### Fixed

- Link interrupted write receipts to their recovery backups, preserve definite pre-send refusals, and distinguish full queues from jobs that may have started.
- Recheck write permission before follow-up changes. Refuse routine writes when live and saved profile lists disagree, and verify saved activation and order afterward.
- Check full-plugin limits, Windows master-name identity and the forced core-plugin prefix. Refuse generic plugin unhide in shared mod folders and require consistent evidence for provider forecasts.
- Preserve write protection after an early SKSE finish callback. Verify late exits and related descendants, including direct tools, command wrappers and MO2’s internal helpers.
- Report disabled-mod overlaps and skipped filesystem paths accurately, and accept valid long filenames in read-only scans and previews.
- Keep completed Nexus results available for collection, refresh stale progress, share public catalog cooldowns and distinguish provisional IDs from tracked requests. Recheck exact archive and sidecar identities at final handoff.

## 0.1.3-local.9-candidate.10

Changes since `0.1.3-local.9-candidate.8`.

### Changed

- Read a bounded, filtered tail of the active MO2 instance's interface log.
- Verify install and update archive checksums in the background. Recheck the archive and MO2 state at native handoff, then verify the source before placement or activation.

### Fixed

- Report the optional-plugin provider as unknown when MO2's resolved file and provider folder disagree.
- Include the supported installer controls in capability discovery and restrict them to the active bridge installer.
- Refuse UTF-16 configuration writes without a byte order mark.

## 0.1.3-local.9-candidate.8

Changes since `0.1.3-local.9-candidate.3`.

### Added

- Retry a timed-out exact Nexus file lookup explicitly with `retry_lookup: true`.
- Report missing helper, tool, or exit evidence for unresolved virtualized launches.

### Fixed

- Keep five-second Premium pacing through slow polling. Reuse verified completion after restart and recover from verified cancellation or a Downloads-folder move.
- Recheck exact Nexus identity before handing a request to MO2 and before returning an archive. Honor public Nexus catalog cooldowns across queued requests and restarts.
- Track MO2 2.5.2's launch helper for tools installed under the mods directory, including Pandora. Verify the helper and tool exits and keep the write guard active for unresolved launches and surviving workers. Check process birth order when Windows reuses a PID.
- Verify installer rollback when staged and installed files have identical contents. Refuse implicit downgrades and report definite failures before sending a write without leaving a pending job.

## 0.1.3-local.9-candidate.3

Changes since `0.1.3-local.8-candidate.7`.

### Added

- Preview an optional plugin's provider, masters, and active dependents.
- Find an existing archive by exact Nexus file ID and verify it using MO2's local metadata and SHA-256.
- Preview how a staged mod replacement would affect plugin providers, masters, and activation.

### Changed

- Automatic Premium Nexus download starts and retries share a five-second minimum interval per MO2 instance. The bridge confirms the previous transfer started before timing the gap. Transfers can overlap. A valid `Retry-After` from the public Nexus catalog delays further submissions.

### Fixed

- The write guard clears after verified exits of MO2-launched command wrappers and direct tools. Unrelated processes that were already open no longer hold the guard. Related processes and unresolved launches still block writes.

## 0.1.3-local.8-candidate.7

Changes since `0.1.3-local.8-candidate.5`.

### Changed

- Setup installs the connector at a permanent per-user path. Upgrades preserve the existing registration and verify separate rollback copies for the connector and MO2 plugin.

### Fixed

- After verifying SKSE and Skyrim exits, the write guard checks surviving processes linked to the launch by Windows process ancestry. Unrelated processes no longer hold the guard open. Active helpers and unresolved launches still block writes.

## 0.1.3-local.8-candidate.5

Changes since `0.1.3-local.4-candidate.1`.

### Added

- Select an exact Nexus file by version and category. Queue eligible Premium downloads through the account signed into MO2, or track a browser-initiated **Mod Manager Download**. Request IDs survive restarts, and verified downloads return the archive path and SHA-256.
- Retry a canceled or missing download with explicit approval. Repeating the retry returns the same successor request. Existing archives, partial files, and uncertain transfers block the retry.
- Preview relative mod placement and native MO2 renames. Placement checks plugin providers. Renaming verifies the shared mod folder and affected saved profiles.

### Fixed

- After a verified Skyrim exit, unrelated desktop processes and verified Steam helpers no longer keep the SKSE write guard active. Skyrim, related tools, and unresolved launches still block writes.
- Canceled or removed downloads now report `no_archive` once MO2's queue is idle and the exact download is absent.
- A download refusal before reservation now reports that no changes occurred. Failures after a reservation attempt retain the recovery warning.
