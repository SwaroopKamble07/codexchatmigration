"""Path mapping and verified, non-overwriting folder transfers for Windows Work."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import tempfile

from codex_work_chat_migrator import MigrationError


def local_path(value) -> Path:
    """Compare ordinary Windows paths and SQLite's extended-length spelling."""
    text = os.fspath(value)
    if text[:8].casefold() == "\\\\?\\unc\\":
        text = "\\\\" + text[8:]
    elif re.match(r"^\\\\\?\\[a-z]:\\", text, re.I):
        text = text[4:]
    return Path(text)


def mapped_path(path, mappings):
    """The most specific explicit folder wins, including for descendants."""
    source = local_path(path)
    for old, new in sorted(mappings, key=lambda pair: len(local_path(pair[0]).parts), reverse=True):
        old = local_path(old)
        if source.is_relative_to(old):
            return Path(new) / source.relative_to(old)
    return source


def root_mappings(overrides):
    mappings = {}
    for old, new in overrides:
        original, replacement = local_path(old), local_path(new)
        if not original.is_absolute() or not replacement.is_absolute() or ".." in original.parts + replacement.parts:
            raise MigrationError("--map-root needs two absolute folder paths without '..'.")
        if original in mappings and mappings[original] != replacement:
            raise MigrationError(f"Two destinations were supplied for {original}.")
        mappings[original] = replacement
    return list(mappings.items())


def safe_relative(key: str) -> Path:
    """A manifest uses portable relative names, even when read on POSIX."""
    if not isinstance(key, str) or not key or "\\" in key:
        raise MigrationError(f"Invalid relative file name in export: {key!r}")
    for part in key.split("/"):
        if (part in ("", ".", "..") or part.endswith((" ", ".")) or
                re.search(r'[<>:"|?*\x00-\x1f]', part) or PureWindowsPath(part).is_reserved()):
            raise MigrationError(f"Invalid relative file name in export: {key!r}")
    return Path(*key.split("/"))


def check_path(path: Path) -> None:
    """Check every existing component, including ancestors above a missing leaf."""
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            return
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise MigrationError(f"Link or reparse point in transfer path: {component}")
        if component != path and not stat.S_ISDIR(info.st_mode):
            raise MigrationError(f"A file occupies a required directory: {component}")


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def raise_walk_error(error):
    raise error


def pack_folder(source: Path, destination: Path) -> dict:
    """Store regular files, empty directories and a digest for each copied file."""
    check_path(source)
    if not source.is_dir():
        raise MigrationError(f"Folder is missing: {source}")
    if destination.is_relative_to(source):
        raise MigrationError(f"Choose an export folder outside {source}.")
    destination.mkdir(parents=True)
    entries = {}
    for parent, directories, files in os.walk(source, onerror=raise_walk_error):
        for name in sorted(directories + files):
            item = Path(parent) / name
            key = item.relative_to(source).as_posix()
            relative = safe_relative(key)
            check_path(item)
            target = destination / relative
            if item.is_dir():
                target.mkdir()
                entries[key] = None
            elif item.is_file():
                shutil.copy2(item, target)
                entries[key] = hash_file(target)
            else:
                raise MigrationError(f"Expected a regular file or directory: {item}")
    return entries


def inspect_folder(source: Path, target: Path, entries: dict):
    """Check packaged bytes and distinguish missing files from target conflicts."""
    check_path(source)
    if not source.is_dir():
        raise MigrationError(f"Export is incomplete. Copy the whole folder again: {source}")
    if target.is_relative_to(source) or source.is_relative_to(target):
        raise MigrationError(f"Transfer source and destination overlap: {target}")
    if not isinstance(entries, dict):
        raise MigrationError(f"Invalid file list in export: {source}")
    missing, conflicts = [], []
    seen = set()
    for key, digest in entries.items():
        relative = safe_relative(key)
        if key.casefold() in seen or (digest is not None and (
                not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest))):
            raise MigrationError(f"Invalid file list entry: {source / relative}")
        seen.add(key.casefold())
        item = source / relative
        check_path(item)
        if digest is None:
            valid = item.is_dir()
        else:
            valid = item.is_file() and hash_file(item) == digest
        if not valid:
            raise MigrationError(f"Export file missing or changed. Recopy the export: {item}")
    for key, digest in [("", None), *entries.items()]:
        dest = target / key
        try:
            check_path(dest)
        except MigrationError as error:
            conflicts.append(str(error))
            continue
        if not dest.exists():
            missing.append((key, digest))
        elif digest is None:
            if not dest.is_dir():
                conflicts.append(str(dest))
        elif not dest.is_file() or hash_file(dest) != digest:
            conflicts.append(str(dest))
    return missing, conflicts


def install_missing(source: Path, target: Path, missing) -> None:
    """An interrupted transfer leaves complete files that a retry can verify."""
    for key, digest in missing:
        dest = target / key
        check_path(dest)
        if digest is None:
            dest.mkdir(parents=True, exist_ok=True)
            continue
        item = source / key
        check_path(item)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".work-copy-", delete=False) as temp:
            staged = Path(temp.name)
        try:
            shutil.copy2(item, staged)
            if hash_file(staged) != digest:
                raise MigrationError(f"Export changed during copy: {item}")
            try:
                if os.name == "nt":
                    staged.rename(dest)
                else:
                    os.link(staged, dest)
            except FileExistsError:
                check_path(dest)
                if not dest.is_file() or hash_file(dest) != digest:
                    raise MigrationError(f"Destination changed during copy. Preview again: {dest}")
        finally:
            staged.unlink(missing_ok=True)
