"""Integration checks for the Windows Work migration commands."""

from contextlib import closing, redirect_stdout
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import codex_work_chat_migrator as chats
import work_files
import work_migration as migration
import work_outputs as outputs
import work_project_restorer as projects


PARENT = "00000000-0000-4000-8000-000000000001"
CLOUD_CHAT = "00000000-0000-4000-8000-000000000002"
FOLDER_CHAT = "00000000-0000-4000-8000-000000000003"
EXISTING = "00000000-0000-4000-8000-000000000004"
OUTPUT_CHAT = "00000000-0000-4000-8000-000000000005"
SHARED_CHAT = "00000000-0000-4000-8000-000000000006"
CLOUD_PROJECT = "g-p-00000000000000000000000000000001"
FOLDER_PROJECT = "local-project"
ITEM_TABLES = "thread_turns", "thread_items", "thread_realtime_items"


class WorkMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # Exercise different profile names and a SQLite URI that must escape '#'.
        self.old = self.root / "Old User #1" / ".codex"
        self.new = self.root / "New User #2" / ".codex"
        self.export = self.root / "CodexWorkExport"
        self.old_folder = self.old.parent / "Documents" / "Example"
        self.relocated_folder = self.new.parent / "Relocated workspace"
        self.relocated_folder.mkdir(parents=True)
        for home in (self.old, self.new):
            (home / "sessions" / "2026" / "01" / "01").mkdir(parents=True)
            self.create_databases(home)
        self.old_folder.mkdir(parents=True)
        for module in (chats, projects):
            process_check = patch.object(module, "ensure_app_closed")
            process_check.start()
            self.addCleanup(process_check.stop)
        self.make_source()
        with closing(sqlite3.connect(self.new / chats.STATE)) as db:
            db.execute("INSERT INTO threads (id, archived, title) VALUES (?,0,'Existing')", (EXISTING,))
            db.commit()
        settings = {"unrelated-settings": ["keep"], projects.LOOSE: [CLOUD_CHAT, FOLDER_CHAT, EXISTING]}
        (self.new / projects.SETTINGS).write_text(json.dumps(settings), encoding="utf-8")

    def create_databases(self, home):
        with closing(sqlite3.connect(home / chats.STATE)) as db:
            db.executescript("""
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, archived INTEGER, originator TEXT, thread_source TEXT,
                    source TEXT, rollout_path TEXT, updated_at INTEGER, title TEXT, cwd TEXT
                );
                CREATE TABLE projects (
                    id TEXT PRIMARY KEY, name TEXT, metadata TEXT, position INTEGER,
                    created_at_ms INTEGER, updated_at_ms INTEGER
                );
                CREATE TABLE project_roots (
                    project_id TEXT REFERENCES projects(id), position INTEGER, path TEXT,
                    PRIMARY KEY (project_id, position)
                );
                CREATE TABLE project_idempotency_keys (
                    key TEXT PRIMARY KEY, project_id TEXT, created_at_ms INTEGER
                );
            """)
        with closing(sqlite3.connect(home / chats.HISTORY)) as db:
            for name in ITEM_TABLES:
                db.execute(f"CREATE TABLE {name} (thread_id TEXT, content TEXT)")
            db.execute("""
                CREATE TABLE thread_history_projection_state (
                    thread_id TEXT PRIMARY KEY, next_rollout_byte_offset INTEGER,
                    next_rollout_ordinal INTEGER
                )
            """)

    def rollout(self, folder, thread_id, *, base=None, compressed=False):
        folder.mkdir(parents=True, exist_ok=True)
        name = f"rollout-2026-01-01T12-00-00-{thread_id}.jsonl"
        payload = {"id": thread_id}
        if base is not None:
            payload["history_base"] = {
                "thread_id": PARENT, "end_byte_offset": base, "end_ordinal_exclusive": 1,
            }
        data = (json.dumps({"type": "session_meta", "payload": payload}) + "\n").encode()
        path = folder / name
        if compressed:
            try:
                from compression.zstd import compress
            except ImportError:
                from zstandard import compress
            path = path.with_suffix(".jsonl.zst")
            path.write_bytes(compress(data))
        else:
            path.write_bytes(data)
        with closing(sqlite3.connect(self.old / chats.HISTORY)) as db:
            db.execute("INSERT INTO thread_history_projection_state VALUES (?, ?, 1)",
                       (thread_id, len(data)))
            for table in ITEM_TABLES:
                db.execute(f"INSERT INTO {table} VALUES (?, 'fixture')", (thread_id,))
            db.commit()
        return path, len(data)

    def make_source(self):
        archive, size = self.rollout(self.old / "archived_sessions", PARENT)
        self.archive = archive.name
        sessions = self.old / "sessions" / "2026" / "01" / "01"
        self.compressed = chats.compressed_opener() is not None
        self.cloud_rollout, _ = self.rollout(sessions, CLOUD_CHAT, base=size, compressed=self.compressed)
        folder_rollout, _ = self.rollout(sessions, FOLDER_CHAT)
        cloud = self.old / migration.CLOUD_FOLDERS / CLOUD_PROJECT
        cloud.mkdir(parents=True)
        (cloud / "project-notes.md").write_text("Local project fixture", encoding="utf-8")
        (self.old_folder / "ordinary-workspace.txt").write_text("Workspace fixture", encoding="utf-8")
        definitions, aliases = {}, {}
        with closing(sqlite3.connect(self.old / chats.STATE)) as db:
            self.add_thread(db, CLOUD_CHAT, self.cloud_rollout, cloud)
            self.add_thread(db, FOLDER_CHAT, folder_rollout, self.old_folder)
            for position, (key, root) in enumerate(((CLOUD_PROJECT, cloud), (FOLDER_PROJECT, self.old_folder))):
                project = f"project-{position}"
                db.execute("INSERT INTO projects VALUES (?, ?, '{}', ?, 1, 1)", (project, key, position))
                db.execute("INSERT INTO project_roots VALUES (?, 0, ?)", (project, str(root)))
                db.execute("INSERT INTO project_idempotency_keys VALUES (?, ?, 1)", (key, project))
                definitions[key] = {"id": key, "name": key, "rootPaths": [str(root)]}
                aliases[key] = project
            db.commit()
        settings = {
            projects.PROJECTS: definitions,
            projects.HOSTS: {f"local:{self.old}": aliases},
            projects.LINKS: {
                CLOUD_CHAT: {"projectKind": "local", "projectId": CLOUD_PROJECT},
                FOLDER_CHAT: {"projectKind": "local", "projectId": FOLDER_PROJECT},
            },
            projects.ORDER: [FOLDER_PROJECT],
            projects.THREAD_ORDER: {FOLDER_PROJECT: {"threadIds": [FOLDER_CHAT]}},
            "unrelated-source-setting": "excluded from the project settings export",
        }
        (self.old / projects.SETTINGS).write_text(json.dumps(settings), encoding="utf-8")

    def invoke(self, command, *args):
        home = self.old if command == "export" else self.new
        output = StringIO()
        with patch.object(Path, "home", return_value=home.parent), patch.object(migration, "WINDOWS", True), redirect_stdout(output):
            self.assertEqual(migration.main([command, str(self.export), "--codex-home", str(home), *args]), 0)
        return output.getvalue()

    def test_export_preview_apply_and_retry(self):
        with closing(sqlite3.connect(self.old / chats.STATE)) as source:
            source.execute("PRAGMA journal_mode=WAL")
            source.execute("PRAGMA wal_autocheckpoint=0")
            source.execute("ALTER TABLE threads ADD COLUMN attached_thread_parent_id TEXT")
            source.execute("UPDATE threads SET title=? WHERE id=?", ("Committed in WAL", CLOUD_CHAT))
            source.commit()
            self.assertGreater((self.old / (chats.STATE + "-wal")).stat().st_size, 0)
            self.invoke("export")
        self.assertFalse((self.export / (chats.STATE + "-wal")).exists())
        links = migration.read_json(self.export / migration.PROJECT_LINKS)
        self.assertNotIn("unrelated-source-setting", links)
        self.assertEqual(links[projects.SOURCE_PROFILE], str(self.old.parent))
        self.assertTrue((self.export / "archived_sessions" / self.archive).is_file())
        self.assertTrue((self.export / migration.CLOUD_FOLDERS / CLOUD_PROJECT / "project-notes.md").is_file())
        self.assertFalse((self.export / "Documents").exists())
        before = (self.new / projects.SETTINGS).read_bytes()
        options = ("--same-chatgpt-account", "--map-root", str(self.old_folder), str(self.relocated_folder))
        preview = self.invoke("preview", *options)
        self.assertIn("Ready to import: 2", preview)
        if self.compressed:
            self.assertIn("(1 compressed, 1 plain)", preview)
        self.assertIn("Chat assignments to restore: 2 of 2", preview)
        self.assertFalse((self.new / migration.CLOUD_FOLDERS).exists())
        self.assertEqual((self.new / projects.SETTINGS).read_bytes(), before)

        applied = self.invoke("apply", *options)
        self.assertIn("Imported 2 Work chat(s)", applied)
        self.assertIn("Project restore applied.", applied)
        self.assertIn("Backup:", applied)
        self.assertTrue((self.new / migration.CLOUD_FOLDERS / CLOUD_PROJECT / "project-notes.md").is_file())
        self.assertTrue((self.new / "archived_sessions" / self.archive).is_file())
        settings = migration.read_json(self.new / projects.SETTINGS)
        self.assertEqual(settings["unrelated-settings"], ["keep"])
        self.assertEqual(settings[projects.LOOSE], [EXISTING])
        self.assertEqual(settings[projects.LINKS], links[projects.LINKS])
        self.assertEqual(settings[projects.THREAD_ORDER], links[projects.THREAD_ORDER])
        self.assertEqual(settings[projects.PROJECTS][FOLDER_PROJECT]["rootPaths"], [str(self.relocated_folder)])
        self.assertEqual(self.cwd(FOLDER_CHAT), str(self.relocated_folder))
        with closing(sqlite3.connect(self.new / chats.STATE)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM threads").fetchone()[0], 3)
            title = db.execute("SELECT title FROM threads WHERE id=?", (CLOUD_CHAT,)).fetchone()[0]
            self.assertEqual(title, "Committed in WAL")
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertTrue(list((self.new / "migration-backups").glob("work-chat-import-*")))
        self.assertTrue(list(self.new.glob("project-restore-*")))

        retry = self.invoke("apply", *options)
        self.assertIn("Already present: 2", retry)
        self.assertIn("No changes to apply.", retry)

    def test_chat_only_and_project_folders_already_on_target(self):
        self.invoke("export", "--chats-only")
        self.assertFalse((self.export / migration.PROJECT_LINKS).exists())
        self.assertFalse((self.export / migration.CLOUD_FOLDERS).exists())
        self.export = self.root / "second-export"
        self.invoke("export")
        self.assertIn("use --same-chatgpt-account", self.invoke("preview"))
        cloud = self.new / migration.CLOUD_FOLDERS / CLOUD_PROJECT
        cloud.mkdir(parents=True)
        existing_notes = cloud / "project-notes.md"
        existing_notes.write_text("Keep the target notes", encoding="utf-8")
        self.invoke("apply", "--same-chatgpt-account")
        self.assertEqual(existing_notes.read_text(encoding="utf-8"), "Keep the target notes")
        settings = migration.read_json(self.new / projects.SETTINGS)
        self.assertIn(CLOUD_CHAT, settings[projects.LINKS])
        self.assertNotIn(FOLDER_CHAT, settings[projects.LINKS])

    def add_thread(self, db, thread, rollout, cwd):
        db.execute("INSERT INTO threads (id,archived,originator,thread_source,source,rollout_path,updated_at,title,cwd) "
                   "VALUES (?,0,'codex_work_desktop','user','vscode',?,1,'Demo',?)",
                   (thread, str(rollout), str(cwd)))

    def cwd(self, thread):
        with closing(sqlite3.connect(self.new / chats.STATE)) as db:
            return db.execute("SELECT cwd FROM threads WHERE id=?", (thread,)).fetchone()[0]

    def make_workspaces(self, *, share=False, root=None, copy_chats=False):
        self.workspace_root = root or outputs.documents_root(self.old.parent)
        self.workspace = self.workspace_root / "2026-01-01" / "Draft Deck"
        self.target_workspace = outputs.documents_root(self.new.parent) / "2026-01-01" / "Draft Deck"
        self.generated = self.workspace / "outputs" / "Report #1.txt"
        self.generated.parent.mkdir(parents=True)
        self.generated.write_bytes(b"generated content")
        (self.workspace / "work" / "empty").mkdir(parents=True)
        self.owner = "test-user:workspace"
        self.owner_key = outputs.OWNER_PREFIX + self.owner
        old_settings = migration.read_json(self.old / projects.SETTINGS)
        old_settings.update({
            self.owner_key: {OUTPUT_CHAT: str(self.generated.parent)},
            outputs.OUTPUT_DIRS: {OUTPUT_CHAT: str(self.workspace), EXISTING: "ignored"},
            outputs.OWNER_PREFIX + "unknown": {OUTPUT_CHAT: {"unexpected": "shape"}},
        })
        (self.old / projects.SETTINGS).write_text(json.dumps(old_settings), encoding="utf-8")
        self.seed_settings({"electron-owner-value:other-state:" + self.owner: True})
        cwd = str(self.workspace)
        if os.name == "nt":
            cwd = "\\\\?\\" + cwd
        new_threads = (OUTPUT_CHAT, SHARED_CHAT) if share else (OUTPUT_CHAT,)
        for thread in new_threads:
            rollout, _ = self.rollout(self.cloud_rollout.parent, thread, compressed=self.compressed)
            with closing(sqlite3.connect(self.old / chats.STATE)) as db, db:
                self.add_thread(db, thread, rollout, cwd)
            if copy_chats:
                stored = self.new / "sessions" / "2026" / "01" / "01" / rollout.name
                stored.write_bytes(rollout.read_bytes())
                with closing(sqlite3.connect(self.new / chats.STATE)) as db, db:
                    self.add_thread(db, thread, stored, cwd)
        return self.target_workspace / self.generated.relative_to(self.workspace)

    def seed_settings(self, changes):
        path = self.new / projects.SETTINGS
        settings = migration.read_json(path)
        settings.update(changes)
        path.write_text(json.dumps(settings), encoding="utf-8")

    def snapshot(self):
        paths = [item for item in self.new.rglob("*") if item.is_file()]
        return {path.relative_to(self.new): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}

    def test_full_migration_copies_files_and_reconnects_shared_workspace(self):
        target = self.make_workspaces(share=True)
        self.invoke("export", "--include-project", FOLDER_PROJECT)
        manifest = migration.read_json(self.export / outputs.MANIFEST)
        workspaces = [row for row in manifest["folders"] if row["kind"] == "workspace"]
        self.assertEqual(len(workspaces), 1)
        self.assertIn("work/empty", workspaces[0]["files"])
        self.assertNotIn(EXISTING, manifest["output_directories"][outputs.OUTPUT_DIRS])
        before = self.snapshot()
        preview = self.invoke("preview", "--same-chatgpt-account")
        self.assertIn("Ready to import: 4", preview)
        self.assertIn("Chat working folders to reconnect: 4", preview)
        self.assertIn("Output directory settings to restore: 1", preview)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(target.exists())
        self.invoke("apply", "--same-chatgpt-account")
        self.assertEqual(target.read_bytes(), self.generated.read_bytes())
        self.assertTrue((self.target_workspace / "work" / "empty").is_dir())
        self.assertEqual(self.cwd(OUTPUT_CHAT), str(self.target_workspace))
        self.assertEqual(self.cwd(SHARED_CHAT), str(self.target_workspace))
        copied_project = self.new.parent / self.old_folder.relative_to(self.old.parent)
        self.assertTrue((copied_project / "ordinary-workspace.txt").is_file())
        settings = migration.read_json(self.new / projects.SETTINGS)
        self.assertEqual(settings[self.owner_key][OUTPUT_CHAT], str(target.parent))
        self.assertNotIn(outputs.OWNER_PREFIX + "unknown", settings)
        for thread in (OUTPUT_CHAT, SHARED_CHAT):
            original = next((self.old / "sessions").rglob(f"*{thread}.jsonl*"))
            migrated = next((self.new / "sessions").rglob(f"*{thread}.jsonl*"))
            self.assertEqual(migrated.read_bytes(), original.read_bytes())
        applied = self.snapshot()
        retry = self.invoke("apply", "--same-chatgpt-account")
        self.assertIn("Chat working folders to reconnect: 0", retry)
        self.assertNotIn("Backup:", retry)
        self.assertEqual(self.snapshot(), applied)

    def test_repair_with_manual_copy_and_nested_mapping(self):
        source_root = self.old.parent / "Redirected Documents" / "Work"
        self.make_workspaces(root=source_root, copy_chats=True)
        mapped = self.new.parent / "Restored files"
        intended = self.new.parent / "Preferred folder"
        target_file = intended / self.generated.relative_to(self.workspace)
        target_file.parent.mkdir(parents=True)
        target_file.write_bytes(self.generated.read_bytes())
        self.invoke("export", "--outputs-only", "--workspace-root", str(source_root))
        self.assertFalse((self.export / "sessions").exists())
        self.assertFalse((self.export / chats.STATE).exists())
        self.assertFalse((self.export / chats.HISTORY).exists())
        self.assertFalse((self.export / migration.PROJECT_LINKS).exists())
        options = ("--map-root", str(source_root), str(mapped), "--map-root", str(self.workspace), str(intended))
        preview = self.invoke("preview", *options)
        self.assertIn("1 identical", preview)
        self.assertIn("Chat working folders to reconnect: 1", preview)
        self.assertNotIn("Ready to import", preview)
        before = self.snapshot()
        self.invoke("apply", *options)
        self.assertEqual(self.cwd(OUTPUT_CHAT), str(intended))
        self.assertFalse(mapped.exists())
        self.assertEqual(target_file.read_bytes(), self.generated.read_bytes())
        self.assertTrue((intended / "work" / "empty").is_dir())
        self.assertNotIn(self.owner_key, migration.read_json(self.new / projects.SETTINGS))
        for old_path, digest in before.items():
            if str(old_path).startswith("sessions"):
                self.assertEqual(self.snapshot()[old_path], digest)

    def test_differing_target_file_and_unrelated_chat_block_copy(self):
        target = self.make_workspaces(copy_chats=True)
        self.invoke("export", "--outputs-only")
        target.parent.mkdir(parents=True)
        target.write_text("different file", encoding="utf-8")
        before = self.snapshot()
        self.assertIn(str(target), self.invoke("apply"))
        self.assertEqual(target.read_text(encoding="utf-8"), "different file")
        self.assertEqual(self.snapshot(), before)
        target.unlink()
        with closing(sqlite3.connect(self.new / chats.STATE)) as db, db:
            db.execute("UPDATE threads SET cwd=? WHERE id=?", (str(self.target_workspace), EXISTING))
        self.assertIn("used by another target chat", self.invoke("apply"))
        self.assertFalse(target.exists())

    def test_bad_bundle_leaves_target_untouched(self):
        self.make_workspaces()
        self.invoke("export")
        copied = next((self.export / outputs.PAYLOAD).rglob(self.generated.name))
        data = copied.read_bytes()
        before = self.snapshot()
        copied.unlink()
        with self.assertRaisesRegex(chats.MigrationError, "Export file missing or changed"):
            self.invoke("apply")
        copied.write_bytes(data + b"!")
        with self.assertRaisesRegex(chats.MigrationError, "Export file missing or changed"):
            self.invoke("apply")
        copied.write_bytes(data)
        (self.export / outputs.MANIFEST).unlink()
        with self.assertRaisesRegex(chats.MigrationError, "Missing file manifest"):
            self.invoke("apply")
        self.assertEqual(self.snapshot(), before)

    def test_missing_source_and_new_workspace_setting(self):
        self.make_workspaces(copy_chats=True)
        alternate = self.new.parent / "New working folder"
        alternate.mkdir()
        with closing(sqlite3.connect(self.new / chats.STATE)) as db, db:
            db.execute("UPDATE threads SET cwd=? WHERE id=?", (str(alternate), OUTPUT_CHAT))
        self.seed_settings({self.owner_key: {OUTPUT_CHAT: str(alternate)}})
        self.invoke("export", "--outputs-only")
        self.assertIn("different history file or working folder", self.invoke("apply", "--same-chatgpt-account"))
        self.assertEqual(self.cwd(OUTPUT_CHAT), str(alternate))
        self.assertEqual(migration.read_json(self.new / projects.SETTINGS)[self.owner_key][OUTPUT_CHAT], str(alternate))
        self.export = self.root / "Missing source export"
        self.generated.unlink()
        self.generated.parent.rmdir()
        (self.workspace / "work" / "empty").rmdir()
        (self.workspace / "work").rmdir()
        self.workspace.rmdir()
        self.assertIn("Source folder missing", self.invoke("export", "--outputs-only"))
        self.target_workspace.rename(self.target_workspace.with_name("Saved workspace"))
        self.assertIn("source folder was missing", self.invoke("preview"))

    def test_new_pc_in_a_different_owner_scope(self):
        target = self.make_workspaces(copy_chats=True)
        (self.new / projects.SETTINGS).write_text(json.dumps({
            "electron-owner-value:other-state:another-user:workspace": True,
        }), encoding="utf-8")
        self.invoke("export", "--outputs-only")
        report = self.invoke("apply", "--same-chatgpt-account")
        self.assertIn("account or settings format could not be matched", report)
        self.assertTrue(target.is_file())
        settings = migration.read_json(self.new / projects.SETTINGS)
        self.assertNotIn(self.owner_key, settings)
        self.assertNotIn(outputs.OUTPUT_DIRS, settings)

    def test_legacy_export_and_repair_guidance(self):
        self.invoke("export")
        (self.export / outputs.MANIFEST).unlink()
        preview = self.invoke("preview", "--same-chatgpt-account")
        self.assertIn("files-only export", preview)
        self.assertIn("ChatGPT project folders to copy during apply: 1", preview)
        self.invoke("apply", "--same-chatgpt-account")
        self.assertTrue((self.new / migration.CLOUD_FOLDERS / CLOUD_PROJECT / "project-notes.md").is_file())
        with self.assertRaisesRegex(chats.MigrationError, "files-only export"):
            self.invoke("preview", "--outputs-only")

    def test_menu_accepts_quoted_paths_and_exits_after_preview(self):
        self.make_workspaces(copy_chats=True)
        self.export = self.root / "My copied files"
        self.invoke("export", "--outputs-only")
        before = self.snapshot()
        output = StringIO()
        with (patch.object(Path, "home", return_value=self.new.parent),
              patch.object(migration, "WINDOWS", True),
              patch.dict(os.environ, {"CODEX_HOME": str(self.new)}),
              patch("builtins.input", side_effect=["3", "2", f'"{self.export}"', "y", "n"]) as prompt,
              redirect_stdout(output)):
            self.assertEqual(migration.main([]), 0)
        self.assertEqual(len([call for call in prompt.call_args_list if "Apply" in call.args[0]]), 1)
        self.assertIn("Migration cancelled", output.getvalue())
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.target_workspace.exists())

    def test_reparse_point_cannot_redirect_copy(self):
        self.make_workspaces(copy_chats=True)
        self.invoke("export", "--outputs-only")
        outside = self.root / "outside"
        outside.mkdir()
        self.target_workspace.parent.mkdir(parents=True)
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(self.target_workspace), str(outside)],
                           check=True, capture_output=True)
        else:
            self.target_workspace.symlink_to(outside, target_is_directory=True)
        self.assertIn("reparse point", self.invoke("apply"))
        self.assertFalse(list(outside.iterdir()))

    def test_manifest_rejects_paths_outside_folder(self):
        for path in ("../other", "a/../../other", "/absolute", "C:/drive", "hidden:stream", "folder/NUL.txt"):
            with self.subTest(path=path), self.assertRaises(chats.MigrationError):
                work_files.safe_relative(path)


if __name__ == "__main__":
    unittest.main()
