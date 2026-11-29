#!/usr/bin/env python3
"""Move local ChatGPT Work chats, projects, and files between Windows PCs."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import codex_work_chat_migrator as chats
import work_files as files
import work_outputs as outputs
import work_project_restorer as projects


PROJECT_LINKS = "work-project-links.json"
CLOUD_FOLDERS = outputs.CLOUD_FOLDERS
WINDOWS = sys.platform == "win32"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def desktop_settings(home: Path) -> dict:
    path = home / projects.SETTINGS
    return read_json(path) if path.is_file() else {}


def snapshot_db(source: Path, destination: Path) -> None:
    with closing(chats.connect(source)) as original, closing(sqlite3.connect(destination)) as copy:
        original.backup(copy)
        if copy.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise chats.MigrationError(f"Could not finalize the export of {source.name}.")
        if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise chats.MigrationError(f"Exported database failed its integrity check: {source.name}.")


def export_project_settings(state: dict, home: Path, profile: Path) -> dict:
    if not state.get(projects.PROJECTS):
        return {}
    saved_host = f"local:{home}"
    host_settings = state.get(projects.HOSTS, {})
    mapping = next((ids for key, ids in host_settings.items()
                    if projects.normalized(key) == projects.normalized(saved_host)), {})
    result = {key: state[key] for key in projects.PROJECT_EXPORT_FIELDS if key in state}
    result[projects.HOSTS] = {saved_host: mapping}
    result[projects.SOURCE_PROFILE] = str(profile)
    result.setdefault(projects.LINKS, {})
    return result


def export_work(args, home: Path, destination: Path) -> None:
    chats.ensure_app_closed()
    files.check_path(destination)
    if destination.is_relative_to(home) or os.path.lexists(destination):
        raise chats.MigrationError("Choose a new export folder outside the active Codex data folder.")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".work-export-", dir=destination.parent) as temp:
        export = Path(temp) / "export"
        export.mkdir()
        source_db = home / chats.STATE
        if not args.outputs_only:
            rollouts = chats.inventory(home / "sessions")
            (export / "sessions").mkdir()
            for name in (chats.STATE, chats.HISTORY):
                snapshot_db(home / name, export / name)
            source_db = export / chats.STATE
            for rollout in rollouts.values():
                if not rollout.path.resolve().is_relative_to(home):
                    raise chats.MigrationError(f"Transcript is outside the active Codex data folder: {rollout.path}.")
                target = export / rollout.path.relative_to(home)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(rollout.path, target)
            print(f"Exported {len(rollouts)} transcript files.")
        if not args.chats_only:
            state = desktop_settings(home)
            settings = export_project_settings(state, home, args.profile) if not args.outputs_only else {}
            if settings:
                (export / PROJECT_LINKS).write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            workspace = files.absolute_path(args.workspace_root or outputs.documents_root(args.profile))
            outputs.export_files(export, source_db, state, args.profile, home, workspace,
                                 args.include_project, args.outputs_only)
        chats.ensure_app_closed()
        export.rename(destination)
    print(f"Copy this whole folder to the new PC: {destination}")


def legacy_project_folders(bundle: Path, home: Path, profile: Path, state: dict, root_overrides):
    """The first guided export had direct copies of ChatGPT project mirrors."""
    old_homes = [files.absolute_path(key[6:]) for key in state[projects.HOSTS] if key.startswith("local:")]
    if len(old_homes) != 1:
        raise chats.MigrationError("Expected one old local host in the project export.")
    old_home = old_homes[0]
    explicit = files.root_mappings(root_overrides)
    for key, project in state[projects.PROJECTS].items():
        original = old_home / CLOUD_FOLDERS / key
        if not outputs.PROJECT_ID.fullmatch(key) or original not in map(files.local_path, project["rootPaths"]):
            continue
        source = bundle / CLOUD_FOLDERS / key
        if not source.is_dir():
            continue
        target = files.remap(original, explicit, [(old_home, home)])
        if target != home / CLOUD_FOLDERS / key:
            outputs.check_project_root(target, profile, home, outputs.documents_root(profile))
        if target.is_relative_to(bundle) or bundle.is_relative_to(target):
            raise chats.MigrationError(f"Destination overlaps the transfer bundle: {target}")
        files.check_path(source)
        files.check_path(target)
        if not os.path.lexists(target):
            yield source, target


def restore_legacy_folders(folders) -> None:
    for source, destination in folders:
        if os.path.lexists(destination):
            continue
        files.check_path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".work-project-", dir=destination.parent) as stage:
            staged = Path(stage) / source.name
            files.pack_folder(source, staged)
            staged.rename(destination)
        print(f"Copied ChatGPT project folder: {destination}")


def migrate_work(args, home: Path, bundle: Path) -> None:
    apply = args.command == "apply"
    if apply:
        chats.ensure_app_closed()
    if not bundle.is_dir():
        raise chats.MigrationError(f"Export folder is missing: {bundle}")
    files.check_path(bundle)
    if bundle == home or home.is_relative_to(bundle):
        raise chats.MigrationError("Choose the copied export folder.")
    manifest = None if args.chats_only else outputs.load_manifest(bundle)
    if manifest is not None and manifest["outputs_only"]:
        args.outputs_only = True
    if not manifest and not args.chats_only:
        print("This export has no local file manifest. Create a files-only export on the old PC with "
              "'work_migration.py export --outputs-only', then run repair here.")
        if args.outputs_only:
            raise chats.MigrationError("Choose the folder created by the files-only export.")
    # Inspect file data and destinations before importing chats or writing files.
    transfers = outputs.plan_files(args, home, bundle, manifest) if manifest else []
    links = bundle / PROJECT_LINKS
    settings = None
    legacy = []
    if not args.outputs_only and not args.chats_only and links.is_file():
        settings = read_json(links)
        if not manifest and args.same_chatgpt_account:
            legacy = list(legacy_project_folders(bundle, home, args.profile, settings, args.map_root))

    planned_ids = set()
    if not args.outputs_only:
        chat_args = [
            "--session-dir", str(bundle / "sessions"), "--source-state", str(bundle / chats.STATE),
            "--source-history", str(bundle / chats.HISTORY), "--codex-home", str(home),
        ]
        if apply:
            chat_args.extend(("--apply", "--i-understand-this-is-unsupported"))
        print("\nWork chats", flush=True)
        chats.main(chat_args, planned_ids=planned_ids)

    if apply and (transfers or legacy):
        chats.ensure_app_closed()
        for transfer in transfers:
            files.install_missing(transfer.source, transfer.target, transfer.missing)
        restore_legacy_folders(legacy)
    if manifest:
        outputs.restore_connections(args, home, manifest, transfers, planned_ids)

    if settings is not None:
        restore_args = projects.parse_args([
            "--source-projects", str(links), "--source-state", str(bundle / chats.STATE),
            "--target-home", str(home), "--target-profile", str(args.profile),
        ])
        restore_args.apply = apply
        restore_args.map_root = list(args.map_root)
        if manifest:
            restore_args.workspace_mapping = (
                manifest["workspace_root"], args.workspace_root or outputs.documents_root(args.profile)
            )
        restore_args.same_chatgpt_account = args.same_chatgpt_account
        bundled_roots = [folder for transfer in transfers for folder in (transfer.directories or ())]
        bundled_roots.extend(destination for _, destination in legacy)
        print("\nWork projects", flush=True)
        if legacy and not apply:
            print(f"ChatGPT project folders to copy during apply: {len(legacy)}.")
        projects.main(restore_args, planned_ids=planned_ids if not apply else (),
                      bundled_roots=bundled_roots if not apply else ())


class Cancelled(Exception):
    """The user exited the guided menu."""


def answer(prompt: str) -> str:
    try:
        response = input(prompt).strip()
    except (EOFError, KeyboardInterrupt) as exc:
        raise Cancelled from exc
    return response


def menu_choice(prompt, choices):
    while True:
        selection = answer(prompt).lower()
        if selection in choices:
            return selection
        print("Enter " + ", ".join(choices) + ".")


def bundle_uses_account(bundle: Path, outputs_only: bool) -> bool:
    manifest_path = bundle / outputs.MANIFEST
    if manifest_path.is_file():
        manifest = read_json(manifest_path)
        if manifest.get("output_directories") or any(
            entry["kind"] in ("linked project", "managed project") for entry in manifest.get("folders", [])
        ):
            return True
    settings = bundle / PROJECT_LINKS
    if outputs_only or not settings.is_file():
        return False
    return any(
        outputs.PROJECT_ID.fullmatch(key) or project.get("chatGptBacking")
        for key, project in read_json(settings).get(projects.PROJECTS, {}).items()
    )


def choose_projects(home: Path) -> list[str]:
    choices = [(key, value["name"]) for key, value in desktop_settings(home).get(projects.PROJECTS, {}).items()
               if not outputs.PROJECT_ID.fullmatch(key)]
    if not choices:
        return []
    print("\nLocal projects are optional. Select any project folders to put in the export.")
    for index, (_, name) in enumerate(choices, 1):
        print(f"  {index}. {name}")
    while True:
        selection = answer("Project numbers separated by commas (Enter to skip): ")
        if not selection:
            return []
        try:
            indices = [int(value) for value in selection.split(",")]
            if all(1 <= index <= len(choices) for index in indices):
                return [choices[index - 1][0] for index in indices]
        except ValueError:
            pass
        print("Enter the project numbers from the list.")


def guided(parser) -> int:
    print("ChatGPT Work migration\n"
          "  1. Export from this PC\n"
          "  2. Restore on this PC\n"
          "  3. Repair files for chats already imported\n"
          "  0. Exit\n")
    try:
        selection = menu_choice("Choose an option: ", ("1", "2", "3", "0"))
        if selection == "0":
            raise Cancelled
        exporting = selection == "1"
        repair = selection == "3"
        if repair:
            print("  1. Export files from the old PC\n  2. Restore files on this PC\n  0. Exit")
            step = menu_choice("Choose an option: ", ("1", "2", "0"))
            if step == "0":
                raise Cancelled
            exporting = step == "1"
        profile, home = locations(None)
        print(f"\nWindows profile: {profile}\nCodex data folder: {home}")
        default = profile / ("CodexWorkOutputs" if repair else "CodexWorkExport")
        prompt = "Save export to" if exporting else "Path to copied export"
        entered = answer(f"{prompt} [{default}]: ")
        if len(entered) >= 2 and entered[0] == entered[-1] and entered[0] in ('"', "'"):
            entered = entered[1:-1]
        bundle = folder_arg(entered or default)
        options = ["--outputs-only"] if repair else []
        if exporting:
            for project in choose_projects(home):
                options.extend(("--include-project", project))
            print("\nQuit ChatGPT and Codex on this PC before the export.")
            return run(parser.parse_args(["export", str(bundle), *options]))
        if bundle_uses_account(bundle, repair) and answer(
            "Are both PCs using the same ChatGPT account and workspace? [y/N] "
        ).lower() in ("y", "yes"):
            options.append("--same-chatgpt-account")
        run(parser.parse_args(["preview", str(bundle), *options]))
        print("\nQuit ChatGPT and Codex on this PC before applying.")
        if answer("Apply this migration? [y/N] ").lower() not in ("y", "yes"):
            raise Cancelled
        return run(parser.parse_args(["apply", str(bundle), *options]))
    except Cancelled:
        print("\nMigration cancelled.")
        return 0


def locations(codex_home):
    profile = Path.home().resolve()
    home = Path(codex_home or os.environ.get("CODEX_HOME") or profile / ".codex").expanduser().resolve()
    return profile, home


def folder_arg(value) -> Path:
    return Path(os.path.abspath(Path(value).expanduser()))


def run(args) -> int:
    args.profile, home = locations(args.codex_home)
    bundle = folder_arg(args.folder)
    if args.command == "export":
        if args.chats_only and args.include_project:
            raise chats.MigrationError("--include-project requires an export with files.")
        export_work(args, home, bundle)
    else:
        migrate_work(args, home, bundle)
        if args.command == "apply":
            print("\nMigration finished. Reopen ChatGPT Work and check your chats and files.")
        else:
            print("\nPreview finished. Rerun with apply when the listed changes are ready.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, epilog="Run without arguments for the guided menu.")
    commands = parser.add_subparsers(dest="command")
    help_text = {
        "export": "create a transferable export on the old PC",
        "preview": "show what can be restored on the new PC",
        "apply": "back up the new PC and restore the ready items",
    }
    for command, description in help_text.items():
        action = commands.add_parser(command, help=description)
        action.add_argument("folder", type=Path, help="path to the migration export folder")
        action.add_argument("--codex-home", type=Path, help="use a custom Codex data folder")
        action.add_argument("--workspace-root", type=Path, help="use a custom Work files folder instead of Documents/Codex")
        modes = action.add_mutually_exclusive_group()
        modes.add_argument("--chats-only", action="store_true", help="skip projects and local files")
        modes.add_argument("--outputs-only", action="store_true", help="transfer files for chats already on the new PC")
        if command == "export":
            action.add_argument("--include-project", action="append", default=[], metavar="NAME_OR_ID",
                                help="include the files of a specific local project (repeatable)")
        else:
            action.add_argument("--same-chatgpt-account", action="store_true",
                                help="include account-specific settings for the same ChatGPT account and workspace")
            action.add_argument("--map-root", nargs=2, action="append", default=[], metavar=("OLD_FOLDER", "NEW_FOLDER"),
                                help="map a relocated folder and its descendants (repeatable)")
    args = parser.parse_args(argv)
    if not WINDOWS:
        parser.error("This Work workflow is for Windows. Use codex_session_migrator.py for the original workflow.")
    return guided(parser) if args.command is None else run(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (chats.MigrationError, OSError, sqlite3.Error, subprocess.SubprocessError,
            ValueError, KeyError, TypeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(2)
