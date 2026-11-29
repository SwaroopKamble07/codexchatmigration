"""Restore local Work project organization after a chat migration on Windows."""
import argparse
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from codex_work_chat_migrator import ACTIVE_WORK, MigrationError, ensure_app_closed
import work_files

PROJECTS = "local-projects"
HOSTS = "app-server-project-id-by-legacy-project-id-by-host"
LINKS = "thread-project-assignments"
ORDER = "project-order"
THREAD_ORDER = "sidebar-project-thread-orders"
MEMBERSHIP = "thread-project-membership-host-ids"
LOOSE = "projectless-thread-ids"
SETTINGS = ".codex-global-state.json"
DATABASE = "state_5.sqlite"
SOURCE_PROFILE = "source-profile"
PROJECT_EXPORT_FIELDS = (PROJECTS, HOSTS, LINKS, ORDER, THREAD_ORDER)


def connect(path, writable=False):
    db = sqlite3.connect(path.resolve().as_uri() + ("?mode=rw" if writable else "?mode=ro"),
                         uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def normalized(path):
    value = os.fspath(path)
    if value.startswith("local:"):
        return "local:" + normalized(value[6:])
    return os.path.normcase(os.path.normpath(work_files.local_path(value)))


def root_set(paths):
    return {normalized(path) for path in paths}


def catalog(db):
    projects = {r["id"]: dict(r, roots=[], meta=json.loads(r["metadata"]))
                for r in db.execute("SELECT id,name,metadata,created_at_ms,updated_at_ms FROM projects")}
    for project, path in db.execute("SELECT project_id,path FROM project_roots ORDER BY position"):
        projects[project]["roots"].append(path)
    aliases = dict(db.execute("SELECT key,project_id FROM project_idempotency_keys"))
    return projects, aliases


def backing(row):
    return json.loads(row["meta"].get("codex.chatGptBacking", "{}")).get("projectId")


def find_project(key, row, roots, settings, projects, aliases, host):
    original = row["id"]
    candidates = {pid for pid in (host.get(key), aliases.get(key), original) if pid in projects}
    if not candidates and not key.startswith("g-p-"):
        candidates = {pid for pid, p in projects.items()
                      if root_set(p["roots"]) == root_set(roots) and backing(p) == backing(row)}
    if len(candidates) > 1:
        raise ValueError("multiple target project records match")
    target_id = next(iter(candidates), original)
    existing = projects.get(target_id)
    if existing:
        if backing(existing) != backing(row):
            raise ValueError("target project has a different ChatGPT backing")
        if root_set(existing["roots"]) != root_set(roots) and target_id not in (
            host.get(key), aliases.get(key)
        ):
            raise ValueError("target project uses different folders")
        roots = existing["roots"]
    existing_keys = {k for k, pid in {**aliases, **host}.items()
                     if pid == target_id and k in settings}
    if key not in settings and len(existing_keys) > 1:
        raise ValueError("multiple target sidebar entries match")
    target_key = key if key in settings else next(iter(existing_keys), key)
    if aliases.get(target_key) not in (None, target_id) or host.get(target_key) not in (None, target_id):
        raise ValueError("target project ID is already in use")
    other = settings.get(target_key)
    if other and (root_set(other["rootPaths"]) != root_set(roots) or
                  (other.get("chatGptBacking") or {}).get("projectId") != backing(row)):
        raise ValueError("existing sidebar entry has different folders or backing")
    return target_id, target_key, roots


def plan(args, db, state, export, source_db, *, planned_ids=(), bundled_roots=()):
    old_projects, old_aliases = catalog(source_db)
    old_hosts = [(work_files.absolute_path(k[6:]), v) for k, v in export[HOSTS].items() if k.startswith("local:")]
    if len(old_hosts) != 1 or not old_hosts[0][0].is_absolute():
        raise ValueError("expected one local Windows profile in the project export")
    old_home, old_map = old_hosts[0]
    old_profile = work_files.absolute_path(export.get(SOURCE_PROFILE, old_home.parent))
    available_roots = root_set(bundled_roots)
    source_ids = {r[0] for r in source_db.execute(f"SELECT id FROM threads WHERE {ACTIVE_WORK}")}
    target_ids = {r[0] for r in db.execute("SELECT id FROM threads WHERE archived=0")}
    target_ids.update(planned_ids)
    projects, aliases = catalog(db)
    position = db.execute("SELECT COALESCE(MAX(position),-1)+1 FROM projects").fetchone()[0]
    overrides = work_files.root_mappings(args.map_root)
    defaults = [(old_home, args.target_home), (old_profile, args.target_profile)]
    workspace_mapping = getattr(args, "workspace_mapping", None)
    if workspace_mapping:
        defaults.extend(work_files.root_mappings([workspace_mapping]))
    target_projects = state.setdefault(PROJECTS, {})
    hosts = state.setdefault(HOSTS, {})
    host_key = f"local:{args.target_home}"
    host_key = next((key for key in hosts if normalized(key) == normalized(host_key)), host_key)
    host = hosts.setdefault(host_key, {})
    mapping, new_projects, new_aliases, root_mappings = {}, [], [], {}
    new_sidebar = 0
    for key, project in export[PROJECTS].items():
        name = project["name"]
        original = old_projects.get(old_map.get(key, old_aliases.get(key)))
        if original is None or root_set(original["roots"]) != root_set(project["rootPaths"]):
            raise ValueError(f"source project export and database disagree for {name}")
        if (key.startswith("g-p-") or backing(original)) and not args.same_chatgpt_account:
            print(f"SKIP {name}: use --same-chatgpt-account if signed into the original account.")
            continue
        old_roots = [work_files.absolute_path(path) for path in project["rootPaths"]]
        roots = [str(work_files.remap(root, overrides, defaults)) for root in old_roots]
        mapped_roots = roots.copy()
        try:
            pid, target_key, roots = find_project(key, original, roots, target_projects,
                                                 projects, aliases, host)
        except ValueError as error:
            print(f"SKIP {name}: {error}.")
            continue
        missing = [root for root in roots
                   if normalized(root) not in available_roots and not Path(root).is_dir()]
        if missing:
            print(f"SKIP {name}: missing project folder(s)")
            for root in missing:
                print(f"  {root}")
            if key.startswith("g-p-"):
                print("  Copy the matching folder from the old PC or use an export that includes it.")
            else:
                print("  Copy or sync these folders, or pass --map-root OLD_FOLDER NEW_FOLDER.")
            continue
        if pid not in projects:
            meta = original["meta"].copy()
            meta.pop("codex.chatGptBackingCreation", None)
            if "codex.localProjectId" in meta:
                meta["codex.localProjectId"] = target_key
            record = dict(original, id=pid, meta=meta, metadata=json.dumps(meta),
                          position=position + len(new_projects), roots=roots)
            new_projects.append(record)
            projects[pid] = record
        if target_key not in aliases:
            new_aliases.append((target_key, pid, original["created_at_ms"]))
            aliases[target_key] = pid
        if target_key not in target_projects:
            entry = dict(project, id=target_key, rootPaths=roots)
            entry.pop("chatGptBackingCreation", None)
            target_projects[target_key] = entry
            new_sidebar += 1
            print(f"RESTORE {name}")
        else:
            print(f"FOUND   {name}")
        host[target_key] = pid
        mapping[key] = target_key
        root_mappings[key] = [
            (old, new) for old, new in zip(old_roots, mapped_roots)
            if normalized(new) in root_set(roots)
        ]

    order = state.setdefault(ORDER, [])
    for old_key in export.get(ORDER, []):
        key = mapping.get(old_key)
        if key is not None and key not in order:
            order.append(key)
    links = state.setdefault(LINKS, {})
    membership = state.setdefault(MEMBERSHIP, {})
    grouped, counts = {}, Counter()
    for thread, link in export[LINKS].items():
        if thread not in source_ids or link["projectKind"] != "local":
            continue
        key = mapping.get(link["projectId"])
        if thread not in target_ids:
            counts["chat absent or archived on target"] += 1
        elif key is None:
            counts["project unavailable"] += 1
        elif thread in links:
            if links[thread].get("projectKind") == "local" and links[thread].get("projectId") == key:
                grouped[thread] = key
                counts["already grouped"] += 1
            else:
                counts["existing target assignment kept"] += 1
        else:
            links[thread] = dict(link, projectId=key)
            cwd = link.get("cwd")
            if isinstance(cwd, str):
                mapped = work_files.mapped_path(cwd, root_mappings[link["projectId"]])
                if normalized(mapped) in available_roots or mapped.is_dir():
                    links[thread]["cwd"] = str(mapped)
            membership[thread] = "local"
            grouped[thread] = key
            counts["new"] += 1
    if LOOSE in state and grouped:
        state[LOOSE] = [thread for thread in state[LOOSE] if thread not in grouped]
    orders = state.setdefault(THREAD_ORDER, {})
    for old_key, old_order in export.get(THREAD_ORDER, {}).items():
        key = mapping.get(old_key)
        if key is None:
            continue
        members = [thread for thread in old_order["threadIds"] if grouped.get(thread) == key]
        if members:
            current = orders.setdefault(key, {"threadIds": []})["threadIds"]
            current.extend(thread for thread in members if thread not in current)
    print(f"Projects available: {len(mapping)} of {len(export[PROJECTS])} ({new_sidebar} new sidebar entries).")
    print(f"Chat assignments to restore: {counts['new']} of {sum(counts.values())}.")
    for status, count in counts.items():
        if status != "new":
            print(f"  {status}: {count}")
    return new_projects, new_aliases, bool(mapping)


def atomic_write(path, contents):
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    staged = Path(temp.name)
    try:
        with temp:
            temp.write(contents)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def apply(db, target_db, target_file, before, state, projects, aliases):
    backup = Path(tempfile.mkdtemp(prefix="project-restore-", dir=target_file.parent))
    (backup / SETTINGS).write_bytes(before)
    with closing(connect(target_db)) as original, closing(sqlite3.connect(backup / DATABASE)) as copy:
        original.backup(copy)
    print(f"Backup: {backup}")
    for project in projects:
        db.execute("INSERT INTO projects (id,name,metadata,position,created_at_ms,updated_at_ms) "
                   "VALUES (:id,:name,:metadata,:position,:created_at_ms,:updated_at_ms)", project)
        db.executemany("INSERT INTO project_roots (project_id,position,path) VALUES (?,?,?)",
                       ((project["id"], i, root) for i, root in enumerate(project["roots"])))
    db.executemany("INSERT INTO project_idempotency_keys (key,project_id,created_at_ms) VALUES (?,?,?)",
                   aliases)
    if target_file.read_bytes() != before:
        raise ValueError("desktop settings changed during restore; fully quit the apps and retry")
    body = (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write(target_file, body)
    try:
        db.commit()
    except sqlite3.Error:
        atomic_write(target_file, before)
        raise
    print("Project restore applied.")


def main(args, *, planned_ids=(), bundled_roots=()):
    if args.apply:
        ensure_app_closed()
    args.target_profile = (args.target_profile or Path.home()).resolve()
    default_home = os.environ.get("CODEX_HOME") or args.target_profile / ".codex"
    args.target_home = Path(args.target_home or default_home).resolve()
    target_db = args.target_home / DATABASE
    if args.source_state.resolve() == target_db.resolve():
        raise ValueError("--source-state must point to the old PC's export")
    target_file = args.target_home / SETTINGS
    before = target_file.read_bytes()
    state = json.loads(before.decode("utf-8-sig"))
    export = json.loads(args.source_projects.read_text(encoding="utf-8-sig"))
    with closing(connect(args.source_state)) as source, closing(connect(target_db, args.apply)) as target:
        source.execute("BEGIN")
        target.execute("BEGIN IMMEDIATE" if args.apply else "BEGIN")
        projects, aliases, mapped = plan(
            args, target, state, export, source,
            planned_ids=planned_ids, bundled_roots=bundled_roots,
        )
        if not args.apply:
            print("Preview only. No project settings were changed.")
        elif mapped and (projects or aliases or state != json.loads(before.decode("utf-8-sig"))):
            apply(target, target_db, target_file, before, state, projects, aliases)
        else:
            print("No changes to apply.")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-projects", required=True, type=Path)
    parser.add_argument("--source-state", required=True, type=Path)
    parser.add_argument("--target-home", type=Path)
    parser.add_argument("--target-profile", type=Path)
    parser.add_argument("--map-root", nargs=2, action="append", default=[], metavar=("OLD", "NEW"))
    parser.add_argument("--same-chatgpt-account", action="store_true")
    parser.add_argument("--apply", action="store_true", help="Write after fully quitting ChatGPT Work and Codex.")
    return parser.parse_args(argv)


if __name__ == "__main__":
    try:
        main(parse_args())
    except (MigrationError, OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
