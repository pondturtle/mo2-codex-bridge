# MO2 Codex Bridge

Use Codex to inspect and manage a running Mod Organizer 2. This independent fork targets **MO2 2.5.2 on Windows**. Release **0.4** reports `0.4.0` in the bridge and installer.

[What’s new](CHANGELOG.md) · [Agent reference](AGENT-REFERENCE.md) · [Upstream project](https://github.com/shadowpendant69/mo2-codex-bridge) · [MIT license](LICENSE)

## What this fork adds

- **Nexus downloads through MO2.** Find the right version, queue an exact file with Premium and verify the archive. Free accounts use **Mod Manager Download**. Check up to eight files already in Downloads at once.
- **Previews and conflict checks.** See which mod supplies a file, where a shared mod is used and how a move, rename or replacement might affect plugins and their locked positions.
- **Safer updates.** Keep the original mod installed while verifying its replacement. Eligible interrupted ZIP updates can resume without reinstalling.
- **Launch tracking.** Changes stay blocked during a game or tool run. Verified exits clear the block, including when MO2 unlocks before Skyrim quits.
- **Faster checks.** Filter inventories, request shorter replies and avoid repeated disk reads during common checks.
- **In-place upgrades.** Keep one connector path across updates and paired rollback copies of the previous bridge and connector.

## Install and upgrade

Use MO2 with Python plugin support and an external Python installation. The connector was tested with Python 3.13 and 3.15.

1. Download [MO2-Codex-Bridge-0.4.0.zip](https://github.com/pondturtle/mo2-codex-bridge/releases/download/v0.4.0/MO2-Codex-Bridge-0.4.0.zip) and extract it into an empty folder. Open `START HERE.txt` or follow the steps below in PowerShell from the folder containing `setup.py`. Do not install the ZIP as a game mod.
2. Finish pending jobs. Close MO2 and its connector clients. Keep other installers and sync tools out of the installation folders until setup finishes.
3. Substitute your MO2 folder below. The first command checks the paths. The second verifies the source files, installs both components and registers the connector with the Codex CLI.

```powershell
python setup.py --mo2 'C:\Tools\MO2' --dry-run
python setup.py --mo2 'C:\Tools\MO2' --register-codex
```

**Manual registration or upgrades.** Run the second command without `--register-codex`. For manual setup, use the generated `.mcp.json`. Upgrades keep the existing registration, including a disabled one. Keep the same connector path at `%USERPROFILE%\.mo2-codex-bridge\connector\mo2_bridge.pyz`. It serves one MO2 installation per Windows user.

If an upgrade stops, keep MO2 closed. Use the same clean package, interpreter and path for recovery. Keep both rollback locations and restore the bridge and connector together. See [installation details](AGENT-REFERENCE.md#installation-details) before moving MO2, upgrading a local build or using a separately managed connector.

**Uninstall.** Close MO2 and its clients, preserve recovery data, remove `plugins/mo2_codex_bridge` from MO2 and remove the connector registration.

## Using the bridge

Open MO2 and ask Codex to confirm the bridge version and active profile. Try “Which mod supplies this file?” or “Which of these Nexus files are already in Downloads?” Downloading and installing are separate decisions. Use MO2 to pause, resume or cancel transfers.

**New installs start read-only.** Open **Tools → MO2 Codex Bridge** to check the connection and allow changes. Upgrades preserve saved preferences. Check them if you relied on an earlier default.

- **Allow changes to mods and configuration** enables approved changes. Turn it off for read-only use. Turning off the entire plugin in MO2 settings blocks new requests. After re-enabling it, close games and tools and restart MO2 before making changes.
- **Allow permanent mod removal** is off by default. It requires general changes to be on. Turning general changes off greys out this control and keeps its saved value.

**Before removal**, check the exact folder and affected profiles. Keep your own copy of the mod files. The bridge keeps profile records and a job receipt only. Removal requires a verified local NTFS mods folder. Close other programs that could add files during removal. Recycle Bin behavior depends on MO2 and Windows.

**If a change stops**, ask Codex to check the original job before retrying. An update that stops before activation leaves the original in its previous state. If activation started, check both versions and the saved lists. A storage report shows how much space bridge records use and flags incomplete counts. It leaves files in place.

## Known issues

- **Game support.** Verified plugin changes, mod placement and renaming, and saved-profile comparisons require Skyrim Special Edition (SSE). Some read-only tools may work with other games.
- **Duplicated MO2 rules.** The bridge keeps its own list of Skyrim INI files and repeats MO2’s rule for guessing the original mod name from a backup. These rules can fall out of sync with MO2.
- A busy job can temporarily block **Run**. Check the bridge panel for the reason. Large conflict, archive or recovery checks can delay MO2.
- An uncertain game or tool exit can require a restart after closing the tools. Automatic SKSE exit recovery requires Windows 11 build 26100.4770 or later.
- If plugin state is unknown, refresh MO2 before editing. Renames require reliable folder monitoring. Some installers need manual input. Quick Install stops if the destination changes.
- Archive checks stop above 8,192 Downloads entries, including unrelated files. Unreadable or oversized metadata can also prevent verification. Check Downloads before retrying. An incomplete check cannot prove a file is missing.
- MO2 may leave a zero-byte transfer on **Canceling**. The free-account handoff still needs live verification. Recent batch tests used simulated transfers.
- Older chats can show a stale tool list. Reconnect the connector and ask Codex to check its capabilities.

The bridge can list native mod backups. Creating or restoring them, physically hiding optional plugins and comparing plugin records or files inside game archives remain outside its scope.
