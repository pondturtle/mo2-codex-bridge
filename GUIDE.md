# Using MO2 Codex Bridge

[Overview](README.md) · [Install](#first-installation) · [Upgrade](#upgrading) · [Permissions](#permissions-and-backups) · [Troubleshooting](#troubleshooting) · [Uninstall](#uninstalling)

## Game support

**0.5.4 Beta. A full independent review of 0.5.4 has not been completed.** Back up first and try the beta in a disposable instance. For the last stable release, see [stable 0.5.0](https://github.com/pondturtle/mo2-codex-bridge/releases/tag/v0.5.0).

This beta targets Windows, Mod Organizer 2.5.2 and Skyrim Special Edition. You’ll need MO2’s Python plugin support and a separate installation of Python for the connector. We tested the connector with Python 3.13 and 3.15.

The bridge checks which game MO2 manages and how it saves plugin order. It only changes mods, plugins, profiles or configuration when MO2 confirms Skyrim Special Edition with text-based load order. This prevents a change intended for one profile from altering shared file timestamps.

Some inspections may work for other games. Reading game details for classic Skyrim does not enable changes. Nexus downloads have separate checks for the game and file you requested.

The bridge still repeats a few of MO2’s rules. For example, it checks Skyrim’s INI filenames and guesses the original mod name from a backup folder. Treat a suggested match as a clue. Check the actual folder before acting on it.

## First installation

1. Download **MO2-Codex-Bridge-0.5.4-beta.zip** from the [0.5.4 Beta](https://github.com/pondturtle/mo2-codex-bridge/releases/tag/v0.5.4-beta) release. Extract the entire ZIP into an empty folder. Keep the files together.
2. Close MO2. Open PowerShell in the extracted folder containing `setup.py`.
3. Replace `C:\Tools\MO2` below with the folder containing your copy of `ModOrganizer.exe`. Run this command to see where setup will put the files.

```powershell
python setup.py --mo2 'C:\Tools\MO2' --dry-run
```

This checks the paths only. If the location is correct, choose **one** of the following setup methods.

### With the Codex CLI

If the `codex` command is available in PowerShell, run this command to install the bridge and register its connector.

```powershell
python setup.py --mo2 'C:\Tools\MO2' --register-codex
```

### Manual connection

If you use another MCP client or don’t have the Codex CLI, run this instead.

```powershell
python setup.py --mo2 'C:\Tools\MO2'
```

In your client’s MCP settings, add a server named `mo2_bridge`. Copy the command and arguments from the generated file at `%USERPROFILE%\.mo2-codex-bridge\connector\.mcp.json`. Keep that file private.

### Check the connection

Open MO2, select the profile you want and open **Tools → MO2 Codex Bridge**. Look for **Connection ready**. Enable the connector in Codex and ask it to confirm the bridge version and active profile. The beta identifies itself as **0.5.4**.

If Codex can see a different profile or installation, stop before allowing changes. The standard setup connects one MO2 installation per Windows user.

## Upgrading

1. Finish any bridge jobs. Close MO2 and disconnect the bridge in your clients. If an old client keeps running, fully quit that app.
2. Extract the new ZIP into a **new, empty folder**. Extracting over an earlier version can leave obsolete files behind.
3. Check the paths as described above. Run the manual installation command with the **same MO2 folder**. Existing registrations normally stay in place. A disabled connector stays disabled.
4. Open MO2, reconnect your client and repeat the connection check. Review the saved permissions before your first change.

Use the installed connector at `%USERPROFILE%\.mo2-codex-bridge\connector\mo2_bridge.pyz` across upgrades. Pointing a chat at an old extracted copy can leave it with an outdated list of tools.

If setup stops, keep MO2 closed. Save the message and both rollback locations. The MO2 plugin and connector need to match. For an interrupted upgrade, use the same package, Python installation and paths. If setup reports an interrupted rollback or a change to the installed files, stop and inspect both copies before retrying. Check registration separately after recovery.

Moving MO2, upgrading an old local build or managing the connector separately requires extra care. See [advanced installation details](AGENT-REFERENCE.md#installation-details).

## Permissions and backups

Use **Tools → MO2 Codex Bridge** to set permissions. Leave both boxes off if you only want advice.

| Setting | What it allows |
| --- | --- |
| Allow changes to mods and configuration | Codex can make changes you request, such as installing a mod or adjusting plugin order. |
| Allow permanent mod removal | Codex can remove a shared mod folder. Both settings must be on. |

Turning off general changes greys out the removal setting but remembers its value. Check it before turning general changes back on. To stop incoming requests entirely, disable the plugin in **Settings → Plugins**. After enabling it again, close games and tools and restart MO2 before making changes.

**Keep your own backups.** Profiles share mod files. Even a change made on a test profile can affect other profiles. Wait for MO2 to finish refreshing. Before removal, verify the exact folder and all profiles that use it. The bridge checks plugin dependencies in the active profile only. Removal requires a local NTFS mods folder that the bridge can verify. Close other programs that could write to it. Don’t rely on the Recycle Bin.

The bridge keeps records of changes and copies of affected configuration and profile files. It does **not** copy a whole mod before removing it. You can ask how much space the records use. The report leaves files in place and tells you if it couldn’t count everything. The bridge can list MO2’s own mod backups. Use MO2 to create or restore them.

## Downloads and updates

**Downloading is separate from installing.** Ask Codex to list files on a Nexus page, choose a specific version and check whether it’s already in Downloads. The bridge uses the account signed in to MO2. You don’t need to give Codex an API key.

Premium users can request eligible files directly. The bridge spaces download starts at least five seconds apart. With a free account, use **Mod Manager Download** in your browser. The full free-account handoff still needs live testing. Use MO2 to pause, resume or cancel transfers.

**Updating keeps the original mod in your list.** Give the replacement a distinct name. If the switch succeeds, the new version is active and the old one remains installed but disabled. You can also ask to install the replacement disabled for inspection first.

For simple ZIPs the bridge can compare installed files with the archive. Some FOMOD layouts and other archive formats need independent checking. If the bridge can’t verify the result, leave it disabled until you’ve reviewed the files and options. A reported mismatch needs investigation.

## Troubleshooting

If Codex loses its connection, reconnect and check the original job ID before requesting any more changes. Restart MO2 cleanly when the Bridge reports an unconfirmed structural refresh or interrupted launch monitoring.

A shared rename checks all profiles. An ambiguous row, an expired approval, more than 12,000 entries or more than 512 MiB stops the operation. A reported size can be a lower bound. If another program has occupied the old name, inspect both folders before attempting recovery.

### An install or update stopped

Ask Codex to check the original job, the installed folders and which versions are active. A timeout can leave a disabled stage or an enabled mod whose saved state is uncertain. Check the original receipt and saved lists. Starting over could create a duplicate.

Some interrupted ZIP updates can continue after a fresh check and your approval. If the switch had already started, both versions might be active. Check file winners, plugins and saved order before changing anything. If recovery records are missing or disagree, inspect the files manually.

### A plugin changed after restart

MO2 2.5.2 can lose activation for certain accented plugin filenames. Check the Plugins tab after reopening MO2. If the plugin list is incomplete or out of date, refresh it before editing.

Most plugin changes and removals require a regular ESP, even a disabled one, so the bridge can confirm that MO2 saved the list. A profile containing only masters may still accept a simple plugin-free ZIP installed disabled without moving it. Some changes also stop when the bridge can’t tell which mod would supply a plugin. Check the competing copies and any load order locks.

### The bridge says a game or tool is running

Close the game and tools normally. Unlocking MO2 doesn’t close the game. If the block remains, restart MO2 once everything has exited. Windows can miss the connection between a short-lived launcher and a surviving tool. Automatic SKSE exit recovery needs the process information available on Windows 11 build 26100.4770 or later.

A busy bridge job can temporarily block **Run**. Check the bridge panel and allow the job to finish. Large conflict, archive or recovery checks can delay MO2.

### Downloads look wrong

- Use unique filenames for external archives. MO2 can associate a file with another download of the same name. The Downloads folder must be accessible on a fixed local drive without links or junctions, even for an external install.
- More than 8,192 items in Downloads, including unrelated entries, can stop archive checks. Metadata files over 1 MiB or unreadable files can also prevent verification. Check the folder before retrying. An incomplete search can miss an existing file.
- MO2 may leave a zero-byte transfer on **Canceling**. Check the queue and partial files before requesting a retry.

### An older chat can’t see a feature

Ask Codex to check the capabilities of the running bridge. If the connector is disconnected or outdated, switch it off and on in your client's MCP settings. If necessary, restart the client and check the version and profile again.

### A change is refused

Check the bridge panel, saved profile lists and plugin locks. Close other editors before saving or restoring configuration. The bridge checks again before writing, but another program can still change a file at the last moment. Renames require reliable folder monitoring. Changes that would need a recovery record larger than 16 MiB stop before writing.

The bridge doesn’t hide optional plugins, compare plugin records or inspect individual files inside game archives. Ask for a loose-file conflict check when you need to know which mod supplies a file.

## Uninstalling

Finish any bridge tasks, close MO2 and disconnect the connector. Remove the `mo2_bridge` server from your client and remove only the `plugins\mo2_codex_bridge` folder from your MO2 installation. Keep your recovery data and rollback copies until you’re sure you won’t need them.
