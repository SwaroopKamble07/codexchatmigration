#!/usr/bin/env python3
"""Safely register legacy Codex rollout JSONL files in Codex Desktop history.

This is an *unofficial* compatibility tool.  It intentionally performs no
automatic migration: preview is the default, and apply requires an explicit
acknowledgement. It imports only missing matching thread and paginated-history
rows; it never alters an existing thread or rollout.

Run `python3 codex_session_migrator.py --help` for usage.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path, PureWindowsPath
import platform
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from typing import Any


REQUIRED_COLUMNS = {
    "id", "rollout_path", "created_at", "updated_at", "source",
    "model_provider", "cwd", "title", "sandbox_policy", "approval_mode",
    "has_user_event", "archived", "cli_version", "first_user_message",
    "memory_mode", "created_at_ms", "updated_at_ms", "thread_source",
    "preview", "recency_at", "recency_at_ms", "history_mode", "originator",
}
HISTORY_TABLES = ("thread_turns", "thread_items", "thread_history_projection_state", "thread_realtime_items")


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Rollout:
    path: Path
    session_id: str
    created_ms: int
    updated_ms: int
    source: str
    provider: str
    cwd: str
    title: str
    cli_version: str
    thread_source: str
    history_mode: str
    originator: str
    digest: str


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def parse_time(value: str) -> int:
    try:
        return int(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except (TypeError, ValueError) as exc:
        raise MigrationError(f"invalid RFC-3339 timestamp: {value!r}") from exc


def text_from_message(payload: dict[str, Any]) -> str:
    """Extract a displayable first user prompt across known rollout shapes."""
    if payload.get("role") != "user":
        return ""
    content = payload.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts).strip()
    return ""


def read_rollout(path: Path) -> Rollout:
    meta: dict[str, Any] | None = None
    first_prompt = ""
    last_timestamp = ""
    with path.open(encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise MigrationError(f"{path.name}:{number} is not valid JSONL") from exc
            if not isinstance(event, dict):
                raise MigrationError(f"{path.name}:{number} is not a JSON object")
            timestamp = event.get("timestamp")
            if isinstance(timestamp, str):
                last_timestamp = timestamp
            payload = event.get("payload")
            if event.get("type") == "session_meta" and isinstance(payload, dict):
                if meta is None:
                    meta = payload
                else:
                    previous_id = meta.get("session_id") or meta.get("id")
                    current_id = payload.get("session_id") or payload.get("id")
                    if previous_id != current_id:
                        raise MigrationError(f"{path.name} contains conflicting session_meta events")
                    # Continuation rollouts may embed the original metadata
                    # after their own. Prefer the canonical metadata whose
                    # event id is the thread/session id.
                    if payload.get("id") == current_id:
                        meta = payload
            if event.get("type") == "response_item" and isinstance(payload, dict) and not first_prompt:
                candidate = text_from_message(payload)
                # Desktop stores injected runtime context as a `user` message
                # before the human's first prompt.  Those messages begin with
                # an XML-like context envelope and must not become the title.
                if candidate and not candidate.lstrip().startswith("<"):
                    first_prompt = candidate
    if meta is None:
        raise MigrationError(f"{path.name} has no session_meta event")
    session_id = meta.get("session_id") or meta.get("id")
    created = meta.get("timestamp")
    if not isinstance(session_id, str) or not session_id:
        raise MigrationError(f"{path.name} has no session_id")
    if not isinstance(created, str) or not last_timestamp:
        raise MigrationError(f"{path.name} is missing timestamps")
    # Keep titles short and single-line so a malformed transcript cannot make
    # the sidebar unusable. The full prompt remains in the untouched rollout.
    title = " ".join(first_prompt.split())[:240] or "Imported legacy Codex session"
    return Rollout(
        path=path.resolve(), session_id=session_id, created_ms=parse_time(created),
        updated_ms=parse_time(last_timestamp), source=str(meta.get("source") or "legacy"),
        provider=str(meta.get("model_provider") or "openai"), cwd=str(meta.get("cwd") or ""),
        title=title, cli_version=str(meta.get("cli_version") or ""),
        thread_source=str(meta.get("thread_source") or "user"),
        history_mode=str(meta.get("history_mode") or "paginated"),
        originator=str(meta.get("originator") or "Codex Desktop"), digest=sha256(path),
    )


def app_is_running() -> bool:
    """Do not write while the target machine's desktop app may hold SQLite locks."""
    system = platform.system()
    if system == "Windows":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq ChatGPT.exe", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError as exc:
            raise MigrationError("cannot check whether ChatGPT is running on Windows; refusing to apply") from exc
        if result.returncode != 0:
            raise MigrationError("could not check whether ChatGPT is running; refusing to apply")
        return "chatgpt.exe" in result.stdout.lower()
    if system in {"Darwin", "Linux"}:
        try:
            # The executable is normally ChatGPT on macOS and may be lower-case
            # on Linux distributions. Check both spellings without relying on
            # the source platform.
            result = subprocess.run(
                ["pgrep", "-x", "-f", "^(ChatGPT|chatgpt)$"],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError as exc:
            raise MigrationError(
                f"cannot check whether ChatGPT is running on {system}; refusing to apply"
            ) from exc
        return result.returncode == 0
    raise MigrationError(f"unsupported target operating system: {system}")


def expected_schema(conn: sqlite3.Connection) -> None:
    names = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
    missing = REQUIRED_COLUMNS - names
    if missing:
        raise MigrationError("unsupported state_5.sqlite schema; missing: " + ", ".join(sorted(missing)))
    result = conn.execute("PRAGMA integrity_check").fetchone()
    if result is None or result[0] != "ok":
        raise MigrationError("state_5.sqlite integrity check failed")


def expected_history_schema(conn: sqlite3.Connection) -> None:
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    missing = set(HISTORY_TABLES) - present
    if missing:
        raise MigrationError("unsupported thread-history schema; missing: " + ", ".join(sorted(missing)))
    result = conn.execute("PRAGMA integrity_check").fetchone()
    if result is None or result[0] != "ok":
        raise MigrationError("thread_history_1.sqlite integrity check failed")


def readonly_connection(path: Path) -> sqlite3.Connection:
    # immutable=1 prevents SQLite from creating journal sidecars beside the
    # source copies while they are used only as migration input.
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def rollout_filename(stored_path: Any) -> str:
    """Return a rollout filename from either Windows or POSIX stored paths."""
    # PureWindowsPath accepts both backslashes and forward slashes, unlike the
    # host-native Path parser when the source and target operating systems differ.
    return PureWindowsPath(str(stored_path)).name


def source_snapshot(state_path: Path, history_path: Path, target_state_path: Path, target_history_path: Path, rollouts: list[Rollout]) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[list[str], list[tuple[Any, ...]]]]]:
    """Read exact source thread/history rows, refusing any schema drift."""
    if not state_path.is_file() or not history_path.is_file():
        raise MigrationError("both --source-state and --source-history must name readable SQLite files")
    ids = tuple(r.session_id for r in rollouts)
    marks = ",".join("?" for _ in ids)
    with closing(readonly_connection(state_path)) as source_state, \
         closing(readonly_connection(history_path)) as source_history, \
         closing(readonly_connection(target_state_path)) as target_state, \
         closing(readonly_connection(target_history_path)) as target_history:
        expected_schema(source_state)
        expected_history_schema(source_history)
        expected_schema(target_state)
        expected_history_schema(target_history)
        if table_columns(source_state, "threads") != table_columns(target_state, "threads"):
            raise MigrationError("source and target thread schemas differ; refusing to guess a conversion")
        for table in HISTORY_TABLES:
            if table_columns(source_history, table) != table_columns(target_history, table):
                raise MigrationError(f"source and target {table} schemas differ; refusing to guess a conversion")
        cols = table_columns(source_state, "threads")
        rows = source_state.execute(f"SELECT * FROM threads WHERE id IN ({marks})", ids).fetchall()
        state_rows = {row[cols.index("id")]: dict(zip(cols, row)) for row in rows}
        missing = set(ids) - set(state_rows)
        if missing:
            raise MigrationError("source state database lacks: " + ", ".join(sorted(missing)))
        mismatched = [r.session_id for r in rollouts if rollout_filename(state_rows[r.session_id]["rollout_path"]) != r.path.name]
        if mismatched:
            raise MigrationError("selected rollout is not the source database's canonical transcript: " + ", ".join(mismatched))
        history: dict[str, tuple[list[str], list[tuple[Any, ...]]]] = {}
        sizes = {r.session_id: r.path.stat().st_size for r in rollouts}
        for table in HISTORY_TABLES:
            cols = table_columns(source_history, table)
            rows = source_history.execute(f"SELECT * FROM {table} WHERE thread_id IN ({marks})", ids).fetchall()
            history[table] = (cols, rows)
        projection_cols, projection_rows = history["thread_history_projection_state"]
        offsets = {row[projection_cols.index("thread_id")]: row[projection_cols.index("next_rollout_byte_offset")] for row in projection_rows}
        if set(offsets) != set(ids):
            raise MigrationError("source history projection is incomplete for at least one selected thread")
        bad = [thread_id for thread_id, offset in offsets.items() if offset != sizes[thread_id]]
        if bad:
            raise MigrationError("rollout bytes differ from the source history projection: " + ", ".join(bad))
    return state_rows, history


def candidates(session_dir: Path) -> list[Rollout]:
    if not session_dir.is_dir():
        raise MigrationError(f"session directory does not exist: {session_dir}")
    grouped: dict[str, list[Rollout]] = {}
    for path in sorted(session_dir.rglob("rollout-*.jsonl")):
        rollout = read_rollout(path)
        grouped.setdefault(rollout.session_id, []).append(rollout)
    if not grouped:
        raise MigrationError(f"no rollout-*.jsonl files found under {session_dir}")
    # A resumed session can leave several prefix rollouts with one ID. The
    # canonical file is normally the largest cumulative transcript. The source
    # database check below requires an exact filename and byte-size match.
    return [max(versions, key=lambda r: r.path.stat().st_size) for versions in grouped.values()]


def existing_ids(conn: sqlite3.Connection, rollouts: list[Rollout]) -> set[str]:
    ids = set()
    for rollout in rollouts:
        row = conn.execute("SELECT id FROM threads WHERE id = ?", (rollout.session_id,)).fetchone()
        if row:
            ids.add(rollout.session_id)
    return ids


def backup(codex_home: Path, db_paths: list[Path]) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    destination = codex_home / "migration-backups" / f"legacy-session-import-{stamp}"
    destination.mkdir(parents=True, exist_ok=False)
    # Copy SQLite sidecars too. They may exist if the app was recently closed.
    for db_path in db_paths:
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(db_path) + suffix)
            if source.exists():
                shutil.copy2(source, destination / source.name)
    return destination


def plan(db_path: Path, rollouts: list[Rollout]) -> tuple[list[Rollout], list[Rollout]]:
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        expected_schema(conn)
        present = existing_ids(conn, rollouts)
    return [r for r in rollouts if r.session_id not in present], [r for r in rollouts if r.session_id in present]


def copy_rows(conn: sqlite3.Connection, schema: str, table: str, columns: list[str], rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        return
    quoted = ", ".join(f'"{column}"' for column in columns)
    marks = ", ".join("?" for _ in columns)
    conn.executemany(f'INSERT INTO {schema}."{table}" ({quoted}) VALUES ({marks})', rows)


def apply(codex_home: Path, db_path: Path, history_path: Path, proposed: list[Rollout], source_rows: dict[str, dict[str, Any]], source_history: dict[str, tuple[list[str], list[tuple[Any, ...]]]]) -> Path:
    if app_is_running():
        raise MigrationError("ChatGPT is running. Quit it completely, then rerun apply.")
    backup_dir = backup(codex_home, [db_path, history_path])
    try:
        with sqlite3.connect(db_path) as conn:
            expected_schema(conn)
            conn.execute("ATTACH DATABASE ? AS history", (str(history_path),))
            conn.execute("BEGIN IMMEDIATE")
            # Recheck under the write lock, so concurrent imports cannot create duplicates.
            existing = existing_ids(conn, proposed)
            for rollout in proposed:
                if rollout.session_id not in existing:
                    if sha256(rollout.path) != rollout.digest:
                        raise MigrationError(f"rollout changed since preview: {rollout.path}")
                    values = source_rows[rollout.session_id].copy()
                    values["rollout_path"] = str(rollout.path)
                    columns = list(values)
                    quoted = ", ".join(f'"{column}"' for column in columns)
                    marks = ", ".join("?" for _ in columns)
                    conn.execute(f'INSERT INTO threads ({quoted}) VALUES ({marks})', tuple(values[c] for c in columns))
            imported_ids = {r.session_id for r in proposed if r.session_id not in existing}
            for table, (columns, rows) in source_history.items():
                thread_index = columns.index("thread_id")
                copy_rows(conn, "history", table, columns, [row for row in rows if row[thread_index] in imported_ids])
            conn.commit()
    except Exception:
        # Preserve the backup and leave an explicit recovery point on any error.
        raise
    return backup_dir


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path, default=Path.home() / ".codex")
    parser.add_argument("--session-dir", type=Path,
                        help="directory containing rollout JSONL files (default: <codex-home>/sessions)")
    parser.add_argument("--apply", action="store_true", help="insert only missing thread rows")
    parser.add_argument("--source-state", type=Path, help="read-only state_5.sqlite copied from the source machine")
    parser.add_argument("--source-history", type=Path, help="read-only thread_history_1.sqlite copied from the source machine")
    parser.add_argument("--i-understand-this-is-unsupported", action="store_true",
                        help="required together with --apply")
    args = parser.parse_args()
    codex_home = args.codex_home.expanduser().resolve()
    db_path = codex_home / "state_5.sqlite"
    session_dir = (args.session_dir or codex_home / "sessions").expanduser().resolve()
    if not db_path.is_file():
        raise MigrationError(f"Codex state database not found: {db_path}")
    if args.apply and not args.i_understand_this_is_unsupported:
        raise MigrationError("--apply requires --i-understand-this-is-unsupported")
    if bool(args.source_state) != bool(args.source_history):
        raise MigrationError("--source-state and --source-history must be supplied together")
    rollouts = candidates(session_dir)
    proposed, already_present = plan(db_path, rollouts)
    print(f"Validated {len(rollouts)} rollout(s): {len(proposed)} to import, {len(already_present)} already present.")
    for r in proposed:
        print(f"IMPORT  {r.session_id}  {r.title[:96]}")
    for r in already_present:
        print(f"EXISTS  {r.session_id}  {r.title[:96]}")
    if not args.apply:
        print("Preview only. No files or databases were changed.")
        return 0
    if not proposed:
        print("Nothing to import.")
        return 0
    if not args.source_state:
        raise MigrationError("apply requires the matching --source-state and --source-history copies; preview works without them")
    history_path = codex_home / "thread_history_1.sqlite"
    source_rows, source_history = source_snapshot(args.source_state.expanduser(), args.source_history.expanduser(), db_path, history_path, proposed)
    backup_dir = apply(codex_home, db_path, history_path, proposed, source_rows, source_history)
    # Read-only postcondition check after the transaction.
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        missing = set(r.session_id for r in proposed) - existing_ids(conn, proposed)
        expected_schema(conn)
    if missing:
        raise MigrationError("post-import verification failed for: " + ", ".join(sorted(missing)))
    print(f"Imported {len(proposed)} thread(s). Backup: {backup_dir}")
    print("Start ChatGPT and reopen Codex. Open an imported thread once to let Codex build its history projection.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except MigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2)
