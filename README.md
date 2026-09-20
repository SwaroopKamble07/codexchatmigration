# Codex Chat Migration

Import local Codex Desktop chat history from Windows into the Codex sidebar on a Mac, without replacing the Mac's existing chats.

`codex_session_migrator.py` is a local Python application. It imports only missing sidebar/history entries from a Windows export and changes their transcript path to the copy you keep on the Mac.

> [!WARNING]
> This is an unofficial community tool. Codex Desktop's local database is not a documented import format. The application refuses to run when the Windows and Mac schemas differ. Start with Preview mode and keep backups.

## Why copying session files alone is not enough

Codex Desktop stores a local chat in two places:

1. `rollout-*.jsonl` files contain the transcript.
2. SQLite databases contain the chat title, sidebar entry, and indexed history.

Copying only JSONL files can leave chats invisible in the Mac sidebar. This tool imports the matching Windows database records, then points them at the Mac transcript copy. It does not upload chats, use the network, overwrite an existing Mac chat, or change the Windows originals.

## What you need

- A Mac running Codex Desktop.
- The Windows computer, or a complete backup of its Codex data.
- Python 3.9 or later (`python3 --version` in Terminal).
- Enough disk space to retain your export and the automatic Mac backup.

No packages are required: the application uses only Python's standard library.

## Important safety rules

- Quit ChatGPT/Codex completely before **Apply** mode.
- Copy the Windows files; do not move or delete their originals.
- Store copied transcripts permanently. Imported chats point to them.
- Do not edit the SQLite files by hand.
- Do not use this on a managed/shared computer unless you are authorized to transfer the data.

## 1. Get this project on the Mac

Open **Terminal** (Applications → Utilities → Terminal), then run:

```sh
git clone https://github.com/gvishaal7/codexchatmigration.git
cd codexchatmigration
python3 --version
```

If you do not have Git, use GitHub's **Code → Download ZIP**, unzip it, then use `cd` in Terminal to enter that folder.

## 2. Create a safe Windows export

On Windows, quit ChatGPT/Codex first. In File Explorer, open:

```text
C:\Users\YOUR_WINDOWS_USERNAME\.codex\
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

## 3. Store the export permanently on the Mac

Create a permanent folder such as:

```text
~/Documents/CodexMigration/windows-export/
```

Place files in this layout. Keep all date folders and `rollout-*.jsonl` filenames unchanged.

```text
windows-export/
├── state_5.sqlite
├── thread_history_1.sqlite
└── sessions/
    └── 2026/
        └── 09/
            └── 17/
                └── rollout-....jsonl
```

Do not put the export in a temporary folder you might later delete. The imported sidebar entries will point to this location.

## 4. Preview first — it makes no changes

From the repository folder, run this command. Change the path if you used a different folder:

```sh
python3 codex_session_migrator.py \
  --session-dir "$HOME/Documents/CodexMigration/windows-export/sessions" \
  --source-state "$HOME/Documents/CodexMigration/windows-export/state_5.sqlite" \
  --source-history "$HOME/Documents/CodexMigration/windows-export/thread_history_1.sqlite"
```

Expected output looks like:

```text
Validated 12 rollout(s): 9 to import, 3 already present.
IMPORT  <chat id>  <chat title>
EXISTS  <chat id>  <chat title>
Preview only. No files or databases were changed.
```

- `IMPORT` means a Windows chat is missing from the Mac and can be imported.
- `EXISTS` means the same chat ID is already on the Mac; it will be left unchanged.

If Preview reports an error, stop. Do not try Apply mode until you understand and fix it.

## 5. Apply the migration

1. Save your work and completely quit ChatGPT Desktop. Closing a window is not enough; use **ChatGPT → Quit ChatGPT** or `Command-Q`.
2. Run the same command with two extra flags:

```sh
python3 codex_session_migrator.py \
  --session-dir "$HOME/Documents/CodexMigration/windows-export/sessions" \
  --source-state "$HOME/Documents/CodexMigration/windows-export/state_5.sqlite" \
  --source-history "$HOME/Documents/CodexMigration/windows-export/thread_history_1.sqlite" \
  --apply \
  --i-understand-this-is-unsupported
```

The acknowledgement flag is intentional: it prevents accidental database modification.

During Apply mode, the tool:

1. Refuses to write while ChatGPT is running.
2. Checks database integrity.
3. Requires exact Windows/Mac database-schema compatibility.
4. Validates every JSONL transcript and checksum.
5. Confirms Windows history projections match the copied transcripts.
6. Creates a backup in `~/.codex/migration-backups/`.
7. Inserts only missing thread/history records in a transaction.
8. Verifies imported sidebar records afterward.

Do not delete the reported backup folder.

## 6. Confirm the result

Open ChatGPT Desktop, switch to **Codex**, and check the sidebar. Open several imported chats and confirm their messages render.

If a chat does not render correctly, quit the app and keep the automatic backup unchanged. Do not repeatedly run Apply mode. Capture the error text and open an issue without including private transcript content.

## Troubleshooting

### “ChatGPT is running”

Quit it fully with `Command-Q`, then run Apply again. The tool will not write to an open database.

### “Windows and Mac ... schemas differ”

Your Codex versions use different local formats. This is a safety stop. Update Codex on both computers if possible, make fresh copies while both apps are closed, then Preview again. Do not bypass the check or edit databases manually.

### “Windows state database lacks ...”

The transcript folder and SQLite files came from different backups, or the database is older than the transcripts. Recopy the entire `sessions` folder and both databases together from Windows while Codex is closed.

### “rollout bytes differ from the Windows history projection”

A JSONL transcript is incomplete, changed, or paired with the wrong database. Recopy the full export; never merge files from different backups.

### Preview says “already present”

The Mac has that same chat ID. The tool intentionally will not overwrite it. Open the existing chat before making any change.

### Restore a pre-migration database

Quit ChatGPT Desktop. The automatic backup contains the original Mac database files (and SQLite sidecars, when present). Keep it untouched. If you are not sure how to restore it, make a separate copy of your current `~/.codex` folder and ask for help before replacing anything.

## Resumed chats, limitations, and privacy

A resumed chat can create several rollout files. The tool groups them by session ID, selects a cumulative transcript, and verifies it against the canonical Windows database record. If it cannot prove the relationship, it stops without writing.

This project is tested only for local Windows-to-macOS exports where SQLite schemas match. It does not migrate cloud chats, account settings, plugins, API keys, projects, or the old Windows working folders. Continuing an imported chat may require choosing a new Mac folder.

The application has no network code and processes data locally. Use encrypted transfer storage, and never add real transcripts, databases, credentials, or API keys to issues or pull requests.

## Contributing and license

Compatibility reports and contributions are welcome. Do not include private chat content in issues or pull requests.

MIT. See [LICENSE](LICENSE).
