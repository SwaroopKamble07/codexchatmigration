# Move ChatGPT Work chats between Windows PCs

Use this workflow for local ChatGPT Work chats. It reads plain and Zstandard-compressed transcripts and restores available project folders and saved chat assignments. The original [Codex Desktop workflow](README.md) is also available.

This is an unofficial migration tool. Both PCs should run compatible versions of the desktop app. Install Python 3.9 or later on both PCs. Python 3.14 includes Zstandard support. If the new PC uses Python 3.9–3.13, run `py -3 -m pip install zstandard` there before previewing compressed chats.

Get this fork on both PCs with **Code → Download ZIP** or Git, and open PowerShell in the extracted or cloned folder.

## 1. Export on the old PC

Fully quit ChatGPT and Codex, including any running Codex CLI processes. Run:

~~~powershell
py -3 .\work_migration.py export "$env:USERPROFILE\CodexWorkExport"
~~~

Choose a new folder. The export includes SQLite snapshots, original transcripts, saved project assignments, and any existing app-managed ChatGPT project folders referenced by those assignments or project records. Keep this folder private. It contains your conversations and may contain project files.

## 2. Transfer and preview on the new PC

Copy the **whole** `CodexWorkExport` folder to the new PC, including its `.chatgpt-projects` subfolder when present. If you haven't used the desktop app on the new PC, open ChatGPT Work once to initialize its local databases. Run:

~~~powershell
$exportFolder = "$env:USERPROFILE\CodexWorkExport"
py -3 .\work_migration.py preview $exportFolder --same-chatgpt-account
~~~

Use `--same-chatgpt-account` only if both PCs use the same ChatGPT account and workspace. Leave it out to skip ChatGPT-linked project entries.

Preview lists chats ready to import, chats already present, and project assignments that can be restored. For a missing **local project folder**, copy or sync it to the path shown, or supply the existing location with `--map-root "OLD_FOLDER" "NEW_FOLDER"`. Use the same path mappings in preview and apply. App-managed project folders included in the export are copied during apply if their target folders are missing.

## 3. Apply and check the result

Fully quit ChatGPT and Codex on the new PC. When the preview looks right, run this with the same options:

~~~powershell
py -3 .\work_migration.py apply $exportFolder --same-chatgpt-account
~~~

The script prints the backup locations before editing the target databases and settings. Reopen ChatGPT Work and check **Recents** and **Projects**. Keep the export and backups until you've checked that the migrated chats open.

## Scope and troubleshooting

- The chat importer handles active, user-started local Work chats. Archived transcripts can be used to supply history for an active chat. The project restorer uses saved assignments for chats present on the new PC. Chats with missing transcripts or unsupported history stay listed as skipped.
- Existing chats and project assignments on the new PC are preserved. If some projects are unavailable, you can fix the paths and rerun the same command. Imported rollouts are stored in the target Codex data folder.
- Use `--chats-only` to export or import chats without project settings and project files. Use `--codex-home "PATH"` if your app uses a custom location. Run `py -3 .\work_migration.py preview --help` for the available options.
- If the preview reports a schema mismatch, update the apps to compatible builds and create a fresh export. The tool supports some optional column differences and checks that the required schema is compatible.
- If you already have an export, the individual scripts can be run directly. See `py -3 .\codex_work_chat_migrator.py --help` and `py -3 .\work_project_restorer.py --help`.
