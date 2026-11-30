# Codex Chat Migration

- [ChatGPT Work on Windows](#chatgpt-work-on-windows) uses `work_migration.py` for Work chats, projects, and files.
- [Classic Codex Desktop](#classic-codex-desktop) uses `codex_session_migrator.py` for local Codex chats on Windows, macOS, and Linux.

## ChatGPT Work on Windows

Use the guided menu to move local Work chats, project assignments, and generated files. The sending PC is whichever computer has the data you want to move. Open PowerShell in the downloaded or cloned repository on both PCs.

~~~powershell
py -3 .\work_migration.py
~~~

1. **Export.** Fully quit ChatGPT and Codex on the sending PC. Select **Export from this PC**. Press Enter at the project prompt to leave named local project files out, or select the folders to bundle.
2. **Transfer.** Wait for `Copy this whole folder to the new PC`, then copy the entire export folder. The default is `C:\Users\<username>\CodexWorkExport`. Copy or sync any named local projects you left out to their matching locations on the receiving PC.
3. **Restore.** Open Work once on the receiving PC to initialize its databases, then fully quit the app. Select **Restore on this PC**, enter the copied folder, and review the preview before applying. The importer adds missing chat IDs. It skips IDs already on the receiving PC.

**Files for chats already on the receiving PC.** Select **Repair files for chats already imported**. Export on the sending PC, transfer `CodexWorkOutputs` from that PC’s user folder, then restore the files on the receiving PC.

**After a successful Work restore.** Open a few restored chats and files on the receiving PC. Once you’ve verified them, you can delete the copied `CodexWorkExport` or `CodexWorkOutputs` folder. The guided tool keeps the restored data in the receiving PC’s Codex and Work folders.

**If export pauses after the transcript count.** The tool can spend time copying and hashing files without printing another line. Check the temporary export from a second PowerShell window, which can be in any folder. See [how to check export progress](WORK-MIGRATION.md#export-pauses-after-the-transcript-count) and the [Windows guide](WORK-MIGRATION.md) for setup and path mapping.

## Classic Codex Desktop

Import local Codex Desktop chat history from one computer into another computer's Codex sidebar, without replacing the target's existing chats. Source and target can be any combination of Windows, macOS, and Linux.

`codex_session_migrator.py` is a local Python application. It imports only missing sidebar/history entries from a source export and changes their transcript path to the permanent copy you keep on the target computer.

> [!WARNING]
> This is an unofficial community tool. Codex Desktop's local database is not a documented import format. The application refuses to run when the source and target schemas differ. Start with Preview mode and keep backups.

### Why copying session files alone is not enough

Codex Desktop stores a local chat in two places:

1. `rollout-*.jsonl` files contain the transcript.
2. SQLite databases contain the chat title, sidebar entry, and indexed history.

Copying only JSONL files can leave chats invisible in the target sidebar. This tool imports the matching source database records, then points them at the target transcript copy. It does not upload chats, use the network, overwrite an existing target chat, or change the source originals.

### What you need

- A source and target computer running Codex Desktop, on Windows, macOS, or Linux.
- A complete source Codex-data export.
- Python 3.9 or later on the target (`python3 --version`, or `py -3 --version` on Windows).
- Enough disk space to retain your export and the automatic target backup.

No packages are required: the application uses only Python's standard library.

### Important safety rules

- Quit ChatGPT/Codex completely before **Apply** mode.
- Copy the source files; do not move or delete their originals.
- Store copied transcripts permanently. Imported chats point to them.
- Do not edit the SQLite files by hand.
- Do not use this on a managed/shared computer unless you are authorized to transfer the data.

### 1. Get this project on the target computer

Open a terminal on the target computer, then run:

```sh
git clone https://github.com/SwaroopKamble07/codexchatmigration.git
cd codexchatmigration
python3 --version
```

On Windows, use PowerShell and replace `python3` with `py -3` if necessary. If you do not have Git, use GitHub's **Code → Download ZIP**, unzip it, then use `cd` to enter that folder.

### 2. Create a safe source export

On the source computer, quit ChatGPT/Codex first. Its Codex data folder is normally:

```text
Windows: C:\Users\YOUR_USERNAME\.codex\
macOS / Linux: ~/.codex/
```

Copy the required files and folder:

```text
state_5.sqlite
thread_history_1.sqlite
sessions\
```

Also copy these files if present. They may contain very recent changes:

```text
state_5.sqlite-wal
state_5.sqlite-shm
thread_history_1.sqlite-wal
thread_history_1.sqlite-shm
```

Transfer copies with storage you trust. Transcripts can contain source code, credentials, business information, and personal information.

### 3. Keep classic Codex transcripts in place

`codex_session_migrator.py` saves the transcript paths from this export to the receiving computer’s database. Keep the folder in place so your imported Codex chats can open.

Choose a permanent folder like the one below.

```text
<a permanent folder you control>/CodexMigration/source-export/
```

Place files in this layout. Keep all date folders and `rollout-*.jsonl` filenames unchanged.

```text
source-export/
├── state_5.sqlite
├── thread_history_1.sqlite
└── sessions/
    └── 2026/
        └── 09/
            └── 17/
                └── rollout-....jsonl
```

### 4. Preview first — it makes no changes

From the repository folder, run this command. Replace `<export-folder>` with the full path to the permanent export; keep the surrounding quotes. On Windows, use `py -3` instead of `python3` when needed.

```sh
python3 codex_session_migrator.py \
  --session-dir "<export-folder>/sessions" \
  --source-state "<export-folder>/state_5.sqlite" \
  --source-history "<export-folder>/thread_history_1.sqlite"
```

Expected output looks like:

```text
Validated 12 rollout(s): 9 to import, 3 already present.
IMPORT  <chat id>  <chat title>
EXISTS  <chat id>  <chat title>
Preview only. No files or databases were changed.
```

- `IMPORT` means a source chat is missing from the target and can be imported.
- `EXISTS` means the same chat ID is already on the target; it will be left unchanged.

If Preview reports an error, stop. Do not try Apply mode until you understand and fix it.

### 5. Apply the migration

1. Save your work and completely quit ChatGPT Desktop on the target. Closing a window is not enough.
2. Run the same command with two extra flags:

```sh
python3 codex_session_migrator.py \
  --session-dir "<export-folder>/sessions" \
  --source-state "<export-folder>/state_5.sqlite" \
  --source-history "<export-folder>/thread_history_1.sqlite" \
  --apply \
  --i-understand-this-is-unsupported
```

The acknowledgement flag is intentional: it prevents accidental database modification.

During Apply mode, the tool:

1. Refuses to write while ChatGPT is running.
2. Checks database integrity.
3. Requires exact source/target database-schema compatibility.
4. Validates every JSONL transcript and checksum.
5. Confirms source history projections match the copied transcripts.
6. Creates a backup in `<target Codex folder>/migration-backups/`.
7. Inserts only missing thread/history records in a transaction.
8. Verifies imported sidebar records afterward.

Do not delete the reported backup folder.

### 6. Confirm the result

Open ChatGPT Desktop on the target, switch to **Codex**, and check the sidebar. Open several imported chats and confirm their messages render.

If a chat does not render correctly, quit the app and keep the automatic backup unchanged. Do not repeatedly run Apply mode. Capture the error text and open an issue without including private transcript content.

### Troubleshooting

#### “ChatGPT is running”

Quit it fully, then run Apply again. The tool will not write to an open database.

#### “source and target ... schemas differ”

Your Codex versions use different local formats. This is a safety stop. Update Codex on both computers if possible, make fresh copies while both apps are closed, then Preview again. Do not bypass the check or edit databases manually.

#### “source state database lacks ...”

The transcript folder and SQLite files came from different backups, or the database is older than the transcripts. Recopy the entire `sessions` folder and both databases together from the source while Codex is closed.

#### “rollout bytes differ from the source history projection”

A JSONL transcript is incomplete, changed, or paired with the wrong database. Recopy the full export; never merge files from different backups.

#### Preview says “already present”

The target has that same chat ID. The tool intentionally will not overwrite it. Open the existing chat before making any change.

#### Restore a pre-migration database

Quit ChatGPT Desktop. The automatic backup contains the original target database files (and SQLite sidecars, when present). Keep it untouched. If you are not sure how to restore it, make a separate copy of your current target `.codex` folder and ask for help before replacing anything.

### Resumed chats, limitations, and privacy

A resumed chat can create several rollout files. The tool groups them by session ID, selects a cumulative transcript, and verifies it against the canonical source database record. If it cannot prove the relationship, it stops without writing.

The migration mechanism is operating-system independent: it accepts Windows-style and POSIX-style transcript paths and rewrites each imported row for the target. A migration still requires exact source/target SQLite-schema compatibility, so use matching Codex Desktop releases where possible. It does not migrate cloud chats, account settings, plugins, API keys, projects, or old working folders. Continuing an imported chat may require choosing a new local folder.

The application has no network code and processes data locally. Use encrypted transfer storage, and never add real transcripts, databases, credentials, or API keys to issues or pull requests.

## Contributing and license

Compatibility reports and contributions are welcome. Do not include private chat content in issues or pull requests.

MIT. See [LICENSE](LICENSE).
