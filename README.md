# MO2 Codex Bridge

Ask Codex questions about your mod list while Mod Organizer 2 is open. It can tell you which mod supplies a file, check what depends on a plugin, or show you what would change if you moved a mod.

**New installations start in read-only mode.** You decide whether Codex can make changes. Removing mods requires a separate permission.

**0.5.4 Beta. A full independent review of 0.5.4 has not been completed.** Back up your installation and try it in a disposable MO2 instance first.

Download [0.5.4 Beta](https://github.com/pondturtle/mo2-codex-bridge/releases/tag/v0.5.4-beta) or [stable 0.5.0](https://github.com/pondturtle/mo2-codex-bridge/releases/tag/v0.5.0) · [Changes since 0.5.0](CHANGELOG.md#054-beta) · [User guide](GUIDE.md) · [Known issues](#known-issues)

Targets **MO2 2.5.2** and **Skyrim Special Edition**. Changes to your mods, profiles and settings require Skyrim SE. See [game support](GUIDE.md#game-support) before using the bridge with another game.

## What you can ask Codex

> Which mod wins this texture conflict? Show me the other mods that supply the same file.

> I want to disable this mod. Would that leave any plugins missing a master?

> Find the main file and the compatibility patch on Nexus. Download both, but leave them uninstalled.

## What this fork adds

- **Conflict checks and previews.** See which files win, what’s in Overwrite and which profiles share a mod before you change it.
- **Nexus downloads through MO2.** Pick the exact file and check whether you already have it. Premium users can queue downloads directly. Free users still click **Mod Manager Download**.
- **Safer updates.** The old version stays in MO2. The bridge checks the replacement before switching versions and can pick up some interrupted ZIP updates without reinstalling.
- **Fewer interruptions.** The bridge checks when a game or tool closes so you can get back to editing. Shorter replies and fewer repeated disk reads help with large mod lists.

## Install and upgrade

You’ll need MO2 with Python plugin support, a separate Python installation and Codex. The commands below use the Codex CLI.

1. Extract the release ZIP into an empty folder. This is a tool for MO2. Don’t install it as a mod.
2. Finish any bridge tasks, close MO2 and disconnect the bridge in Codex.
3. Open PowerShell in the folder containing `setup.py`. Replace the example path with the folder containing `ModOrganizer.exe`.

```powershell
python setup.py --mo2 'C:\Tools\MO2' --dry-run
python setup.py --mo2 'C:\Tools\MO2' --register-codex
```

The first command checks the paths. If they look right, run the second to install. Reconnect Codex, open MO2 and ask which profile is active.

For upgrades, manual setup or troubleshooting, see the [user guide](GUIDE.md).

## Before you allow changes

Open **Tools → MO2 Codex Bridge**. You can allow changes while leaving permanent removal off.

**Profiles share mod files.** Removing a mod can affect every profile that uses it. Keep your own backups. The bridge saves profile and configuration records, but it doesn’t keep a copy of a removed mod.

## Known issues

- A priority move that would leave a plugin missing a master can be refused with a message beginning with “Restore”. Check the named plugin and master before trying another move.
- Shared renames still have limits of 512 MiB and 12,000 entries.

- Some installers need your input. If an update stops, ask Codex to check the original job and both versions before trying again.
- MO2 can forget whether plugins with certain accented filenames were enabled. Check them after restarting.
- If the bridge can’t confirm that a game or tool closed, it keeps changes blocked. Close the game and tools, then restart MO2.

[More limitations and workarounds](GUIDE.md#troubleshooting) · [Agent reference](AGENT-REFERENCE.md)

## Acknowledgements

Thanks to [wolfik1438](https://www.nexusmods.com/profile/wolfik1438) for sharing their PowerShell scripts and advice on checking mod versions and DLL dependencies before installation.

An independent fork of [shadowpendant69/mo2-codex-bridge](https://github.com/shadowpendant69/mo2-codex-bridge). [MIT license](LICENSE)
