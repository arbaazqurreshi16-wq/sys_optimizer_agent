"""Non-disruptive temp cleanup (and a permanently disabled DNS flush).

Strictly non-disruptive rules (AGENTS.md):
- Clean **only** temporary/stale-cache locations: ``%TEMP%``,
  ``%LOCALAPPDATA%\\Temp``, ``%LOCALAPPDATA%\\Microsoft\\Windows\\INetCache``
  and ``/tmp`` on Linux (plus the OS tempdir, e.g. ``$TMPDIR``).
  ``resolve_target_paths`` filters out anything else, and
  ``clean_directory`` re-checks before touching a tree.
- Remove only items older than ``min_file_age_hours`` (default 2 hours).
- Skip — never close handles for, force-delete, or disturb the owner of —
  any file/directory that is locked/in-use or whose name matches
  ``protected_folder_names`` (case-insensitive).
- Never kill processes, close applications/files, or change system
  settings. DNS flushing is permanently disabled in non-disruptive mode.

Stdlib only, deterministic sorted traversal, symlinked directories are
never followed, and every file operation catches
``(PermissionError, OSError)`` per item without crashing the run.
"""

import os
import subprocess  # noqa: F401  (kept as a patch target; intentionally never called)
import tempfile
import time
from pathlib import Path

# The only locations cleanup may ever touch.
ALLOWED_TEMP_PATH_PATTERNS = (
    "%TEMP%",
    r"%LOCALAPPDATA%\Temp",
    r"%LOCALAPPDATA%\Microsoft\Windows\INetCache",
    "/tmp",
)

_MIN_AGE_SECONDS = 2 * 60 * 60  # default only: items older than 2 hours
DEFAULT_MIN_FILE_AGE_HOURS = 2


def _canonical_key(path):
    """Canonical absolute key for allow-list comparison/deduplication."""
    try:
        resolved = os.path.realpath(
            os.path.expandvars(os.path.expanduser(str(path)))
        )
    except (PermissionError, OSError, ValueError):
        resolved = str(path)
    return os.path.normcase(os.path.abspath(resolved))


def _allowed_root_keys():
    patterns = list(ALLOWED_TEMP_PATH_PATTERNS)
    try:
        patterns.append(tempfile.gettempdir())
    except (PermissionError, OSError, ValueError):
        pass
    keys = []
    seen = set()
    for pattern in patterns:
        if not pattern:
            continue
        key = _canonical_key(pattern)
        # An unexpanded "%TEMP%" on a platform without that variable
        # canonicalises to a literal "%TEMP%" folder name; it will only
        # match a path actually under such a (non-existent) folder.
        if key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def _is_allowed_temp_path(path):
    """True if ``path`` is an allowed temp root or inside one."""
    candidate = _canonical_key(path)
    for root in _allowed_root_keys():
        if candidate == root:
            return True
        prefix = root if root.endswith(os.sep) else root + os.sep
        if candidate.startswith(prefix):
            return True
    return False


def resolve_target_paths(config):
    """Expand env vars in ``config['target_temp_paths']``, temp-only filter.

    ``config`` may be a dict loaded from ``config.json`` (with a
    ``target_temp_paths`` list) or a bare list/tuple/set of path strings.
    ``%VAR%`` references are expanded with :func:`os.path.expandvars`
    (and ``~`` with :func:`os.path.expanduser`). Only paths inside the
    allowed temporary locations (``%TEMP%``, ``%LOCALAPPDATA%\\Temp``,
    ``%LOCALAPPDATA%\\Microsoft\\Windows\\INetCache``, ``/tmp``) that
    actually exist are returned; everything else — documents, project
    folders, system directories — is filtered out. Duplicates are removed,
    preserving first-seen order. Returns a list of path strings.
    """
    if config is None:
        raw_paths = list(ALLOWED_TEMP_PATH_PATTERNS)
    elif isinstance(config, dict):
        raw_value = config.get("target_temp_paths")
        raw_paths = list(ALLOWED_TEMP_PATH_PATTERNS) if raw_value is None else raw_value
    elif isinstance(config, (list, tuple)):
        raw_paths = list(config)
    elif isinstance(config, (set, frozenset)):
        raw_paths = sorted(str(p) for p in config)
    elif isinstance(config, (str, os.PathLike)):
        raw_paths = [config]
    else:
        raw_paths = getattr(config, "target_temp_paths", None) or list(
            ALLOWED_TEMP_PATH_PATTERNS
        )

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
            exists = os.path.exists(expanded)
        except (PermissionError, OSError, ValueError):
            continue
        if not exists:
            continue
        if not _is_allowed_temp_path(expanded):
            continue
        key = _canonical_key(expanded)
        if key in seen:
            continue
        seen.add(key)
        resolved.append(expanded)
    return resolved


def _min_age_seconds(value, kwargs):
    """Resolve the minimum file age (seconds) from arg/aliases/config."""
    chosen = value
    if kwargs:
        for alias in ("min_age_hours", "min_age", "age_hours", "min_file_age"):
            if kwargs.get(alias) is not None:
                chosen = kwargs[alias]
                break
        config = kwargs.get("config")
        if chosen is value and isinstance(config, dict):
            chosen = config.get("min_file_age_hours", chosen)
    try:
        hours = float(DEFAULT_MIN_FILE_AGE_HOURS if chosen is None else chosen)
    except (TypeError, ValueError):
        hours = float(DEFAULT_MIN_FILE_AGE_HOURS)
    if hours < 0:
        hours = 0.0
    return hours * 3600.0


def _protected_set(protected_names):
    if protected_names is None:
        return set()
    if isinstance(protected_names, str):
        return {protected_names.lower()}
    if isinstance(protected_names, dict):
        return {str(name).lower() for name in protected_names.keys()}
    try:
        return {str(name).lower() for name in protected_names}
    except TypeError:
        return {str(protected_names).lower()}


def clean_directory(path, protected_names=None, dry_run=True,
                    min_file_age_hours=DEFAULT_MIN_FILE_AGE_HOURS, **kwargs):
    """Remove stale temp files/subdirectories older than the minimum age.

    Non-disruptive guarantees:
    - ``path`` (and everything under it) must be inside an allowed temp
      location (see :func:`resolve_target_paths`); otherwise nothing is
      touched and the refusal is counted in ``skipped_locked``.
    - Only items older than ``min_file_age_hours`` (default: 2 hours;
      aliases ``min_age_hours``/``config`` are also honoured) are removed.
    - Any file or directory whose name matches ``protected_names``
      (case-insensitive) is skipped entirely — never descended into,
      never deleted.
    - Locked/in-use items are skipped and counted: handles are never
      closed and owning processes are never disturbed or killed.
    - Symlinked directories are not followed (the link itself is treated
      as a file item; a protected link name is still skipped).
    - A subdirectory is removed only if it was already older than the
      minimum age *before* its contents were processed and it is (or, in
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
    protected = _protected_set(kwargs.get("protected_folder_names", protected_names)
                               if "protected_folder_names" in kwargs
                               else protected_names)
    result = {
        "path": str(root),
        "files_removed": 0,
        "dirs_removed": 0,
        "bytes_freed": 0,
        "skipped_locked": 0,
    }

    # Temp-only guard: never touch anything outside the allowed locations.
    try:
        allowed = _is_allowed_temp_path(str(root))
    except (PermissionError, OSError, ValueError):
        allowed = False
    if not allowed:
        result["skipped_locked"] += 1
        return result

    # Never descend into a protected root folder either.
    try:
        root_name = Path(str(root)).name.lower()
    except (OSError, ValueError):
        root_name = ""
    if root_name and root_name in protected:
        return result

    cutoff = time.time() - _min_age_seconds(min_file_age_hours, kwargs)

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
            # Protected names match files and directories alike: skip
            # without descending, deleting, or disturbing the item.
            if entry.name.lower() in protected:
                would_be_empty = False
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                stat_result = entry.stat(follow_symlinks=False)
            except (PermissionError, OSError):
                result["skipped_locked"] += 1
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
                            # Locked/in-use or non-empty: leave it alone.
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
                            # Locked/in-use: skip it. Never close its
                            # handle or disturb the owning process.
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
    """Permanently disabled in non-disruptive mode.

    Flushing the DNS cache changes system state, so this never runs any
    command and never changes any setting. It always returns ``False``
    (nothing was flushed), regardless of ``dry_run`` or configuration.
    Kept for backward-compatible call/import sites only.
    """
    _ = dry_run  # intentionally unused: flushing is permanently disabled
    return False
