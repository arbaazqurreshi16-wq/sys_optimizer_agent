"""Guardrails: PID lockfile + permanently disabled restarts.

Strictly non-disruptive mode (AGENTS.md §4):
- The PID lock still prevents overlapping optimizer runs.
- Restarts are **permanently disabled in non-disruptive mode**: this module
  contains no reboot/restart command at all and
  :func:`evaluate_and_schedule_restart` always reports ``disabled`` —
  under every condition, including ``allow_restart=True``,
  ``force_linux_reboot=True``, a hostile ``config``, or exceeded
  uptime/RAM thresholds. Nothing here closes files/applications, kills
  processes, or changes system settings.
"""

import logging
import os
import subprocess  # noqa: F401  (kept as a patch target; intentionally never called)
import sys
import time
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_LOCK_PATH = Path("logs/optimizer.lock")
LOCK_PATH = DEFAULT_LOCK_PATH
STALE_LOCK_SECONDS = 60 * 60  # locks older than 60 minutes are stale
LOCK_STALE_SECONDS = STALE_LOCK_SECONDS

_DEFAULT_MAX_UPTIME_HOURS = 72
_DEFAULT_MIN_FREE_RAM_PERCENT = 15.0
_DEFAULT_RESTART_GRACE_SECONDS = 90

RESTART_DISABLED_REASON = (
    "Restarts are permanently disabled in non-disruptive mode"
)
PERMANENTLY_DISABLED_REASON = RESTART_DISABLED_REASON


class AlreadyRunningError(RuntimeError):
    """Raised when another (non-stale) optimizer instance holds the lock."""


# Compatibility aliases for the lock error / classes below.
LockAlreadyHeldError = AlreadyRunningError
OptimizerLockError = AlreadyRunningError


def _is_stale_lock(lock_path, stale_seconds):
    """True if the lockfile is missing or older than ``stale_seconds``."""
    try:
        mtime = os.stat(lock_path).st_mtime
    except FileNotFoundError:
        return True
    except (PermissionError, OSError):
        # Cannot prove the lock is stale: fail closed.
        return False
    return (time.time() - mtime) > stale_seconds


class PIDLock:
    """PID lockfile context manager preventing overlapping optimizer runs.

    On entry the current PID is written to ``lock_path``
    (default ``logs/optimizer.lock``). A pre-existing lock younger than
    ``stale_seconds`` (default 60 minutes) raises
    :class:`AlreadyRunningError`; an older lock is removed automatically
    and replaced. On exit the lockfile is removed (only if it still
    contains this process's PID). The lock never signals, closes, or
    otherwise disturbs any other process.
    """

    def __init__(self, lock_path=None, stale_seconds=STALE_LOCK_SECONDS,
                 path=None, stale_after_seconds=None):
        chosen = path if path is not None else lock_path
        self.lock_path = Path(chosen) if chosen is not None else DEFAULT_LOCK_PATH
        if stale_after_seconds is not None:
            stale_seconds = stale_after_seconds
        self.stale_seconds = stale_seconds
        self.pid = os.getpid()
        self._acquired = False

    def acquire(self):
        if self._acquired:
            raise AlreadyRunningError(
                "Optimizer lock already acquired by this instance: %s" % self.lock_path
            )
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        except (PermissionError, OSError) as exc:
            raise AlreadyRunningError(
                "Cannot create lock directory for %s: %s" % (self.lock_path, exc)
            ) from exc

        for _attempt in range(3):
            if os.path.exists(self.lock_path):
                if _is_stale_lock(self.lock_path, self.stale_seconds):
                    try:
                        os.remove(self.lock_path)
                    except FileNotFoundError:
                        pass
                    except (PermissionError, OSError) as exc:
                        raise AlreadyRunningError(
                            "Stale optimizer lock could not be cleared "
                            "%s: %s" % (self.lock_path, exc)
                        ) from exc
                else:
                    raise AlreadyRunningError(
                        "Another optimizer instance is already running "
                        "(lock: %s)" % self.lock_path
                    )
            try:
                fd = os.open(
                    self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                )
            except FileExistsError:
                # Lost a race with another starter; loop re-evaluates
                # staleness, otherwise the next iteration raises.
                if _is_stale_lock(self.lock_path, self.stale_seconds):
                    continue
                raise AlreadyRunningError(
                    "Another optimizer instance is already running "
                    "(lock: %s)" % self.lock_path
                )
            except (PermissionError, OSError) as exc:
                raise AlreadyRunningError(
                    "Cannot create optimizer lock %s: %s" % (self.lock_path, exc)
                ) from exc
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write("%d\n" % self.pid)
            except (PermissionError, OSError) as exc:
                # Best effort: do not leave a half-created lock behind.
                try:
                    os.remove(self.lock_path)
                except (PermissionError, OSError):
                    pass
                raise AlreadyRunningError(
                    "Cannot write optimizer lock %s: %s" % (self.lock_path, exc)
                ) from exc
            self._acquired = True
            return self
        raise AlreadyRunningError(
            "Another optimizer instance is already running (lock: %s)"
            % self.lock_path
        )

    def release(self):
        if not self._acquired:
            return False
        self._acquired = False
        try:
            content = self.lock_path.read_text(encoding="utf-8", errors="ignore")
        except (PermissionError, OSError):
            return False
        tokens = content.strip().split()
        if tokens and tokens[0] != str(self.pid):
            # Another instance replaced the lock; leave it alone.
            return False
        try:
            os.remove(self.lock_path)
        except (PermissionError, OSError):
            return False
        return True

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()
        return False


# Compatibility aliases (callers/tests use several natural names).
PidLock = PIDLock
PIDLockFile = PIDLock
OptimizerLock = PIDLock
FileLock = PIDLock
LockFile = PIDLock


@contextmanager
def pid_lock(lock_path=None, stale_seconds=STALE_LOCK_SECONDS, path=None):
    """Context manager form of :class:`PIDLock`."""
    with PIDLock(lock_path, stale_seconds=stale_seconds, path=path) as lock:
        yield lock


lockfile = pid_lock
lock_file = pid_lock
optimizer_lock = pid_lock
acquire_lock = pid_lock


class RestartStatus(dict):
    """Structured restart status dict (non-disruptive mode).

    Behaves as a plain ``dict`` whose ``status`` is always ``disabled``
    now, exposes ``.status``, compares equal to its status string
    (``status == "disabled"``), and is never truthy because no restart
    is ever scheduled.
    """

    @property
    def status(self):
        return self.get("status")

    def __eq__(self, other):
        if isinstance(other, str):
            return self.get("status") == other
        return super().__eq__(other)

    def __bool__(self):
        return bool(self.get("restart_scheduled"))


def _config_number(config, keys, default):
    if isinstance(config, dict):
        for key in keys:
            if config.get(key) is not None:
                try:
                    return float(config[key])
                except (TypeError, ValueError):
                    return float(default)
    return float(default)


def _metric_number(metrics, keys):
    if isinstance(metrics, dict):
        for key in keys:
            if metrics.get(key) is not None:
                try:
                    return float(metrics[key])
                except (TypeError, ValueError):
                    return None
    return None


def _uptime_hours(metrics):
    value = _metric_number(metrics, ("system_uptime_hours", "uptime_hours"))
    if value is not None:
        return value
    seconds = _metric_number(metrics, ("system_uptime_seconds", "uptime_seconds"))
    if seconds is not None:
        return seconds / 3600.0
    return None


def _ram_used_percent(metrics):
    value = _metric_number(
        metrics,
        ("ram_used_percent", "ram_percent", "memory_used_percent", "memory_percent"),
    )
    if value is not None:
        return value
    free_percent = _metric_number(
        metrics, ("free_ram_percent", "available_ram_percent", "ram_free_percent")
    )
    if free_percent is not None:
        return 100.0 - free_percent
    total = _metric_number(metrics, ("total_ram_mb", "total_memory_mb"))
    available = _metric_number(
        metrics, ("available_ram_mb", "available_memory_mb", "available_ram")
    )
    if total is not None and available is not None and total > 0:
        return 100.0 * (1.0 - available / total)
    used = _metric_number(metrics, ("used_ram_mb", "used_memory_mb"))
    if total is not None and used is not None and total > 0:
        return 100.0 * used / total
    return None


def evaluate_and_schedule_restart(metrics, config, allow_restart=False,
                                  dry_run=False, force_linux_reboot=False):
    """Report the restart status — always ``disabled``, never act.

    Restarts are permanently disabled in non-disruptive mode. This
    function never triggers a restart, closes anything, kills any
    process, or changes any system setting — under *any* condition:
    ``allow_restart=True``, ``force_linux_reboot=True``, a config with
    ``allow_restart: true``, ``dry_run=False``, or exceeded uptime/RAM
    thresholds all make no difference. The requested flags are recorded
    for transparency/logging only.

    Returns a :class:`RestartStatus` dict with ``status == "disabled"``,
    ``restart_scheduled == False``, ``command_executed == False``,
    ``command is None`` and reason
    ``"Restarts are permanently disabled in non-disruptive mode"``,
    plus the measured/threshold values that were supplied.
    """
    config = config if isinstance(config, dict) else {}
    metrics = metrics if isinstance(metrics, dict) else {}

    allow_requested = bool(allow_restart or config.get("allow_restart"))
    force_requested = bool(force_linux_reboot or config.get("force_linux_reboot"))

    max_uptime = _config_number(
        config,
        ("max_uptime_hours_for_restart", "max_uptime_hours",
         "max_uptime_hours_for_reboot"),
        _DEFAULT_MAX_UPTIME_HOURS,
    )
    min_free = _config_number(
        config, ("min_free_ram_percent",), _DEFAULT_MIN_FREE_RAM_PERCENT
    )
    grace_seconds = _config_number(
        config, ("restart_grace_seconds",), _DEFAULT_RESTART_GRACE_SECONDS
    )
    grace_value = int(round(grace_seconds))

    uptime_hours = _uptime_hours(metrics)
    ram_used = _ram_used_percent(metrics)
    free_ram = (100.0 - ram_used) if ram_used is not None else None

    result = RestartStatus(
        {
            "status": "disabled",
            "result": "disabled",
            "action": "disabled",
            "reason": RESTART_DISABLED_REASON,
            "mode": "non_disruptive",
            "non_disruptive_mode": True,
            "permanently_disabled": True,
            "allow_restart": False,
            "allow_restart_requested": allow_requested,
            "allow_restart_effective": False,
            "force_linux_reboot": False,
            "force_linux_reboot_requested": force_requested,
            "dry_run": bool(dry_run),
            "restart_scheduled": False,
            "scheduled": False,
            "command_executed": False,
            "restart_recommended": False,
            "uptime_hours": (
                round(uptime_hours, 2) if uptime_hours is not None else None
            ),
            "system_uptime_hours": (
                round(uptime_hours, 2) if uptime_hours is not None else None
            ),
            "ram_used_percent": round(ram_used, 2) if ram_used is not None else None,
            "free_ram_percent": round(free_ram, 2) if free_ram is not None else None,
            "max_uptime_hours_for_restart": max_uptime,
            "min_free_ram_percent": min_free,
            "restart_grace_seconds": grace_value,
            "platform": sys.platform,
            "command": None,
            "returncode": None,
            "error": None,
            "error_type": None,
        }
    )

    message = (
        "%s (requested_allow_restart=%s, requested_force_linux_reboot=%s); "
        "no restart will be triggered under any condition"
        % (RESTART_DISABLED_REASON, allow_requested, force_requested)
    )
    if allow_requested or force_requested:
        logger.warning(message)
    else:
        logger.info(message)
    return result
