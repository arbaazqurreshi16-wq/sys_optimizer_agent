"""Safe temp-directory cleanup and DNS cache flushing.

Follows AGENTS.md: stdlib only, deterministic sorted traversal, protected
folders are never descended into, symlinked directories are never followed,
and every file operation catches ``(PermissionError, OSError)`` per item
without crashing the run.
"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

_MIN_AGE_SECONDS = 2 * 60 * 60  # only items older than 2 hours are removed


def resolve_target_paths(config):
    """Expand env vars in ``config['target_temp_paths']`` and keep existing paths.

    ``config`` may be a dict loaded from ``config.json`` (with a
    ``target_temp_paths`` list) or a bare list/tuple/set of path strings.
    ``%VAR%`` references are expanded with :func:`os.path.expandvars`
    (and ``~`` with :func:`os.path.expanduser`); non-existent paths and
    duplicates are filtered out, preserving first-seen order.
    Returns a list of path strings.
    """
    if config is None:
        raw_paths = []
    elif isinstance(config, dict):
        raw_paths = config.get("target_temp_paths") or []
    elif isinstance(config, (list, tuple)):
        raw_paths = list(config)
    elif isinstance(config, (set, frozenset)):
        raw_paths = sorted(str(p) for p in config)
    elif isinstance(config, (str, os.PathLike)):
        raw_paths = [config]
    else:
        raw_paths = getattr(config, "target_temp_paths", []) or []

    resolved = []
    seen = set()
    for raw in raw_paths:
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        try:
            expanded = os.path.expandvars(os.path.expanduser(text))
        except (PermissionError, OSError, ValueError):
            continue
        try:
            if not os.path.exists(expanded):
                continue
        except (PermissionError, OSError, ValueError):
            continue
        key = os.path.normcase(os.path.abspath(expanded))
        if key in seen:
            continue
        seen.add(key)
        resolved.append(expanded)
    return resolved


def clean_directory(path, protected_names=None, dry_run=True):
    """Remove files/subdirectories older than 2 hours under ``path``.

    - Folders whose name matches ``protected_names`` (case-insensitive)
      are never descended into or deleted.
    - Symlinked directories are not followed (the link itself is treated
      as a file item).
    - A subdirectory is removed only if it was already older than
      2 hours *before* its contents were processed and it is (or, in
      dry-run mode, would become) empty. The root ``path`` itself is
      never removed.
    - ``(PermissionError, OSError)`` on any single item is caught,
      counted in ``skipped_locked``, and processing continues.
    - With ``dry_run=True`` (default) nothing is deleted, but the counts
      and ``bytes_freed`` describe what *would* be removed.

    Returns ``{path, files_removed, dirs_removed, bytes_freed,
    skipped_locked}`` where ``path`` is ``str(path)``.
    """
    root = os.fspath(path) if isinstance(path, os.PathLike) else str(path)
    protected = {str(name).lower() for name in (protected_names or [])}
    result = {
        "path": str(root),
        "files_removed": 0,
        "dirs_removed": 0,
        "bytes_freed": 0,
        "skipped_locked": 0,
    }

    # Never descend into a protected root folder either.
    try:
        root_name = Path(str(root)).name.lower()
    except (OSError, ValueError):
        root_name = ""
    if root_name and root_name in protected:
        return result

    cutoff = time.time() - _MIN_AGE_SECONDS

    def process(dir_path):
        """Process one directory; return True if it is/would become empty."""
        try:
            with os.scandir(dir_path) as iterator:
                # Sort per directory for deterministic order; only this
                # one directory's entries are held in memory at a time.
                entries = sorted(list(iterator), key=lambda e: e.name)
        except (PermissionError, OSError):
            result["skipped_locked"] += 1
            return False

        would_be_empty = True
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                stat_result = entry.stat(follow_symlinks=False)
            except (PermissionError, OSError):
                result["skipped_locked"] += 1
                would_be_empty = False
                continue

            if is_dir and entry.name.lower() in protected:
                # Protected folder: never descend, never delete.
                would_be_empty = False
                continue

            if is_dir:
                # Capture the subdirectory's age before cleaning inside
                # it: deleting children updates its mtime to "now".
                subdir_mtime = stat_result.st_mtime
                subdir_empty = process(entry.path)
                if subdir_empty and subdir_mtime < cutoff:
                    if dry_run:
                        result["dirs_removed"] += 1
                    else:
                        try:
                            os.rmdir(entry.path)
                            result["dirs_removed"] += 1
                        except (PermissionError, OSError):
                            result["skipped_locked"] += 1
                            would_be_empty = False
                else:
                    would_be_empty = False
            else:
                if stat_result.st_mtime < cutoff:
                    if dry_run:
                        result["files_removed"] += 1
                        result["bytes_freed"] += int(stat_result.st_size)
                    else:
                        try:
                            os.remove(entry.path)
                        except (PermissionError, OSError):
                            result["skipped_locked"] += 1
                            would_be_empty = False
                        else:
                            result["files_removed"] += 1
                            result["bytes_freed"] += int(stat_result.st_size)
                else:
                    would_be_empty = False
        return would_be_empty

    try:
        process(str(root))
    except (PermissionError, OSError):
        result["skipped_locked"] += 1
    return result


def flush_dns(dry_run=True):
    """Flush the DNS cache. Returns True only if the flush ran and succeeded.

    Windows runs ``ipconfig /flushdns``; on Linux ``resolvectl flush-caches``
    is run only if available (``shutil.which``). The command is executed
    with ``subprocess.run(..., timeout=15)``. With ``dry_run=True``
    (default) nothing is executed and False is returned. Timeouts and
    OS errors are caught and reported as False; this function never raises
    for a failed flush and never kills any process.
    """
    if dry_run:
        return False

    if sys.platform.startswith("win"):
        command = ["ipconfig", "/flushdns"]
    else:
        if shutil.which("resolvectl") is None:
            return False
        command = ["resolvectl", "flush-caches"]

    try:
        completed = subprocess.run(
            command, timeout=15, capture_output=True, text=True, check=False
        )
    except (subprocess.SubprocessError, PermissionError, OSError):
        return False
    return getattr(completed, "returncode", 1) == 0
