"""Unit tests for the platform-neutral Codex session migrator."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import codex_session_migrator as migrator


class MigratorTests(unittest.TestCase):
    def write_rollout(self, directory: Path, name: str = "rollout-example.jsonl") -> Path:
        path = directory / name
        events = [
            {
                "type": "session_meta",
                "timestamp": "2026-09-17T10:00:00Z",
                "payload": {
                    "id": "session-1",
                    "timestamp": "2026-09-17T10:00:00Z",
                    "source": "desktop",
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-09-17T10:01:00Z",
                "payload": {"role": "user", "content": "A useful first prompt"},
            },
        ]
        path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return path

    def create_state_database(self, path: Path, rollout_path: str | None = None) -> None:
        columns = sorted(migrator.REQUIRED_COLUMNS)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE threads (" + ", ".join(f'"{column}" TEXT' for column in columns) + ")")
            if rollout_path is not None:
                values = {column: None for column in columns}
                values["id"] = "session-1"
                values["rollout_path"] = rollout_path
                conn.execute(
                    "INSERT INTO threads (" + ", ".join(f'"{column}"' for column in columns) + ") VALUES ("
                    + ", ".join("?" for _ in columns) + ")",
                    [values[column] for column in columns],
                )

    def create_history_database(self, path: Path, rollout_size: int | None = None) -> None:
        with closing(sqlite3.connect(path)) as conn, conn:
            for table in migrator.HISTORY_TABLES:
                if table == "thread_history_projection_state":
                    conn.execute(
                        "CREATE TABLE thread_history_projection_state "
                        "(thread_id TEXT, next_rollout_byte_offset INTEGER)"
                    )
                    if rollout_size is not None:
                        conn.execute(
                            "INSERT INTO thread_history_projection_state VALUES (?, ?)",
                            ("session-1", rollout_size),
                        )
                else:
                    conn.execute(f'CREATE TABLE "{table}" (thread_id TEXT)')
                    if rollout_size is not None:
                        conn.execute(f'INSERT INTO "{table}" VALUES (?)', ("session-1",))

    def test_read_rollout_extracts_metadata_and_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollout = migrator.read_rollout(self.write_rollout(Path(tmp)))

        self.assertEqual(rollout.session_id, "session-1")
        self.assertEqual(rollout.title, "A useful first prompt")
        self.assertEqual(rollout.source, "desktop")
        self.assertLess(rollout.created_ms, rollout.updated_ms)

    def test_rollout_filename_accepts_windows_and_posix_paths(self) -> None:
        self.assertEqual(
            migrator.rollout_filename(r"C:\\Users\\Ada\\.codex\\sessions\\rollout-windows.jsonl"),
            "rollout-windows.jsonl",
        )
        self.assertEqual(
            migrator.rollout_filename("/home/ada/.codex/sessions/rollout-posix.jsonl"),
            "rollout-posix.jsonl",
        )

    def test_app_running_check_uses_each_target_platform_command(self) -> None:
        with patch.object(migrator.platform, "system", return_value="Windows"), patch.object(
            migrator.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout='"ChatGPT.exe","100"'),
        ) as run:
            self.assertTrue(migrator.app_is_running())
            self.assertEqual(run.call_args.args[0][0], "tasklist")

        with patch.object(migrator.platform, "system", return_value="Linux"), patch.object(
            migrator.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=1, stdout=""),
        ) as run:
            self.assertFalse(migrator.app_is_running())
            self.assertEqual(run.call_args.args[0][0], "pgrep")

    def test_app_running_check_rejects_unknown_target(self) -> None:
        with patch.object(migrator.platform, "system", return_value="Plan9"):
            with self.assertRaisesRegex(migrator.MigrationError, "unsupported target operating system"):
                migrator.app_is_running()

    def test_source_snapshot_accepts_windows_source_paths_on_a_posix_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            rollout_path = self.write_rollout(directory)
            rollout = migrator.read_rollout(rollout_path)
            source_state = directory / "source-state.sqlite"
            target_state = directory / "target-state.sqlite"
            source_history = directory / "source-history.sqlite"
            target_history = directory / "target-history.sqlite"

            self.create_state_database(source_state, r"C:\\Users\\Ada\\.codex\\sessions\\rollout-example.jsonl")
            self.create_state_database(target_state)
            self.create_history_database(source_history, rollout_path.stat().st_size)
            self.create_history_database(target_history)

            rows, history = migrator.source_snapshot(
                source_state, source_history, target_state, target_history, [rollout]
            )

        self.assertEqual(rows["session-1"]["rollout_path"], r"C:\\Users\\Ada\\.codex\\sessions\\rollout-example.jsonl")
        self.assertEqual(len(history["thread_turns"][1]), 1)


if __name__ == "__main__":
    unittest.main()
