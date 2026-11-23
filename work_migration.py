#!/usr/bin/env python3
"""Export, preview, or apply a local ChatGPT Work migration between two Windows PCs."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile

import codex_work_chat_migrator as chats
import work_project_restorer as projects


PROJECT_LINKS = "work-project-links.json"
CLOUD_FOLDERS = ".chatgpt-projects"
PROJECT_ID = re.compile(r"g-p-[a-zA-Z0-9][a-zA-Z0-9-]*")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def snapshot_db(source: Path, destination: Path) -> None:
    with closing(chats.connect(source)) as original, closing(sqlite3.connect(destination)) as copy:
        original.backup(copy)
        if copy.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise chats.MigrationError(f"Could not finalize the export of {source.name}.")
        if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise chats.MigrationError(f"Exported database failed its integrity check: {source.name}.")


def export_project_settings(home: Path) -> dict:
    path = home / projects.SETTINGS
    if not path.is_file():
        return {}
    state = read_json(path)
    if not state.get(projects.PROJECTS):
        return {}
    saved_host = f"local:{home}"
    host_settings = state.get(projects.HOSTS, {})
    mapping = next((ids for key, ids in host_settings.items()
                    if projects.normalized(key) == projects.normalized(saved_host)), {})
    result = {key: state[key] for key in projects.PROJECT_EXPORT_FIELDS if key in state}
    result[projects.HOSTS] = {saved_host: mapping}
    result[projects.SOURCE_PROFILE] = str(Path.home().resolve())
    result.setdefault(projects.LINKS, {})
    return result


def managed_project_ids(settings: dict, old_home: Path):
    for key, project in settings[projects.PROJECTS].items():
        expected = projects.normalized(old_home / CLOUD_FOLDERS / key)
        if PROJECT_ID.fullmatch(key) and expected in projects.root_set(project["rootPaths"]):
            yield key


def reject_reparse_point(path: Path) -> None:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise chats.MigrationError(f"Project copy encountered a link or reparse point: {path}.")


def copy_project(source: Path, destination: Path) -> None:
    # Windows directory junctions can traverse outside the project folder.
    reject_reparse_point(source.parent)
    reject_reparse_point(source)

    def check_entries(folder, names):
        for name in names:
            reject_reparse_point(Path(folder) / name)
        return []

    shutil.copytree(source, destination, ignore=check_entries)


def copy_managed_source_folders(home: Path, export: Path, settings: dict) -> int:
    count = 0
    for key in managed_project_ids(settings, home):
        source = home / CLOUD_FOLDERS / key
        if source.is_dir():
            destination = export / CLOUD_FOLDERS / key
            destination.parent.mkdir(exist_ok=True)
            copy_project(source, destination)
            count += 1
        else:
            print(f"Project folder absent on the old PC: {source}")
    return count


def export_work(home: Path, destination: Path, chats_only: bool) -> None:
    chats.ensure_app_closed()
    if destination.is_relative_to(home) or os.path.lexists(destination):
        raise chats.MigrationError("Choose a new export folder outside the active Codex data folder.")
    rollouts = chats.inventory(home / "sessions")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".work-export-", dir=destination.parent) as temp:
        export = Path(temp) / "export"
        (export / "sessions").mkdir(parents=True)
        for name in (chats.STATE, chats.HISTORY):
            snapshot_db(home / name, export / name)
        for rollout in rollouts.values():
            if not rollout.path.resolve().is_relative_to(home):
                raise chats.MigrationError(f"Transcript is outside the active Codex data folder: {rollout.path}.")
            target = export / rollout.path.relative_to(home)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(rollout.path, target)
        settings = {} if chats_only else export_project_settings(home)
        copied_projects = 0
        if settings:
            copied_projects = copy_managed_source_folders(home, export, settings)
            (export / PROJECT_LINKS).write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        chats.ensure_app_closed()
        # Windows rename fails if the destination appeared while we were copying.
        export.rename(destination)
    print(f"Exported {len(rollouts)} transcript files and {copied_projects} ChatGPT project folders.")
    print(f"Copy this folder to the new PC: {destination}")


def project_folders_to_copy(bundle: Path, home: Path, settings: dict, root_overrides):
    old_homes = [Path(key[6:]) for key in settings[projects.HOSTS] if key.startswith("local:")]
    if len(old_homes) != 1:
        raise chats.MigrationError("Expected one old local host in the project export.")
    old_home = old_homes[0]
    overridden = projects.root_set(old for old, _ in root_overrides)
    for key in managed_project_ids(settings, old_home):
        if projects.normalized(old_home / CLOUD_FOLDERS / key) in overridden:
            continue
        source = bundle / CLOUD_FOLDERS / key
        destination = home / CLOUD_FOLDERS / key
        if source.is_dir() and not os.path.lexists(destination):
            yield source, destination


def restore_project_folders(folders) -> None:
    for source, destination in folders:
        if os.path.lexists(destination):
            continue
        destination.parent.mkdir(exist_ok=True)
        reject_reparse_point(destination.parent)
        with tempfile.TemporaryDirectory(prefix=".work-project-", dir=destination.parent) as stage:
            staged = Path(stage) / source.name
            copy_project(source, staged)
            staged.rename(destination)
        print(f"Copied ChatGPT project folder: {destination.name}")


def migrate_work(args, home: Path, bundle: Path) -> None:
    apply = args.command == "apply"
    if apply:
        chats.ensure_app_closed()
    chat_args = [
        "--session-dir", str(bundle / "sessions"), "--source-state", str(bundle / chats.STATE),
        "--source-history", str(bundle / chats.HISTORY), "--codex-home", str(home),
    ]
    if apply:
        chat_args.extend(("--apply", "--i-understand-this-is-unsupported"))
    planned_ids = set()
    print("\nWork chats", flush=True)
    chats.main(chat_args, planned_ids=planned_ids)

    links = bundle / PROJECT_LINKS
    if args.chats_only or not links.is_file():
        if not args.chats_only:
            print(f"No {PROJECT_LINKS} in this export. Skipping project restoration.")
        return
    settings = read_json(links)
    folder_copies = []
    if args.same_chatgpt_account:
        folder_copies = list(project_folders_to_copy(bundle, home, settings, args.map_root))
    restore_args = projects.parse_args([
        "--source-projects", str(links), "--source-state", str(bundle / chats.STATE),
        "--target-home", str(home),
    ])
    restore_args.apply = apply
    restore_args.map_root = args.map_root
    restore_args.same_chatgpt_account = args.same_chatgpt_account
    print("\nWork projects", flush=True)
    if apply:
        chats.ensure_app_closed()
        restore_project_folders(folder_copies)
        projects.main(restore_args)
    else:
        if folder_copies:
            print(f"ChatGPT project folders to copy during apply: {len(folder_copies)}.")
        projects.main(restore_args, planned_ids=planned_ids,
                      bundled_roots=[destination for _, destination in folder_copies])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    help_text = {
        "export": "create a transferable export on the old PC",
        "preview": "show chats and projects that can be restored on the new PC",
        "apply": "back up the new PC and restore the ready chats and projects",
    }
    for command, description in help_text.items():
        action = commands.add_parser(command, help=description)
        action.add_argument("folder", type=Path, help="path to the migration export folder")
        action.add_argument("--codex-home", type=Path, help="use a custom Codex data folder")
        action.add_argument("--chats-only", action="store_true", help="skip project settings and files")
        if command != "export":
            action.add_argument("--same-chatgpt-account", action="store_true",
                                help="include links to ChatGPT projects in the same account and workspace")
            action.add_argument("--map-root", nargs=2, action="append", default=[],
                                metavar=("OLD_FOLDER", "NEW_FOLDER"),
                                help="substitute the folder for a relocated project (repeatable)")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("This Work workflow is for Windows. Use codex_session_migrator.py for the original workflow.")
    home = Path(args.codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    bundle = args.folder.expanduser().resolve()
    if args.command == "export":
        export_work(home, bundle, args.chats_only)
    else:
        migrate_work(args, home, bundle)
        if args.command == "apply":
            print("\nMigration finished. Reopen ChatGPT and check Work Recents and Projects.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (chats.MigrationError, OSError, sqlite3.Error, subprocess.SubprocessError,
            ValueError, KeyError, TypeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(2)
