"""Export Work files and reconnect migrated threads to their Windows folders."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3

import codex_work_chat_migrator as chats
import work_files as files
import work_project_restorer as projects


MANIFEST = "work-outputs.json"
PAYLOAD = "work-folders"
CLOUD_FOLDERS = ".chatgpt-projects"
PROJECT_ID = re.compile(r"g-p-[a-zA-Z0-9][a-zA-Z0-9-]*")
OUTPUT_DIRS = "thread-projectless-output-directories"
OWNER_PREFIX = f"electron-owner-value:{OUTPUT_DIRS}:"
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
KINDS = ("workspace", "project", "linked project", "managed project")


@dataclass
class Transfer:
    original: Path
    source: Path
    target: Path
    directories: set[Path] | None
    missing: list


def directory_setting(key: str) -> bool:
    return key == OUTPUT_DIRS or (key.startswith(OWNER_PREFIX) and len(key) > len(OWNER_PREFIX))


def documents_root(profile: Path) -> Path:
    return profile / "Documents" / "Codex"


def dated_workspace(path: Path, root: Path) -> Path | None:
    if path.is_relative_to(root):
        parts = path.relative_to(root).parts
        if len(parts) >= 2 and DATE.fullmatch(parts[0]):
            return root.joinpath(*parts[:2])
    return None


def folder_path(value) -> Path | None:
    try:
        return files.absolute_path(value)
    except (chats.MigrationError, TypeError, ValueError):
        return None


def thread_rows(db, *, all_threads=False):
    if "cwd" not in chats.table_info(db, "threads"):
        raise chats.MigrationError("The Work threads database has no working-directory column.")
    where = "" if all_threads else f" WHERE {chats.ACTIVE_WORK}"
    return db.execute("SELECT id, cwd, rollout_path FROM threads" + where)


def selected_projects(state: dict, choices: list[str]):
    definitions = state.get(projects.PROJECTS, {})
    for choice in dict.fromkeys(choices):
        keys = [choice] if choice in definitions and not PROJECT_ID.fullmatch(choice) else [
            key for key, project in definitions.items()
            if not PROJECT_ID.fullmatch(key) and project.get("name", "").casefold() == choice.casefold()
        ]
        if len(keys) != 1:
            raise chats.MigrationError(f"Select one existing local project by name or ID: {choice!r}.")
        yield keys[0]


def check_project_root(root: Path, profile: Path, home: Path, workspace: Path) -> None:
    shared = root.is_relative_to(profile) and len(root.relative_to(profile).parts) == 1 and (
        root.name.casefold() in {"documents", "desktop", "downloads", "box", "dropbox", "google drive"}
        or root.name.casefold().startswith("onedrive")
    )
    if (shared or any(path.is_relative_to(root) for path in (profile, home, workspace))
            or root.is_relative_to(home) or root.is_relative_to(profile / "AppData")):
        raise chats.MigrationError(f"Choose a specific project folder inside this location: {root}")


def payload_path(bundle, index, entry):
    if entry["kind"] == "managed project":
        return bundle / CLOUD_FOLDERS / files.local_path(entry["source"]).name
    return bundle / PAYLOAD / f"{index:04d}"


def export_files(bundle, source_db, state, profile, home, workspace, choices, outputs_only):
    with closing(chats.connect(source_db)) as db:
        rows = {row["id"]: row for row in thread_rows(db)}
    found = {}

    def add_workspace(value):
        path = folder_path(value)
        root = dated_workspace(path, workspace) if path is not None else None
        if root is not None:
            found.setdefault(root, {"kind": "workspace"})

    for row in rows.values():
        add_workspace(row["cwd"])
    directories, unfamiliar = {}, 0
    for key, values in state.items():
        if not directory_setting(key):
            continue
        if not isinstance(values, dict):
            unfamiliar += 1
            continue
        for thread, value in values.items():
            if thread in rows:
                if isinstance(value, str) and folder_path(value) is not None:
                    directories.setdefault(key, {})[thread] = value
                    add_workspace(value)
                else:
                    unfamiliar += 1

    definitions = state.get(projects.PROJECTS, {})
    selected = set(selected_projects(state, choices))
    managed = home / CLOUD_FOLDERS
    for key, project in definitions.items():
        label = project["name"]
        for root_path in project["rootPaths"]:
            root = files.absolute_path(root_path)
            is_managed = bool(PROJECT_ID.fullmatch(key)) and root == managed / key
            kind = "linked project" if project.get("chatGptBacking") or PROJECT_ID.fullmatch(key) else "project"
            if is_managed and not outputs_only:
                found[root] = {"kind": "managed project", "label": label}
            elif key in selected:
                check_project_root(root, profile, home, workspace)
                found[root] = {"kind": kind, "label": label}
            elif not outputs_only:
                print(f"Project folder to copy or sync separately for {label}: {root}")
                try:
                    check_project_root(root, profile, home, workspace)
                except chats.MigrationError:
                    continue
                found.setdefault(root, {"kind": kind, "label": label, "omitted": True})

    entries = []
    for root, entry in sorted(found.items()):
        entry.update(source=str(root), files=None)
        destination = payload_path(bundle, len(entries), entry)
        entries.append(entry)
        if entry.get("omitted"):
            continue
        files.check_path(root)
        if not root.is_dir():
            print(f"Source folder missing: {root}")
            continue
        entry["files"] = files.pack_folder(root, destination)

    def belongs(value):
        path = folder_path(value)
        return path is not None and any(path.is_relative_to(root) for root in found)

    directories = {
        key: {thread: value for thread, value in values.items() if belongs(value)}
        for key, values in directories.items()
    }
    directories = {key: values for key, values in directories.items() if values}
    associated = {thread for values in directories.values() for thread in values}
    threads = {
        thread: {"cwd": row["cwd"], "rollout": chats.rollout_basename(row["rollout_path"])}
        for thread, row in rows.items()
        if (thread in associated or belongs(row["cwd"])) and row["rollout_path"]
    }
    directories = {
        key: {thread: value for thread, value in values.items() if thread in threads}
        for key, values in directories.items()
    }
    manifest = {
        "version": 1, "outputs_only": outputs_only, "source_profile": str(profile),
        "source_home": str(home), "workspace_root": str(workspace), "folders": entries,
        "threads": threads, "output_directories": {key: val for key, val in directories.items() if val},
        "unrecognized_output_directories": unfamiliar,
    }
    (bundle / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    included = sum(entry["files"] is not None for entry in entries)
    expected = sum(not entry.get("omitted") for entry in entries)
    print(f"Exported local files from {included} of {expected} folders.")
    if unfamiliar:
        print(f"Skipped {unfamiliar} output directory settings in an unfamiliar format.")


def load_manifest(bundle: Path) -> dict | None:
    path = bundle / MANIFEST
    files.check_path(path)
    if not path.is_file():
        if path.exists() or (bundle / PAYLOAD).exists():
            raise chats.MigrationError(f"Missing file manifest. Recopy the whole export: {path}")
        return None
    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] != 1:
        raise chats.MigrationError(f"Unsupported output export version: {path}.")
    if (type(manifest.get("outputs_only")) is not bool or not isinstance(manifest.get("folders"), list)
            or not isinstance(manifest.get("threads"), dict)
            or not isinstance(manifest.get("output_directories"), dict)):
        raise chats.MigrationError(f"Invalid local file manifest in {path}.")
    profile, home, workspace = (
        files.absolute_path(manifest[name]) for name in ("source_profile", "source_home", "workspace_root")
    )
    for key, values in manifest["output_directories"].items():
        if not directory_setting(key) or not isinstance(values, dict):
            raise chats.MigrationError(f"Invalid output directory setting in {path}.")
        for thread, value in values.items():
            if thread not in manifest["threads"]:
                raise chats.MigrationError(f"Unmatched output directory setting in {path}.")
            files.absolute_path(value)
    for thread, meta in manifest["threads"].items():
        match = chats.ROLLOUT_PATTERN.fullmatch(meta["rollout"])
        if not match or match[4].casefold() != thread.casefold():
            raise chats.MigrationError(f"Thread ID and transcript filename disagree in {path}.")
        if meta["cwd"] and folder_path(meta["cwd"]) is None:
            raise chats.MigrationError(f"Invalid working directory in {path}.")
    seen = set()
    for index, entry in enumerate(manifest["folders"]):
        original = files.absolute_path(entry["source"])
        kind = entry["kind"]
        if original in seen or kind not in KINDS:
            raise chats.MigrationError(f"Invalid or repeated folder in {path}: {original}")
        seen.add(original)
        if kind == "workspace":
            if dated_workspace(original, workspace) != original:
                raise chats.MigrationError(f"Output folder is outside the exported workspace root: {original}")
        elif kind == "managed project":
            if original.parent != home / CLOUD_FOLDERS or not PROJECT_ID.fullmatch(original.name):
                raise chats.MigrationError(f"Invalid app-managed project folder: {original}")
        else:
            check_project_root(original, profile, home, workspace)
        if entry["files"] is not None:
            files.validate_folder(payload_path(bundle, index, entry), entry["files"])
    return manifest


def target_paths(home, profile, workspace, manifest):
    return [
        (files.absolute_path(manifest["source_home"]), home),
        (files.absolute_path(manifest["workspace_root"]), workspace),
        (files.absolute_path(manifest["source_profile"]), profile),
    ]


def belongs_to(path, root) -> bool:
    return path is not None and path.is_relative_to(root)


def plan_files(args, home, bundle, manifest):
    """Verify the destination locations and report available workspaces."""
    workspace = files.absolute_path(args.workspace_root or documents_root(args.profile))
    explicit = files.root_mappings(args.map_root)
    defaults = target_paths(home, args.profile, workspace, manifest)
    with closing(chats.connect(home / chats.STATE)) as db:
        active = {row["id"]: row for row in thread_rows(db)}
        target_paths_by_thread = [(row["id"], folder_path(row["cwd"])) for row in thread_rows(db, all_threads=True)]
    settings_path = home / projects.SETTINGS
    files.check_path(settings_path)
    if settings_path.is_file():
        state = json.loads(settings_path.read_text(encoding="utf-8-sig"))
        for key, values in state.items():
            if directory_setting(key) and isinstance(values, dict):
                target_paths_by_thread.extend((thread, folder_path(value)) for thread, value in values.items())
    source_threads = manifest["threads"]
    matching = {
        thread for thread, row in active.items()
        if thread in source_threads and row["rollout_path"]
        and chats.rollout_basename(row["rollout_path"]).casefold() == source_threads[thread]["rollout"].casefold()
    }
    reference_paths = {
        thread: [folder_path(meta["cwd"])]
        for thread, meta in source_threads.items()
    }
    for values in manifest["output_directories"].values():
        for thread, value in values.items():
            reference_paths[thread].append(folder_path(value))

    transfers, candidates = [], []
    print(f"\nLocal files\nDated Work folders will use {workspace} unless remapped.", flush=True)
    for index, entry in enumerate(manifest["folders"]):
        original = files.absolute_path(entry["source"])
        target = files.remap(original, explicit, defaults)
        label = entry.get("label", str(original))
        kind = entry["kind"]
        if kind in ("linked project", "managed project") and not args.same_chatgpt_account:
            print(f"SKIP {label} (use --same-chatgpt-account for files from the same ChatGPT workspace).")
            continue
        if not any(original.is_relative_to(root) for root, _ in explicit + defaults):
            print(f"SKIP {label} (outside the old profile). Supply --map-root for {original}.")
            continue
        if target.is_relative_to(bundle) or bundle.is_relative_to(target):
            raise chats.MigrationError(f"Destination overlaps the transfer bundle: {target}")
        if kind != "managed project" or target != home / CLOUD_FOLDERS / original.name:
            check_project_root(target, args.profile, home, workspace)

        if any(belongs_to(current, target) and (
            thread not in matching or not any(
                belongs_to(path, original) for path in reference_paths[thread]
            )
        ) for thread, current in target_paths_by_thread):
            print(f"SKIP {target} (used by another target chat). Use --map-root to choose a fresh folder.")
            continue
        contents = entry["files"]
        if contents is None:
            if target.is_dir():
                files.check_path(target)
                transfers.append(Transfer(original, target, target, None, []))
                print(f"  {target} (folder already on this PC).")
            elif entry.get("omitted"):
                print(f"SKIP {label}. Copy or sync the project folder to {target} or supply --map-root.")
            else:
                print(f"SKIP {target} (source folder was missing). Re-export after restoring {original}.")
            continue
        candidates.append((original, target, payload_path(bundle, index, entry), contents))

    for original, target, source, contents in candidates:
        if any(path_collision(original, target, other_original, other_target)
               for other_original, other_target, _, _ in candidates):
            print(f"SKIP {target} (overlaps another destination). Supply distinct --map-root paths.")
            continue
        missing, conflicts = files.inspect_folder(source, target, contents)
        if conflicts:
            print(f"SKIP {target} (target files differ or a path is blocked). Use --map-root or move the blocking items.")
            for conflict in conflicts:
                print(f"  {conflict}")
            continue
        directories = {target, *(target / key for key, digest in contents.items() if digest is None)}
        identical = sum(digest is not None for digest in contents.values()) - sum(
            digest is not None for _, digest in missing
        )
        transfers.append(Transfer(original, source, target, directories, missing))
        count = sum(digest is not None for _, digest in missing)
        empty = len(missing) - count
        print(f"  {target} ({count} files to copy, {identical} identical, {empty} directories to create).")
    print(f"Folders ready: {len(transfers)} of {len(manifest['folders'])}.")
    return transfers


def path_collision(original, target, other_original, other_target):
    if original == other_original:
        return False
    if other_target.is_relative_to(target):
        original, other_original = other_original, original
        target, other_target = other_target, target
    return target.is_relative_to(other_target) and (
        not original.is_relative_to(other_original)
        or original.relative_to(other_original) != target.relative_to(other_target)
    )


def available_path(value, transfers):
    path = folder_path(value)
    if path is not None:
        for transfer in sorted(transfers, key=lambda item: len(item.original.parts), reverse=True):
            if path.is_relative_to(transfer.original):
                target = transfer.target / path.relative_to(transfer.original)
                if transfer.directories is None:
                    files.check_path(target)
                    if target.is_dir():
                        return target
                elif target in transfer.directories:
                    return target
    return None


def same_path(left, right):
    return folder_path(left) == folder_path(right)


def owner_matches(state, key):
    if key == OUTPUT_DIRS:
        return key in state or not any(candidate.startswith("electron-owner-value:") for candidate in state)
    owner = key[len(OWNER_PREFIX):]
    return any(candidate.startswith("electron-owner-value:") and candidate.split(":", 2)[-1] == owner
               for candidate in state)


def plan_connections(db, state, manifest, transfers, planned_ids, same_account):
    existing = {row["id"]: row for row in thread_rows(db)}
    updates, eligible, skipped = [], set(), 0
    for thread, meta in manifest["threads"].items():
        target = available_path(meta["cwd"], transfers)
        row = existing.get(thread)
        if row is None:
            if thread in planned_ids:
                eligible.add(thread)
                if target is not None and not same_path(meta["cwd"], target):
                    updates.append((str(target), thread, meta["cwd"]))
            continue
        if (not row["rollout_path"]
                or chats.rollout_basename(row["rollout_path"]).casefold() != meta["rollout"].casefold()):
            skipped += 1
        elif target is not None and same_path(row["cwd"], target):
            eligible.add(thread)
        elif same_path(row["cwd"], meta["cwd"]):
            eligible.add(thread)
            if target is not None:
                updates.append((str(target), thread, row["cwd"]))
        else:
            skipped += 1

    setting_count, skipped_scopes = 0, 0
    for key, values in manifest["output_directories"].items():
        if not same_account or not owner_matches(state, key) or not isinstance(state.get(key, {}), dict):
            skipped_scopes += len(values)
            continue
        current = state.get(key, {})
        for thread, old_path in values.items():
            target = available_path(old_path, transfers)
            if thread not in eligible or target is None:
                continue
            if thread not in current or (
                same_path(current[thread], old_path) and not same_path(current[thread], target)
            ):
                state.setdefault(key, current)[thread] = str(target)
                setting_count += 1

    print(f"Chat working folders to reconnect: {len(updates)}. Output directory settings to restore: {setting_count}.")
    if skipped:
        print(f"Kept {skipped} target chats with a different history file or working folder.")
    if skipped_scopes:
        print(f"Skipped {skipped_scopes} output directory settings because the account or settings format could not be matched.")
    if manifest["unrecognized_output_directories"]:
        print(f"Skipped {manifest['unrecognized_output_directories']} source settings in an unfamiliar format.")
    return updates, setting_count


def restore_connections(args, home, manifest, transfers, planned_ids):
    apply = args.command == "apply"
    if apply:
        chats.ensure_app_closed()
    settings = home / projects.SETTINGS
    files.check_path(settings)
    before = settings.read_bytes() if settings.is_file() else None
    state = json.loads(before.decode("utf-8-sig")) if before is not None else {}
    db_path = home / chats.STATE
    with closing(chats.connect(db_path, writable=apply)) as db:
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        updates, setting_count = plan_connections(
            db, state, manifest, transfers, planned_ids, args.same_chatgpt_account
        )
        if not apply or not (updates or setting_count):
            return
        # Take a separate, consistent SQLite snapshot while the write lock prevents other writers.
        backup = home / "migration-backups" / f"work-output-restore-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}"
        files.check_path(backup)
        backup.mkdir(parents=True)
        if updates:
            with closing(chats.connect(db_path)) as source, closing(sqlite3.connect(backup / chats.STATE)) as dest:
                source.backup(dest)
                if dest.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise chats.MigrationError(f"Backup failed its integrity check: {backup}")
        if before is not None and setting_count:
            (backup / projects.SETTINGS).write_bytes(before)
        print(f"Backup: {backup}", flush=True)
        for cwd, thread, old in updates:
            files.check_path(Path(cwd))
            if not Path(cwd).is_dir():
                raise chats.MigrationError(f"Working folder is missing after copy: {cwd}")
            if db.execute("UPDATE threads SET cwd=? WHERE id=? AND cwd IS ?", (cwd, thread, old)).rowcount != 1:
                raise chats.MigrationError(f"Working folder changed during restore for chat {thread}.")
        if setting_count:
            current = settings.read_bytes() if settings.is_file() else None
            if current != before:
                raise chats.MigrationError("Desktop settings changed. Fully quit the app and preview again.")
            body = (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode()
            projects.atomic_write(settings, body)
        try:
            db.commit()
        except sqlite3.Error:
            if setting_count and before is not None:
                projects.atomic_write(settings, before)
            elif setting_count:
                settings.unlink()
            raise
