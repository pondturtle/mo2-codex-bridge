# MO2 Codex Bridge

An independent fork that brings Mod Organizer 2 into Codex. Version **3.6** appears as `0.3.6` in the bridge and installer. It targets MO2 2.5.2 on Windows.

[Upstream project](https://github.com/shadowpendant69/mo2-codex-bridge) · [Changelog](CHANGELOG.md) · [Agent reference](AGENT-REFERENCE.md) · [MIT license](LICENSE)

## What this fork adds

- **Nexus downloads through MO2.** Find an exact file, queue it with Nexus Premium, and verify the downloaded archive. A free account uses Nexus’s **Mod Manager Download** button.
- **Previews before changes.** Check file conflicts, mod placement, renames, and how a replacement could affect plugins. See where a shared mod is used before changing it.
- **Safer changes and recovery.** Verify saved profiles during changes and keep a receipt for each write. Eligible interrupted ZIP updates can resume using the staged files, with the old mod kept installed.
- **Better launch tracking.** The bridge unblocks changes after verified game and tool exits. It keeps writes blocked while a related tool is running or its exit is uncertain.
- **In-place upgrades.** Keep one connector path for your chats and verified rollback copies of the previous bridge and connector.

## Install and upgrade

Use MO2 2.5.2 with Python plugin support and an external Python installation. The connector was tested with Python 3.13 and 3.15. Extract the source to a staging folder, close MO2, and use your own MO2 path in these commands.

```powershell
python setup.py --mo2 'C:\Tools\MO2' --dry-run
python setup.py --mo2 'C:\Tools\MO2' --register-codex
```

Automatic registration requires the Codex CLI. For manual registration, run setup without `--register-codex` and use the generated `.mcp.json`. Both methods use the permanent connector at `%USERPROFILE%\.mo2-codex-bridge\connector\mo2_bridge.pyz`. Keep that path across upgrades. It serves one MO2 installation per Windows user.

To upgrade, finish pending jobs, close MO2 and its connector clients, and run `python setup.py --mo2 'C:\Tools\MO2'` from the new source folder. The installer preserves the registration and verifies separate rollback copies of the old bridge and connector. Restore the pair together if you roll back. See the [installation reference](AGENT-REFERENCE.md#installation-details) for older local builds and separately managed connectors.

To uninstall, close MO2, preserve its recovery data, remove `plugins/mo2_codex_bridge`, and remove its connector registration.

## Using the bridge

1. Open MO2 and ask Codex to check the bridge version and active profile before applying a change. Shared mod folders can affect other profiles.
2. Approve the exact change. For Nexus downloads, downloading the archive and installing it are separate decisions. MO2 handles pause, resume, and cancel.
3. If a change times out or is interrupted, ask Codex to check the original job before retrying. The job receipt shows what was submitted and points to any recovery records.

### Permanent removal

**Allow permanent mod removal** is off by default, including on upgrade. Both it and **Allow changes to mods and configuration** must be enabled. Review the exact mod folder and the profiles that use it before approving removal.

This feature requires a verified local NTFS mods folder. The bridge keeps profile snapshots and job receipts. Keep your own backup to restore the mod files. Windows Recycle Bin behavior depends on MO2 and Windows.

### Recovery storage

Ask for a storage report to see how much space bridge records and backups use. The cleanup preview shows which older bridge install backups could be reviewed for removal. It protects current or uncertain recovery records and legacy removal copies. The preview leaves files in place.

## Known issues

- The removal checkbox can still be clicked when general changes are off. General changes must be on for removal to proceed.
- Large conflict, archive, and recovery checks can still delay MO2. Some interrupted installs and FOMODs require manual review in MO2.
- MO2 may leave a zero-byte transfer on **Canceling**. Check its Downloads tab before retrying. Free-account download handoff still needs live verification.
- Resumed chats can show an old tool list. Ask Codex to refresh its bridge capabilities. Some unresolved launches require a restart of MO2 after closing the related tools. Automatic SKSE exit recovery requires Windows 11 build 26100.4770 or later.
- Native backup creation and restoration, physically hiding optional plugins, and plugin-record or archive-content conflict analysis are outside the current tool set.

