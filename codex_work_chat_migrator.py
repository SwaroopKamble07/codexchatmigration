#!/usr/bin/env python3
"""Import local Work Desktop chats from a copied Codex export.

Requires Python 3.9 or newer. Python 3.14 has built-in Zstandard support.
On older Python, install "zstandard".
Preview is the default. Apply requires a fully closed target app and backs up
both target databases before importing. Keep the original export as a backup.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from io import BufferedReader
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile


STATE = "state_5.sqlite"
HISTORY = "thread_history_1.sqlite"
HISTORY_TABLES = (
    "thread_turns", "thread_items", "thread_realtime_items",
    "thread_history_projection_state",
)
ACTIVE_WORK = "archived=0 AND originator='codex_work_desktop' AND thread_source='user' AND source='vscode'"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
ROLLOUT_PATTERN = re.compile(
    rf"rollout-(\d{{4}})-(\d{{2}})-(\d{{2}})T\d{{2}}-\d{{2}}-\d{{2}}-"
    rf"({UUID})(?:_({UUID}))?\.jsonl(?:\.zst)?",
    re.IGNORECASE,
)


class MigrationError(Exception):
    """An export or target condition that needs attention."""


@dataclass(frozen=True)
class Rollout:
    path: Path
    name: str
    directory: str
    date: tuple[str, str, str]
    thread_id: str
    rollout_id: str

    @property
    def compressed(self) -> bool:
        return self.path.suffix.casefold() == ".zst"

    def logical_target(self, home: Path) -> Path:
        folder = home / self.directory
        if self.directory == "sessions":
            folder = folder.joinpath(*self.date)
        return folder / self.name


@dataclass(frozen=True)
class Inspected:
    digest: str
    size: int
    parent_id: str | None
    parent_offset: int
    parent_ordinal: int


@dataclass
class ImportChat:
    state: dict
    lineage: list[Rollout]

    @property
    def rollout(self) -> Rollout:
        return self.lineage[0]


def connect(path: Path, writable: bool = False) -> sqlite3.Connection:
    if not path.is_file():
        raise MigrationError(f"Database file is missing: {path}")
    uri = path.resolve().as_uri() + ("?mode=rw" if writable else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA trusted_schema=OFF")
    return conn


def identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def table_info(conn: sqlite3.Connection, table: str) -> dict:
    info = conn.execute(f"PRAGMA table_info({identifier(table)})").fetchall()
    if not info:
        raise MigrationError(f"Database table is missing: {table}")
    return {row["name"]: row for row in info}


def compatible_columns(source: sqlite3.Connection, target: sqlite3.Connection, table: str) -> list[str]:
    before = table_info(source, table)
    after = table_info(target, table)
    # Older Work builds lack this sidebar relationship. Turn and item
    # history still comes from the original rollout and its history tables.
    optional = {"attached_thread_parent_id"} if table == "threads" else set()
    missing = sorted(before.keys() - after.keys() - optional)
    if missing:
        raise MigrationError(f"Target {table} is missing source columns: {', '.join(missing)}.")
    mismatched = sorted(
        name for name in before.keys() & after.keys()
        if before[name]["pk"] != after[name]["pk"]
        or before[name]["type"].upper() != after[name]["type"].upper()
    )
    if mismatched:
        raise MigrationError(f"Source and target {table} have different column definitions: {', '.join(mismatched)}.")
    required = sorted(
        name for name, row in after.items()
        if name not in before and row["notnull"] and row["dflt_value"] is None
    )
    if required:
        raise MigrationError(f"Target {table} requires columns missing from the export: {', '.join(required)}.")
    return [name for name in before if name in after]


def parse_rollout(path: Path, directory: str) -> Rollout | None:
    match = ROLLOUT_PATTERN.fullmatch(path.name)
    if not match:
        return None
    year, month, day, thread_id, rollout_id = match.groups()
    name = rollout_basename(path.name)
    return Rollout(path, name, directory, (year, month, day), thread_id.lower(),
                   (rollout_id or thread_id).lower())


def rollout_basename(path: str) -> str:
    name = PureWindowsPath(path).name
    return name[:-4] if name.casefold().endswith(".zst") else name


def inventory(sessions: Path) -> dict[str, Rollout]:
    if not sessions.is_dir():
        raise MigrationError(f"Session directory is missing: {sessions}")
    files: dict[str, Rollout] = {}
    for folder, dirname in ((sessions, "sessions"), (sessions.parent / "archived_sessions", "archived_sessions")):
        for path in sorted(folder.rglob("rollout-*.jsonl*")):
            rollout = parse_rollout(path, dirname)
            if not rollout or not path.is_file():
                continue
            key = rollout.name.casefold()
            previous = files.get(key)
            if previous and rollout.compressed == previous.compressed:
                raise MigrationError(f"More than one copy of {path.name} is in the export.")
            if not previous or not rollout.compressed:
                files[key] = rollout
    return files


def compressed_opener():
    try:
        from compression import zstd
    except ImportError:
        try:
            import zstandard
        except ImportError:
            return None
        return lambda path, mode: BufferedReader(zstandard.open(path, mode))
    return zstd.open


def inspect_rollout(rollout: Rollout, open_compressed) -> Inspected:
    opener = open_compressed if rollout.compressed else open
    if opener is None:
        raise MigrationError("Install Zstandard support with: py -3 -m pip install zstandard")
    try:
        with opener(rollout.path, "rb") as stream:
            first = stream.readline()
            record = json.loads(first)
            if record.get("type") != "session_meta":
                raise ValueError("first record is not session metadata")
            meta = record["payload"]
            if meta.get("id", "").casefold() != rollout.thread_id:
                raise ValueError("thread ID in the file does not match its filename")
            base = meta.get("history_base")
            parent_id = base["thread_id"].casefold() if base else None
            parent_offset = int(base["end_byte_offset"]) if base else 0
            parent_ordinal = int(base["end_ordinal_exclusive"]) if base else 0
            if base and (not re.fullmatch(UUID, parent_id) or parent_offset <= 0 or parent_ordinal <= 0):
                raise ValueError("invalid history prefix")
            digest = hashlib.sha256(first)
            size = len(first)
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
            return Inspected(digest.hexdigest(), size, parent_id, parent_offset, parent_ordinal)
    except Exception as exc:
        detail = str(exc) or type(exc).__name__
        raise MigrationError(f"Cannot validate {rollout.path.name}: {detail}") from exc


def lineage_for(
    rollout: Rollout, by_id: dict, projections: dict, inspected: dict, open_compressed,
) -> list[Rollout]:
    lineage = []
    visited = set()
    required_offset = required_ordinal = 0
    while True:
        rollout_id = rollout.rollout_id
        if rollout_id in visited:
            raise MigrationError(f"History references form a loop at {rollout_id}.")
        visited.add(rollout_id)
        if rollout not in inspected:
            inspected[rollout] = inspect_rollout(rollout, open_compressed)
        info = inspected[rollout]
        projection = projections.get(rollout_id)
        if projection is None:
            raise MigrationError(f"No saved history checkpoint for {rollout_id}.")
        offset, ordinal = projection
        if not 0 < offset <= info.size or offset < required_offset or ordinal < required_ordinal:
            raise MigrationError(f"Saved history and rollout bytes disagree for {rollout_id}.")
        lineage.append(rollout)
        if info.parent_id is None:
            return lineage
        required_offset, required_ordinal = info.parent_offset, info.parent_ordinal
        parents = by_id.get(info.parent_id, [])
        if len(parents) != 1:
            raise MigrationError(f"Expected one original history prefix for {info.parent_id}; found {len(parents)}.")
        rollout = parents[0]


def ensure_app_closed() -> None:
    if sys.platform != "win32":
        return
    for executable in ("ChatGPT.exe", "Codex.exe"):
        result = subprocess.run(
            ["tasklist.exe", "/FI", f"IMAGENAME eq {executable}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, errors="replace", timeout=15,
        )
        if result.returncode:
            raise MigrationError("Could not check whether ChatGPT is running.")
        if f'"{executable.casefold()}"' in result.stdout.casefold():
            raise MigrationError("Fully quit ChatGPT and any Codex processes before applying.")


def stage_files(
    rollouts: set[Rollout], inspected: dict, home: Path, staging: Path, open_compressed,
) -> dict[Path, Path]:
    pending = {}
    for rollout in sorted(rollouts, key=lambda item: item.name):
        logical = rollout.logical_target(home)
        if not logical.resolve().is_relative_to(home):
            raise MigrationError(f"The target location is outside the Codex folder: {logical}")
        compressed = logical.with_suffix(".jsonl.zst")
        found = next((p for p in (logical, compressed) if p.exists()), None)
        if found:
            if found.is_symlink() or not found.is_file():
                raise MigrationError(f"The target rollout is not a regular file: {found}")
            target = parse_rollout(found, rollout.directory)
            if inspect_rollout(target, open_compressed).digest != inspected[rollout].digest:
                raise MigrationError(f"The target already has different bytes for {rollout.name}.")
            continue
        dest = compressed if rollout.compressed else logical
        temp = staging / dest.name
        shutil.copyfile(rollout.path, temp)
        staged = parse_rollout(temp, rollout.directory)
        if inspect_rollout(staged, open_compressed).digest != inspected[rollout].digest:
            raise MigrationError(f"The source rollout changed during copy: {rollout.name}")
        with temp.open("r+b") as stream:
            os.fsync(stream.fileno())
        pending[dest] = temp
    return pending


def save_backups(home: Path) -> Path:
    backups = home / "migration-backups"
    backups.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = backups / f"work-chat-import-{stamp}"
    backup.mkdir()
    for name in (STATE, HISTORY):
        with closing(connect(home / name)) as source, closing(sqlite3.connect(backup / name)) as dest:
            source.backup(dest)
            result = dest.execute("PRAGMA quick_check").fetchone()
            if result[0] != "ok":
                raise MigrationError(f"The backup failed its integrity check: {name}")
    return backup


@contextmanager
def rollback_journals(conn: sqlite3.Connection):
    # SQLite can commit both attached files together using rollback journals.
    saved = {}
    try:
        for schema in ("main", "hist"):
            saved[schema] = conn.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0]
            if conn.execute(f"PRAGMA {schema}.journal_mode=DELETE").fetchone()[0] != "delete":
                raise MigrationError("Could not get exclusive access. Fully quit ChatGPT and Codex.")
            conn.execute(f"PRAGMA {schema}.synchronous=FULL")
        yield
    finally:
        if conn.in_transaction:
            conn.rollback()
        for schema, mode in saved.items():
            if mode == "wal":
                try:
                    conn.execute(f"PRAGMA {schema}.journal_mode=WAL")
                except sqlite3.Error:
                    print(f"Could not restore WAL mode for {schema}.", file=sys.stderr)


def insert_sql(schema: str, table: str, columns: list[str]) -> str:
    names = ", ".join(map(identifier, columns))
    values = ", ".join("?" for _ in columns)
    return f"INSERT INTO {schema}.{table} ({names}) VALUES ({values})"


def apply(
    chats: list[ImportChat], inspected: dict, history: sqlite3.Connection,
    columns: dict[str, list[str]], home: Path, open_compressed,
) -> Path:
    ensure_app_closed()
    rollouts = {rollout for chat in chats for rollout in chat.lineage}
    with tempfile.TemporaryDirectory(prefix=".work-chat-import-", dir=home) as tmp:
        pending = stage_files(rollouts, inspected, home, Path(tmp), open_compressed)
        ensure_app_closed()
        backup = save_backups(home)
        print(f"Backup: {backup}", flush=True)
        with closing(connect(home / STATE, writable=True)) as target:
            target.execute("ATTACH DATABASE ? AS hist", ((home / HISTORY).as_uri() + "?mode=rw",))
            target.execute("PRAGMA foreign_keys=ON")
            with rollback_journals(target):
                target.execute("BEGIN EXCLUSIVE")
                target.execute("SELECT count(*) FROM hist.sqlite_schema")
                created = []
                commit_started = False
                try:
                    chat_ids = {chat.state["id"] for chat in chats}
                    for chat in chats:
                        row = chat.state.copy()
                        thread_id = row["id"]
                        if target.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone():
                            raise MigrationError(f"Target changed after preview. Run again to skip {thread_id}.")
                        row["rollout_path"] = str(chat.rollout.logical_target(home))
                        for field, table in (("project_id", "projects"), ("thread_section_id", "thread_sections")):
                            value = row.get(field)
                            if value and not target.execute(f"SELECT 1 FROM {table} WHERE id=?", (value,)).fetchone():
                                row[field] = None
                                if field == "thread_section_id":
                                    row["section_position"] = row["section_entered_at_ms"] = None
                        parent_id = row.get("attached_thread_parent_id")
                        if parent_id and parent_id not in chat_ids and not target.execute(
                            "SELECT 1 FROM threads WHERE id=?", (parent_id,)
                        ).fetchone():
                            row["attached_thread_parent_id"] = None
                        target.execute(insert_sql("main", "threads", columns["threads"]),
                                       [row[col] for col in columns["threads"]])
                    for rollout in sorted(rollouts, key=lambda item: item.rollout_id):
                        copy_projection(rollout.rollout_id, history, target, columns)
                    for dest, temp in pending.items():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        # Both operations are atomic and fail if the destination exists.
                        if sys.platform == "win32":
                            temp.rename(dest)
                        else:
                            os.link(temp, dest)
                        created.append(dest)
                    commit_started = True
                    target.commit()
                except BaseException:
                    if target.in_transaction:
                        target.rollback()
                        commit_started = False
                    if not commit_started:
                        for dest in created:
                            dest.unlink(missing_ok=True)
                    raise
    return backup


def copy_projection(rollout_id, source, target, columns) -> None:
    projection = "thread_history_projection_state"
    query = "SELECT next_rollout_byte_offset, next_rollout_ordinal FROM {} WHERE thread_id=?"
    base = source.execute(query.format(projection), (rollout_id,)).fetchone()
    existing = target.execute(query.format(f"hist.{projection}"), (rollout_id,)).fetchone()
    if existing:
        if tuple(existing) != tuple(base):
            raise MigrationError(f"The target has a different saved history checkpoint for {rollout_id}.")
        return
    for table in HISTORY_TABLES:
        cols = columns[table]
        names = ", ".join(map(identifier, cols))
        rows = source.execute(f"SELECT {names} FROM {table} WHERE thread_id=?", (rollout_id,))
        target.executemany(insert_sql("hist", table, cols), rows)


def main(argv=None, *, planned_ids=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-dir", type=Path, required=True, help="copied sessions directory")
    parser.add_argument("--source-state", type=Path, required=True, help="copied state_5.sqlite")
    parser.add_argument("--source-history", type=Path, required=True, help="copied thread_history_1.sqlite")
    parser.add_argument("--codex-home", type=Path,
                        default=Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"))
    parser.add_argument("--limit", type=int, help="maximum chats to import, newest first")
    parser.add_argument("--compressed-only", action="store_true", help="select chats with compressed originals")
    parser.add_argument("--apply", action="store_true", help="run the planned import")
    parser.add_argument("--i-understand-this-is-unsupported", action="store_true")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.apply and not args.i_understand_this_is_unsupported:
        parser.error("--apply requires --i-understand-this-is-unsupported")
    home = args.codex_home.expanduser().resolve()
    if args.apply:
        ensure_app_closed()
    files = inventory(args.session_dir.expanduser().resolve())
    compressed = sum(r.compressed for r in files.values())
    print(f"Found {compressed} compressed and {len(files) - compressed} plain original rollouts.", flush=True)
    by_id: dict[str, list[Rollout]] = {}
    for rollout in files.values():
        by_id.setdefault(rollout.rollout_id, []).append(rollout)
    open_compressed = compressed_opener()
    if open_compressed is None and compressed:
        raise MigrationError("Install Zstandard support with: py -3 -m pip install zstandard")
    with (
        closing(connect(args.source_state)) as source,
        closing(connect(args.source_history)) as history,
        closing(connect(home / STATE)) as target,
        closing(connect(home / HISTORY)) as target_history,
    ):
        if any(
            before.samefile(home / after) for before, after in (
                (args.source_state, STATE), (args.source_history, HISTORY)
            )
        ):
            raise MigrationError("Point the source options at the export copies on the new PC.")
        columns = {"threads": compatible_columns(source, target, "threads")}
        columns.update({table: compatible_columns(history, target_history, table) for table in HISTORY_TABLES})
        work = source.execute(f"SELECT * FROM threads WHERE {ACTIVE_WORK} ORDER BY updated_at DESC, id").fetchall()
        existing = {row["id"] for row in target.execute("SELECT id FROM threads")}
        projections = {
            row["thread_id"].casefold(): (row["next_rollout_byte_offset"], row["next_rollout_ordinal"])
            for row in history.execute("SELECT * FROM thread_history_projection_state")
        }
        chats = []
        inspected = {}
        count = Counter()
        for row in work:
            thread_id = row["id"]
            if thread_id in existing:
                count["already present"] += 1
                continue
            name = rollout_basename(row["rollout_path"])
            rollout = files.get(name.casefold())
            if not rollout or rollout.thread_id != thread_id.casefold():
                print(f"SKIP {thread_id}  Original rollout is missing from the export.")
                count["missing"] += 1
                continue
            try:
                lineage = lineage_for(rollout, by_id, projections, inspected, open_compressed)
            except MigrationError as exc:
                print(f"SKIP {thread_id}  {exc}")
                count["failed validation"] += 1
                continue
            chats.append(ImportChat(dict(row), lineage))
            count["compressed" if rollout.compressed else "plain"] += 1
        print(f"Work chats in source: {len(work)}. Already present: {count['already present']}.")
        print(f"Ready to import: {len(chats)} ({count['compressed']} compressed, {count['plain']} plain). "
              f"Missing original: {count['missing']}. Failed validation: {count['failed validation']}.")
        eligible = [chat for chat in chats if chat.rollout.compressed] if args.compressed_only else chats
        selected = eligible[:args.limit]
        if "attached_thread_parent_id" not in columns["threads"]:
            linked_count = sum(bool(chat.state.get("attached_thread_parent_id")) for chat in selected)
            if linked_count:
                print(f"Sidebar grouping may differ for {linked_count} side chat(s) on this older app version.")
        if args.limit is not None or args.compressed_only:
            print(f"Selected newest {len(selected)} chat(s) for this run.")
            for chat in selected:
                print(f"IMPORT {chat.state['id']}  {(chat.state.get('name') or chat.state['title'])[:100]}")
        if planned_ids is not None:
            planned_ids.update(chat.state["id"] for chat in selected)
        if args.apply and selected:
            target.close()
            target_history.close()
            apply(selected, inspected, history, columns, home, open_compressed)
            print(f"Imported {len(selected)} Work chat(s).")
        elif not args.apply:
            print("Preview only. No chats were imported.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (MigrationError, sqlite3.Error, OSError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2)
