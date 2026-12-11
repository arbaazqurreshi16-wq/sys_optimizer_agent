"""Guardrails: single-instance PID lock and gated reboot scheduling.

Follows AGENTS.md §4/§5: never force-kill, never reboot blindly, fail
closed on unknown measurements, and handle lockfile I/O errors without
crashing. Standard library only.
"""

import logging
import os
import subprocess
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

_WINDOWS_MESSAGE = (
    "SysOptimizer: High uptime & low memory. Run 'shutdown /a' to cancel."
)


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
    contains this process's PID).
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
    """Structured restart status dict.

    Behaves as a plain ``dict`` with a ``status`` key (one of
    ``disabled``, ``not_needed``, ``dry_run_would_restart``,
    ``scheduled``), exposes ``.status``, compares equal to its status
    string (``status == "disabled"``), and is truthy only when a restart
    was actually scheduled.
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


def _grace_seconds_value(raw):
    try:
        return int(round(float(raw)))
    except (TypeError, ValueError):
        return _DEFAULT_RESTART_GRACE_SECONDS


def _linux_reboot_command(grace_seconds):
    # shutdown(8) takes whole minutes; round up so the delay is never
    # shorter than the configured grace window. Abortable via shutdown -c.
    minutes = int((int(grace_seconds) + 59) // 60) or 1
    return ["shutdown", "-r", "+%d" % minutes]


def evaluate_and_schedule_restart(metrics, config, allow_restart=False,
                                  dry_run=False, force_linux_reboot=False):
    """Evaluate the reboot gate and, if permitted, schedule a reboot.

    A restart triggers only when **all** hold: ``allow_restart`` is true,
    ``uptime_hours >= max_uptime_hours_for_restart``, and
    ``(100 - ram_used_percent) < min_free_ram_percent``. Missing or
    non-numeric measurements fail closed (no restart).

    Windows schedules ``shutdown /r /t <grace> /c "...shutdown /a..."``.
    On other platforms a recommendation is logged and nothing is forced
    unless ``force_linux_reboot`` is true. With ``dry_run`` nothing is
    executed. Returns a :class:`RestartStatus` dict whose ``status`` is
    one of ``disabled``, ``not_needed``, ``dry_run_would_restart`` or
    ``scheduled`` (command failures are reported as ``not_needed`` with
    ``restart_scheduled=False`` and error fields).
    """
    config = config if isinstance(config, dict) else {}
    metrics = metrics if isinstance(metrics, dict) else {}

    max_uptime = _config_number(
        config,
        ("max_uptime_hours_for_restart", "max_uptime_hours",
         "max_uptime_hours_for_reboot"),
        _DEFAULT_MAX_UPTIME_HOURS,
    )
    min_free = _config_number(
        config, ("min_free_ram_percent",), _DEFAULT_MIN_FREE_RAM_PERCENT
    )
    grace_raw = _config_number(
        config, ("restart_grace_seconds",), _DEFAULT_RESTART_GRACE_SECONDS
    )
    grace_seconds = _grace_seconds_value(grace_raw)
    # An explicit config key may also authorise a Linux reboot; the
    # CLI flag of the same name takes the same meaning.
    if not force_linux_reboot and config.get("force_linux_reboot"):
        force_linux_reboot = True

    uptime_hours = _uptime_hours(metrics)
    ram_used = _ram_used_percent(metrics)
    free_ram = (100.0 - ram_used) if ram_used is not None else None

    is_windows = sys.platform.startswith("win")
    conditions_met = (
        uptime_hours is not None
        and free_ram is not None
        and uptime_hours >= max_uptime
        and free_ram < min_free
    )

    command = None
    if conditions_met:
        if is_windows:
            command = [
                "shutdown", "/r", "/t", str(grace_seconds),
                "/c", _WINDOWS_MESSAGE,
            ]
        elif force_linux_reboot:
            command = _linux_reboot_command(grace_seconds)

    def build(status, reason, scheduled=False, executed=False, error=None,
              returncode=None, include_command=True):
        return RestartStatus(
            {
                "status": status,
                "result": status,
                "action": status,
                "reason": reason,
                "allow_restart": bool(allow_restart),
                "dry_run": bool(dry_run),
                "restart_scheduled": bool(scheduled),
                "scheduled": bool(scheduled),
                "command_executed": bool(executed),
                "restart_recommended": bool(allow_restart and conditions_met),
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
                "restart_grace_seconds": grace_seconds,
                "platform": sys.platform,
                "command": command if include_command else None,
                "returncode": returncode if isinstance(returncode, int) else None,
                "error": (str(error) if error is not None else None),
                "error_type": (type(error).__name__ if error is not None else None),
            }
        )

    if not allow_restart:
        result = build("disabled", "Restart disabled (allow_restart=False)",
                       include_command=False)
        logger.info("restart_evaluation status=disabled reason=%s", result["reason"])
        return result

    if uptime_hours is None or ram_used is None:
        result = build(
            "not_needed",
            "Missing uptime/RAM measurements; failing closed (no restart)",
        )
        logger.info("restart_evaluation status=not_needed reason=%s", result["reason"])
        return result

    if not conditions_met:
        result = build(
            "not_needed",
            "Thresholds not met: uptime_hours=%.2f (max %.2f), "
            "free_ram_percent=%.2f (min %.2f)"
            % (uptime_hours, max_uptime, free_ram, min_free),
        )
        logger.info("restart_evaluation status=not_needed reason=%s", result["reason"])
        return result

    if dry_run:
        result = build(
            "dry_run_would_restart",
            "Conditions met; would schedule restart after %ds grace "
            "(dry-run, nothing executed)" % grace_seconds,
        )
        logger.info("restart_evaluation status=dry_run_would_restart uptime_hours=%.2f "
                    "free_ram_percent=%.2f grace_seconds=%s",
                    uptime_hours, free_ram, grace_seconds)
        return result

    if not is_windows and not force_linux_reboot:
        result = build(
            "not_needed",
            "Linux/non-Windows: reboot recommended (uptime_hours=%.2f, "
            "free_ram_percent=%.2f) but not forced; pass "
            "--force-linux-reboot to schedule it" % (uptime_hours, free_ram),
        )
        logger.warning(
            "Reboot recommended but not forced on this platform: "
            "uptime_hours=%.2f max=%.2f free_ram_percent=%.2f min_free=%.2f "
            "grace_seconds=%s (use --force-linux-reboot to schedule)",
            uptime_hours, max_uptime, free_ram, min_free, grace_seconds,
        )
        return result

    # Log the decision with both measurements and thresholds before
    # issuing the (abortable, grace-delayed) shutdown command.
    logger.info(
        "restart_evaluation deciding=schedule uptime_hours=%.2f max_uptime=%.2f "
        "ram_used_percent=%.2f free_ram_percent=%.2f min_free=%.2f "
        "grace_seconds=%s command=%r",
        uptime_hours, max_uptime, ram_used, free_ram, min_free,
        grace_seconds, command,
    )
    try:
        completed = subprocess.run(
            command, timeout=15, capture_output=True, text=True, check=False
        )
    except (subprocess.SubprocessError, PermissionError, OSError) as exc:
        result = build(
            "not_needed",
            "Restart command failed to execute: %s" % exc,
            error=exc,
        )
        logger.warning("restart_command_failed error_type=%s error=%s",
                       type(exc).__name__, exc)
        return result

    returncode = getattr(completed, "returncode", 0)
    if isinstance(returncode, int) and returncode != 0:
        result = build(
            "not_needed",
            "Restart command exited with code %d" % returncode,
            executed=True,
            returncode=returncode,
        )
        logger.warning("restart_command_failed returncode=%d", returncode)
        return result

    result = build(
        "scheduled",
        "Restart scheduled with %ds grace window; cancel with "
        "'shutdown /a' (Windows) or 'shutdown -c' (Linux)" % grace_seconds,
        scheduled=True,
        executed=True,
        returncode=returncode if isinstance(returncode, int) else None,
    )
    logger.info("restart_scheduled grace_seconds=%s command=%r",
                grace_seconds, command)
    return result
