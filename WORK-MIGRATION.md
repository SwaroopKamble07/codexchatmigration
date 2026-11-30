# Move ChatGPT Work between Windows PCs

The guided migration moves local Work chats, available project assignments, and saved files. Use this fork on both PCs. The guide’s old PC is the sender, and the new PC is the receiver, regardless of which computer is newer. Install [Python 3.14 or later](https://www.python.org/downloads/windows/) for built-in support for compressed chats. With Python 3.9–3.13, run `py -3 -m pip install zstandard` on the new PC before restoring chats.

Download the fork with **Code → Download ZIP**, extract it, and open PowerShell in the extracted folder. Run the same command on either PC to open the menu.

~~~powershell
py -3 .\work_migration.py
~~~

## Export

Fully quit ChatGPT and Codex on the old PC, including any Codex terminal sessions. Select **Export from this PC**. Press Enter to use `CodexWorkExport` in your Windows user folder, or enter a new location.

The export includes both kinds of transcripts, local Work project settings, the dated folders under `Documents\Codex` that belong to your chats, and available app-managed ChatGPT project folders. The menu also lets you select named local projects whose files you want to copy.

## Transfer

Copy the **whole** `CodexWorkExport` folder to the new PC. Next, copy or sync any named project folders you left out of the export. Use private storage for the transfer. The export can contain your conversations, filenames, and project work.

## Restore

Open ChatGPT Work once on the new PC to create its databases, then quit ChatGPT and Codex. Start the migration menu and select **Restore on this PC**. Enter the copied folder and review the preview. The tool finds the current Windows profile and maps old working folders to it. Confirm once to apply.

After **Apply**, open Work and check **Recents** and **Projects**. Open a few restored chats and files. The receiving PC stores its own copies of the imported transcripts and files. Once you’ve verified the restore, you can delete the copied `CodexWorkExport` or `CodexWorkOutputs` folder. The tool prints the restored file locations and any backup locations.

## Repair outputs for chats already imported

1. On the old PC, quit ChatGPT and Codex. Start the menu, select **Repair files for chats already imported**, then **Export files from the old PC**.
2. Copy the resulting `CodexWorkOutputs` folder to the new PC.
3. On the new PC, select **Repair files for chats already imported**, then **Restore files on this PC**. Review the new folder paths and confirm the restore. This workflow copies files and reconnects matching chat paths without reimporting transcript history.

The files-only export works as a supplement to older migrations. If you already copied the dated workspace folders, the preview counts identical files and reconnects paths where it can. For a workspace with differing target files or one in use by another target chat, use the existing copy or choose a fresh location with `--map-root`.

## Troubleshooting

| Preview result | What to do |
| --- | --- |
| A local project folder is unavailable | Copy or sync that project to the printed path, export it with `--include-project`, or map its current location. |
| A dated folder is missing from the source | Recover the folder on the old PC and make a new files-only export. If the original used a different base folder, specify it with `--workspace-root`. |
| A transferred file is missing or changed | Recopy the entire export before applying. |
| A link or reparse point blocks a copy | Make the files available in an ordinary local folder and use `--workspace-root` or copy them separately. |
| A database schema differs | Update both apps to compatible versions and make a fresh export. |
| A ChatGPT project or output setting is skipped | Restore account-scoped settings only when both PCs use the same account and workspace. The app’s settings layout can differ by version. |
| The chats are visible and the Outputs panel is empty | Open the printed folder in File Explorer and look in its `outputs` subfolder. A desktop build may display older file links or output settings differently. |

The importer migrates active, user-started local Work chats. The project restorer uses saved assignments for chats present on the target. Library files can be opened in ChatGPT under the relevant account. Use the [original Codex Desktop workflow](README.md) for the separate Codex migration.

### Export pauses after the transcript count

`Exported … transcript files.` means the transcript copy is complete. The tool then copies and hashes Work files and any project folders you selected. Large projects can take time without printing another line.

Leave the export running. In a second PowerShell window, run this twice about 30 seconds apart. The window can be in any folder. For a custom export destination, set `$exportParent` to the parent folder of that destination.

~~~powershell
$exportParent = $env:USERPROFILE
$stage = Get-ChildItem -LiteralPath $exportParent -Force -Directory -Filter '.work-export-*' |
    Sort-Object CreationTime -Descending | Select-Object -First 1

if ($stage) {
    Get-ChildItem -LiteralPath (Join-Path $stage.FullName 'export') -Recurse -File -Force |
        Measure-Object -Property Length -Sum
}
~~~

If **Count** or **Sum** increases, let the export finish. The console prints `Copy this whole folder to the new PC` when it finishes. If the counts stay flat for several minutes and Python has no CPU or disk activity in Task Manager, press **Ctrl+C** in the original window. Once the PowerShell prompt returns, rerun the tool from the repository folder and press Enter at the project prompt. Use the default export path if it is available, or choose a new folder. The export still includes chat history, project assignments, and dated Work files. Copy or sync the omitted named project folders separately.

### Open a historical link with the old username

A link already written in a message can contain the old absolute path. If the file opens in File Explorer at its new location, a Windows directory junction can provide the old path for that one Work workspace tree. Use this optional step only for a vacant former profile path on the new PC. A junction requires a local Windows volume that supports it.

In PowerShell on the **new** PC, replace `OldWindowsName` and set `$newWork` to the restored base folder shown in the preview. The checks stop if the old name belongs to a Windows user on this PC or already has a folder there. Use an elevated PowerShell window if Windows denies access to create the parent under `C:\Users`.

~~~powershell
$oldProfile = 'C:\Users\OldWindowsName'
$oldWork = Join-Path $oldProfile 'Documents\Codex'
$newWork = Join-Path $env:USERPROFILE 'Documents\Codex'

if (-not (Test-Path -LiteralPath $newWork -PathType Container)) {
    throw "Restored folder is missing at $newWork"
}
$existingProfile = Get-CimInstance -ClassName Win32_UserProfile -ErrorAction Stop |
    Where-Object { $_.LocalPath -eq $oldProfile }
if ($existingProfile -or (Get-Item -LiteralPath $oldProfile -Force -ErrorAction SilentlyContinue)) {
    throw "A user or folder already uses $oldProfile"
}
New-Item -ItemType Directory -Path (Split-Path -Parent $oldWork) -ErrorAction Stop | Out-Null
New-Item -ItemType Junction -Path $oldWork -Value $newWork -ErrorAction Stop
~~~

Test the old path in File Explorer first. The junction makes the files reachable at that path. In-app rendering still depends on the desktop app. See [Microsoft's PowerShell reference](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.management/new-item).

## Command-line options

The menu uses the same commands as the scriptable interface.

~~~powershell
$bundle = "$env:USERPROFILE\CodexWorkExport"
py -3 .\work_migration.py export $bundle
py -3 .\work_migration.py preview $bundle --same-chatgpt-account
py -3 .\work_migration.py apply $bundle --same-chatgpt-account
~~~

Use `--same-chatgpt-account` only for the same account and workspace on both PCs. Use the same mappings and account option in preview and apply.

| Option | Purpose |
| --- | --- |
| `--outputs-only` | Export just files and matching chat path metadata, or restore files from a full export without importing chats and project assignments. |
| `--include-project "NAME_OR_ID"` | Include the files for a named local project at export. Repeat for each project you want. |
| `--workspace-root "PATH"` | Use a different base for dated Work folders. Set it on export for the old location or on restore for the desired new base. |
| `--map-root "OLD_FOLDER" "NEW_FOLDER"` | Map an old project or workspace folder and its descendants to a new location. You can repeat this option. The most specific explicit match takes priority. |
| `--chats-only` | Skip project settings and local files. |
| `--codex-home "PATH"` | Use a custom Codex data folder. The scripts also honor `CODEX_HOME`. |

For a standalone repair export, run this on the old PC.

~~~powershell
py -3 .\work_migration.py export "$env:USERPROFILE\CodexWorkOutputs" --outputs-only
~~~

On the new PC, `preview` and `apply` recognize a files-only export automatically. To see all options, run `py -3 .\work_migration.py --help`.
