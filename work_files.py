"""Path mapping and verified, non-overwriting folder transfers for Windows Work."""

from __future__ import annotations

import hashlib
import ntpath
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


def absolute_path(path) -> Path:
    value = local_path(path)
    if not value.is_absolute() or ".." in value.parts or value.drive.startswith(("\\\\?\\", "\\\\.\\")):
        raise MigrationError(f"Expected an absolute folder path: {path}")
    if len(value.parts) > 1:
        safe_relative("/".join(value.parts[1:]))
    return value


def remap(path, overrides, defaults):
    source = local_path(path)
    if any(source.is_relative_to(old) for old, _ in overrides):
        return mapped_path(source, overrides)
    return mapped_path(source, defaults)


def root_mappings(overrides):
    mappings = {}
    for old, new in overrides:
        original, replacement = absolute_path(old), absolute_path(new)
        if original in mappings and mappings[original] != replacement:
            raise MigrationError(f"Two destinations were supplied for {original}.")
        mappings[original] = replacement
    return list(mappings.items())


def safe_relative(key: str) -> Path:
    """A manifest uses portable relative names, even when read on POSIX."""
    if not isinstance(key, str) or not key or "\\" in key:
        raise MigrationError(f"Invalid relative file name in export: {key!r}")
    parts = key.split("/")
    for part in parts:
        reserved = ntpath.isreserved(part) if hasattr(ntpath, "isreserved") else PureWindowsPath(part).is_reserved()
        if (part in ("", ".", "..") or part.endswith((" ", ".")) or
                re.search(r'[<>:"|?*\x00-\x1f]', part) or reserved):
            raise MigrationError(f"Invalid relative file name in export: {key!r}")
    return Path(*parts)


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


def validate_folder(source: Path, entries: dict) -> None:
    """Verify all manifest paths and bytes before applying a migration."""
    check_path(source)
    if not source.is_dir():
        raise MigrationError(f"Export is incomplete. Copy the whole folder again: {source}")
    if not isinstance(entries, dict):
        raise MigrationError(f"Invalid file list in export: {source}")
    seen = {}
    for key, digest in entries.items():
        relative = safe_relative(key)
        if key.casefold() in seen or (digest is not None and (
                not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest))):
            raise MigrationError(f"Invalid file list entry: {source / relative}")
        seen[key.casefold()] = digest
        item = source / relative
        check_path(item)
        if digest is None:
            valid = item.is_dir()
        else:
            valid = item.is_file() and hash_file(item) == digest
        if not valid:
            raise MigrationError(f"Export file missing or changed. Recopy the export: {item}")
    for key in seen:
        parent, separator, _ = key.rpartition("/")
        if separator and (parent not in seen or seen[parent] is not None):
            raise MigrationError(f"Export file list lacks its parent directory: {source / key}")


def inspect_folder(source: Path, target: Path, entries: dict):
    """Distinguish missing files from target conflicts after validating the payload."""
    if target.is_relative_to(source) or source.is_relative_to(target):
        raise MigrationError(f"Transfer source and destination overlap: {target}")
    missing, conflicts = [], []
    for key, digest in [("", None), *entries.items()]:
        dest = target / key
        try:
            check_path(dest)
        except (MigrationError, OSError) as error:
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
            shutil.copyfile(item, staged)
            if hash_file(staged) != digest:
                raise MigrationError(f"Export changed during copy: {item}")
            with staged.open("r+b") as copied:
                os.fsync(copied.fileno())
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
