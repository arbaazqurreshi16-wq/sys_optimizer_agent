"""System metric collection using only ``psutil`` and the standard library.

Deterministic, single-threaded, and low-memory: processes are streamed via
``psutil.process_iter`` and only the current top-5 summary is retained.
"""

import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil

_MB = 1024 * 1024
_GB = 1024 * 1024 * 1024


def _system_drive_path():
    """Return the anchor (drive root) of the current interpreter/system."""
    for candidate in (sys.executable, str(Path.cwd())):
        try:
            anchor = Path(candidate).anchor
        except (OSError, ValueError):
            continue
        if anchor:
            return anchor
    return Path(__file__).resolve().anchor or "."


def _top_processes(limit=5):
    """Return the ``limit`` processes with largest RSS, sorted deterministically."""
    candidates = []
    try:
        process_iter = psutil.process_iter(["pid", "name", "memory_info"])
    except (psutil.Error, OSError, AttributeError, TypeError, ValueError):
        return []
    for proc in process_iter:
        try:
            info = getattr(proc, "info", None) or {}
            memory_info = info.get("memory_info")
            if memory_info is None:
                # Fallback for process objects exposing the method API.
                memory_info = proc.memory_info()
            rss = float(getattr(memory_info, "rss", 0) or 0)
            pid = info.get("pid")
            if pid is None:
                pid = getattr(proc, "pid", 0)
            name = info.get("name")
            if not name:
                try:
                    name = proc.name()
                except (psutil.Error, OSError, AttributeError, TypeError):
                    name = "unknown"
            name = name or "unknown"
            candidates.append(
                {
                    "name": str(name),
                    "pid": int(pid),
                    "rss_mb": round(rss / _MB, 2),
                    "_rss_bytes": rss,
                }
            )
            # Keep at most ``limit`` candidates (bounded memory): sort the
            # tiny list deterministically and drop the overflow.
            candidates.sort(key=lambda p: (-p["_rss_bytes"], p["name"], p["pid"]))
            del candidates[limit:]
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
            psutil.Error,
            OSError,
            AttributeError,
            TypeError,
            ValueError,
        ):
            # Process vanished or is inaccessible: skip it, never crash.
            continue
    # Deterministic ordering: RSS descending, then name, then pid.
    candidates.sort(key=lambda p: (-p["_rss_bytes"], p["name"], p["pid"]))
    top = candidates[:limit]
    for entry in top:
        del entry["_rss_bytes"]
    return top


def collect_system_metrics():
    """Capture a snapshot of system metrics via ``psutil``.

    Returns a dict with canonical keys:
    ``timestamp`` (ISO 8601, UTC), ``cpu_percent`` (measured over a
    1-second interval), ``total_ram_mb``, ``available_ram_mb``,
    ``ram_used_percent``, ``swap_used_percent``,
    ``system_drive_free_gb``, ``system_uptime_hours``, and
    ``top_5_memory_processes`` (list of ``{name, pid, rss_mb}``).
    A few shorter alias keys are included for caller convenience.
    """
    timestamp = datetime.now(timezone.utc).isoformat()

    try:
        cpu_percent = float(psutil.cpu_percent(interval=1.0))
    except (psutil.Error, OSError, AttributeError, TypeError, ValueError):
        cpu_percent = 0.0

    try:
        virtual = psutil.virtual_memory()
        total_ram_mb = round(float(virtual.total) / _MB, 2)
        available_ram_mb = round(float(virtual.available) / _MB, 2)
        ram_used_percent = round(float(virtual.percent), 2)
    except (psutil.Error, OSError, AttributeError, TypeError, ValueError):
        total_ram_mb = 0.0
        available_ram_mb = 0.0
        ram_used_percent = 0.0

    try:
        swap_used_percent = round(float(psutil.swap_memory().percent), 2)
    except (psutil.Error, OSError, AttributeError, TypeError, ValueError):
        swap_used_percent = 0.0

    try:
        system_drive_free_gb = round(
            float(psutil.disk_usage(_system_drive_path()).free) / _GB, 2
        )
    except (psutil.Error, OSError, AttributeError, TypeError, ValueError):
        system_drive_free_gb = 0.0

    try:
        system_uptime_hours = round(
            max(0.0, time.time() - float(psutil.boot_time())) / 3600.0, 2
        )
    except (psutil.Error, OSError, AttributeError, TypeError, ValueError):
        system_uptime_hours = 0.0

    top_processes = _top_processes(5)

    return {
        "timestamp": timestamp,
        "cpu_percent": round(cpu_percent, 2),
        "total_ram_mb": total_ram_mb,
        "available_ram_mb": available_ram_mb,
        "ram_used_percent": ram_used_percent,
        "ram_percent": ram_used_percent,
        "swap_used_percent": swap_used_percent,
        "swap_percent": swap_used_percent,
        "system_drive_free_gb": system_drive_free_gb,
        "disk_free_gb": system_drive_free_gb,
        "system_uptime_hours": system_uptime_hours,
        "uptime_hours": system_uptime_hours,
        "top_5_memory_processes": top_processes,
        "top_processes": top_processes,
        "top_memory_processes": top_processes,
        "top_5_processes": top_processes,
    }


def _available_ram_mb(snapshot):
    """Best-effort available RAM (MB) from a metrics snapshot."""
    if not snapshot:
        return 0.0
    for key in (
        "available_ram_mb",
        "avail_ram_mb",
        "available_memory_mb",
        "available_ram",
    ):
        if snapshot.get(key) is not None:
            return float(snapshot[key])
    total = snapshot.get("total_ram_mb", snapshot.get("total_memory_mb"))
    used_percent = snapshot.get(
        "ram_used_percent", snapshot.get("ram_percent", snapshot.get("memory_percent"))
    )
    if total is not None and used_percent is not None:
        return float(total) * (1.0 - float(used_percent) / 100.0)
    used_mb = snapshot.get("used_ram_mb", snapshot.get("used_memory_mb"))
    if total is not None and used_mb is not None:
        return float(total) - float(used_mb)
    return 0.0


def _free_disk_gb(snapshot):
    """Best-effort system-drive free space (GB) from a metrics snapshot."""
    if not snapshot:
        return 0.0
    for key in (
        "system_drive_free_gb",
        "disk_free_gb",
        "drive_free_gb",
        "free_disk_gb",
        "system_drive_free",
        "disk_free",
    ):
        if snapshot.get(key) is not None:
            return float(snapshot[key])
    for key in ("system_drive_free_mb", "disk_free_mb", "drive_free_mb", "free_disk_mb"):
        if snapshot.get(key) is not None:
            return float(snapshot[key]) / 1024.0
    return 0.0


def compute_delta(before, after):
    """Calculate exact RAM freed and disk freed between two snapshots.

    Returns ``{ram_freed_mb, disk_freed_mb}`` where RAM freed is the
    increase in available RAM and disk freed is the increase in free
    system-drive space converted to MB. Values are exact differences
    (rounded to 2 decimals) and may be negative if resources shrank
    between the snapshots. Missing keys are treated as 0.
    """
    before = before or {}
    after = after or {}
    ram_freed_mb = round(_available_ram_mb(after) - _available_ram_mb(before), 2)
    disk_freed_mb = round((_free_disk_gb(after) - _free_disk_gb(before)) * 1024.0, 2)
    return {
        "ram_freed_mb": ram_freed_mb,
        "disk_freed_mb": disk_freed_mb,
    }
