"""Integration checks for the Windows Work migration commands."""

from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import codex_work_chat_migrator as chats
import work_migration as migration
import work_project_restorer as projects


PARENT = "00000000-0000-4000-8000-000000000001"
CLOUD_CHAT = "00000000-0000-4000-8000-000000000002"
FOLDER_CHAT = "00000000-0000-4000-8000-000000000003"
EXISTING = "00000000-0000-4000-8000-000000000004"
CLOUD_PROJECT = "g-p-00000000000000000000000000000001"
FOLDER_PROJECT = "local-project"
ITEM_TABLES = "thread_turns", "thread_items", "thread_realtime_items"


@unittest.skipUnless(sys.platform == "win32", "The Work workflow uses Windows project paths.")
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
                    source TEXT, rollout_path TEXT, updated_at INTEGER, title TEXT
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
            for thread, path in ((CLOUD_CHAT, self.cloud_rollout), (FOLDER_CHAT, folder_rollout)):
                db.execute("INSERT INTO threads VALUES (?,0,'codex_work_desktop','user','vscode',?,1,'Demo')",
                           (thread, str(path)))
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
        with patch.object(Path, "home", return_value=home.parent), redirect_stdout(output):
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


if __name__ == "__main__":
    unittest.main()
