"""SysOptimizer command-line entry point (strictly non-disruptive).

Standard (scheduled) runs are 100% deterministic, offline Python using only
the standard library and ``psutil`` (via ``src`` modules): acquire the PID
lock, snapshot metrics, clean only stale files in allowed temp locations,
snapshot again, record that restarts are permanently disabled, prune old
logs, append exactly one JSONL record to ``logs/runs.jsonl``, and print a
clean summary. This mode never closes files/applications, never kills
processes, never changes system settings (DNS flushing included), and
never triggers a system restart under any condition — even when
``--allow-restart`` is passed.

``--diagnose`` is a separate, read-only, advisory-only path: it summarises
the last 10 run records into a compact report/prompt that can be inspected
locally or piped to OpenCode (``opencode run``). It never cleans, flushes,
restarts, or calls any LLM/API itself.
"""

import argparse
import inspect
import json
import os
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.cleaner import clean_directory, flush_dns, resolve_target_paths  # noqa: E402,F401  (flush_dns kept importable for compat; never called)
from src.guardrails import (  # noqa: E402
    PIDLock,
    AlreadyRunningError,
    RESTART_DISABLED_REASON,
    evaluate_and_schedule_restart,
)
from src.metrics import collect_system_metrics, compute_delta  # noqa: E402

LOGS_DIR = BASE_DIR / "logs"
RUNS_LOG_PATH = LOGS_DIR / "runs.jsonl"
LOCK_PATH = LOGS_DIR / "optimizer.lock"
_DEFAULT_LOGS_DIR = LOGS_DIR
_DEFAULT_RUNS_LOG_PATH = RUNS_LOG_PATH
_DEFAULT_LOCK_PATH = LOCK_PATH

DEFAULT_CONFIG = {
    "schedule_interval_hours": 6,
    "allow_restart": False,
    "flush_dns_cache": False,
    "min_file_age_hours": 2,
    "max_uptime_hours_for_restart": 72,
    "min_free_ram_percent": 15.0,
    "restart_grace_seconds": 90,
    "log_retention_days": 14,
    "target_temp_paths": [
        "%TEMP%",
        r"%LOCALAPPDATA%\Temp",
        r"%LOCALAPPDATA%\Microsoft\Windows\INetCache",
        "/tmp",
    ],
    "protected_folder_names": ["vscode", "opencode", "pip", "npm-cache"],
}


# --------------------------------------------------------------------------
# Paths / config
# --------------------------------------------------------------------------

def _logs_dir():
    # Default is the literal relative `logs/` directory (per spec, e.g.
    # `logs/runs.jsonl`); an explicitly overridden LOGS_DIR wins.
    if Path(os.fspath(LOGS_DIR)) != _DEFAULT_LOGS_DIR:
        return Path(os.fspath(LOGS_DIR))
    return Path.cwd() / "logs"


def _runs_log_path():
    # Respect a monkeypatched RUNS_LOG_PATH, else derive from LOGS_DIR.
    if Path(os.fspath(RUNS_LOG_PATH)) != _DEFAULT_RUNS_LOG_PATH:
        return Path(os.fspath(RUNS_LOG_PATH))
    return _logs_dir() / "runs.jsonl"


def _lock_path():
    if Path(os.fspath(LOCK_PATH)) != _DEFAULT_LOCK_PATH:
        return Path(os.fspath(LOCK_PATH))
    return _logs_dir() / "optimizer.lock"


def _diagnose_runs_path():
    # Prefer a logs/runs.jsonl under the current directory when one exists
    # (isolated/manual invocations), otherwise the repo's logs directory.
    # Explicitly overridden LOGS_DIR/RUNS_LOG_PATH always wins.
    if (
        Path(os.fspath(LOGS_DIR)) != _DEFAULT_LOGS_DIR
        or Path(os.fspath(RUNS_LOG_PATH)) != _DEFAULT_RUNS_LOG_PATH
    ):
        return _runs_log_path()
    try:
        cwd_path = Path.cwd() / "logs" / "runs.jsonl"
        if cwd_path.exists():
            return cwd_path
    except (PermissionError, OSError):
        pass
    # Fall back to the repo's own logs when invoked from elsewhere.
    return _DEFAULT_RUNS_LOG_PATH


def _resolve_config_path(config_path):
    path = Path(config_path or "config.json")
    if path.is_absolute():
        return path
    cwd_candidate = Path.cwd() / path
    if cwd_candidate.exists():
        return cwd_candidate
    base_candidate = BASE_DIR / path
    if base_candidate.exists():
        return base_candidate
    return cwd_candidate


def _load_config_with_path(config_path="config.json"):
    defaults = {
        key: (list(value) if isinstance(value, list) else value)
        for key, value in DEFAULT_CONFIG.items()
    }
    resolved = _resolve_config_path(config_path)
    try:
        with open(resolved, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (PermissionError, OSError, ValueError) as exc:
        print(
            "Warning: could not load config %s (%s: %s); using defaults"
            % (resolved, type(exc).__name__, exc),
            file=sys.stderr,
        )
        return defaults, resolved
    if not isinstance(loaded, dict):
        print("Warning: config %s is not a JSON object; using defaults" % resolved,
              file=sys.stderr)
        return defaults, resolved
    defaults.update(loaded)
    return defaults, resolved


def load_config(config_path="config.json"):
    """Load ``config_path`` merged over the committed defaults."""
    config, _resolved = _load_config_with_path(config_path)
    return config


# --------------------------------------------------------------------------
# JSONL run log + log pruning
# --------------------------------------------------------------------------

def append_run_record(record, runs_path=None):
    """Append exactly one JSON line for ``record`` to logs/runs.jsonl.

    Log failures never crash the run: on ``(PermissionError, OSError)``
    the JSON line is written to stderr as a fallback.
    """
    path = Path(runs_path) if runs_path is not None else _runs_log_path()
    line = json.dumps(record, sort_keys=True, default=str)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
        return True
    except (PermissionError, OSError) as exc:
        print(
            "Warning: could not append to run log %s (%s: %s)"
            % (path, type(exc).__name__, exc),
            file=sys.stderr,
        )
        try:
            print(line, file=sys.stderr)
        except (PermissionError, OSError, ValueError):
            pass
        return False


def prune_old_logs(logs_dir=None, retention_days=14, dry_run=False):
    """Delete regular files directly in the logs dir older than retention.

    Skips ``runs.jsonl`` (the log being appended to) and
    ``optimizer.lock`` (the active lock) unconditionally. Per-item
    ``(PermissionError, OSError)`` failures are counted, not raised.
    With ``dry_run=True`` counts describe what would be pruned.
    """
    directory = Path(os.fspath(logs_dir)) if logs_dir is not None else _logs_dir()
    try:
        days = float(retention_days)
    except (TypeError, ValueError):
        days = 14.0
    if days < 0:
        days = 0.0
    cutoff = time.time() - days * 86400
    result = {
        "logs_pruned": 0,
        "files_pruned": 0,
        "log_files_pruned": 0,
        "bytes_freed": 0,
        "skipped_locked": 0,
        "dry_run": bool(dry_run),
        "retention_days": days,
    }
    try:
        if not directory.exists():
            return result
    except (PermissionError, OSError):
        result["skipped_locked"] += 1
        return result
    try:
        with os.scandir(directory) as iterator:
            entries = sorted(list(iterator), key=lambda e: e.name)
    except (PermissionError, OSError):
        result["skipped_locked"] += 1
        return result

    for entry in entries:
        if entry.name in ("runs.jsonl", "optimizer.lock"):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            stat_result = entry.stat(follow_symlinks=False)
        except (PermissionError, OSError):
            result["skipped_locked"] += 1
            continue
        if stat_result.st_mtime >= cutoff:
            continue
        if not dry_run:
            try:
                os.remove(entry.path)
            except (PermissionError, OSError):
                result["skipped_locked"] += 1
                continue
        result["logs_pruned"] += 1
        result["files_pruned"] += 1
        result["log_files_pruned"] += 1
        result["bytes_freed"] += int(stat_result.st_size)
    return result


prune_logs = prune_old_logs


# --------------------------------------------------------------------------
# Standard scheduled run
# --------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="optimizer.py",
        description="Deterministic, offline system optimizer (see AGENTS.md).",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would be removed without deleting "
                             "files or pruning logs.")
    parser.add_argument("--allow-restart", action="store_true",
                        help="Accepted for compatibility but inert: restarts "
                             "are permanently disabled in non-disruptive mode.")
    parser.add_argument("--force-linux-reboot", action="store_true",
                        help="Accepted for compatibility but inert: restarts "
                             "are permanently disabled in non-disruptive mode.")
    parser.add_argument("--config", default="config.json",
                        help="Path to config.json (default: config.json).")
    parser.add_argument("--diagnose", action="store_true",
                        help="Print a compact diagnostic report summarising "
                             "the last 10 runs (read-only, advisory only).")
    return parser


def parse_args(argv=None):
    return build_parser().parse_args(argv)


def _run_step(step_name, func, default, errors):
    try:
        return func()
    except Exception as exc:  # one step must never abort the whole run
        errors.append(
            {
                "step": step_name,
                "event": "step_failed",
                "level": "error",
                "result": "error",
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
        )
        return default


def _protected_names(config):
    raw = config.get("protected_folder_names") if isinstance(config, dict) else None
    if raw is None:
        return list(DEFAULT_CONFIG["protected_folder_names"])
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple, set, frozenset)):
        return [str(item) for item in raw]
    return []


def _cleanup_totals(results):
    totals = {
        "paths_count": len(results),
        "files_removed": 0,
        "dirs_removed": 0,
        "bytes_freed": 0,
        "skipped_locked": 0,
    }
    for item in results:
        if not isinstance(item, dict):
            continue
        for key in ("files_removed", "dirs_removed", "bytes_freed", "skipped_locked"):
            try:
                totals[key] += int(item.get(key) or 0)
            except (TypeError, ValueError):
                continue
    return totals


def _min_file_age_hours(config):
    raw = config.get("min_file_age_hours", 2) if isinstance(config, dict) else 2
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 2.0
    return value if value >= 0 else 0.0


def _call_clean_directory(target, protected, dry_run, min_age_hours):
    """Call clean_directory, passing the age only if it accepts it."""
    kwargs = {}
    try:
        parameters = inspect.signature(clean_directory).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_any = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()
    )
    if "min_file_age_hours" in parameters or accepts_any:
        kwargs["min_file_age_hours"] = min_age_hours
    elif "min_age_hours" in parameters:
        kwargs["min_age_hours"] = min_age_hours
    return clean_directory(target, protected, dry_run=dry_run, **kwargs)


def _non_disruptive_restart_record(raw, allow_requested, force_requested):
    """Force any restart-evaluation result into the disabled shape.

    Defense in depth: whatever evaluate_and_schedule_restart (or a
    patched replacement) returns, the recorded outcome is always
    ``disabled`` with no command, because restarts are permanently
    disabled in non-disruptive mode.
    """
    record = dict(raw) if isinstance(raw, dict) else {"status": str(raw)}
    record.update(
        {
            "status": "disabled",
            "result": "disabled",
            "action": "disabled",
            "reason": RESTART_DISABLED_REASON,
            "mode": "non_disruptive",
            "non_disruptive_mode": True,
            "permanently_disabled": True,
            "allow_restart": False,
            "allow_restart_requested": bool(allow_requested),
            "allow_restart_effective": False,
            "force_linux_reboot": False,
            "force_linux_reboot_requested": bool(force_requested),
            "restart_scheduled": False,
            "scheduled": False,
            "command_executed": False,
            "restart_recommended": False,
            "command": None,
            "returncode": None,
        }
    )
    return record


def _perform_run(args, config, config_path):
    """Run all steps (lock already held) and build the JSONL record."""
    dry_run = bool(getattr(args, "dry_run", False))
    # Requested ≠ effective: flags/config are recorded for transparency,
    # but restarts (and DNS flushing) stay permanently disabled (§4).
    allow_requested = bool(getattr(args, "allow_restart", False)) or (
        bool(config.get("allow_restart")) if isinstance(config, dict) else False
    )
    force_requested = bool(getattr(args, "force_linux_reboot", False)) or (
        bool(config.get("force_linux_reboot")) if isinstance(config, dict) else False
    )
    dns_requested = (
        bool(config.get("flush_dns_cache")) if isinstance(config, dict) else False
    )
    min_age_hours = _min_file_age_hours(config)
    errors = []

    before = _run_step("collect_before", collect_system_metrics, {}, errors)
    if not isinstance(before, dict):
        before = {}

    protected = _protected_names(config)
    cleanup_results = []
    for target in resolve_target_paths(config):
        single = _run_step(
            "cleanup:%s" % target,
            lambda target=target: _call_clean_directory(
                target, protected, dry_run, min_age_hours
            ),
            {
                "path": str(target),
                "files_removed": 0,
                "dirs_removed": 0,
                "bytes_freed": 0,
                "skipped_locked": 0,
            },
            errors,
        )
        cleanup_results.append(single if isinstance(single, dict) else {
            "path": str(target),
            "files_removed": 0,
            "dirs_removed": 0,
            "bytes_freed": 0,
            "skipped_locked": 0,
        })
    cleanup_totals = _cleanup_totals(cleanup_results)

    # DNS flushing changes system state and is permanently disabled in
    # non-disruptive mode (§4): flush_dns is intentionally never called,
    # whatever config/flags request.
    dns_record = {
        "enabled": False,
        "effective_enabled": False,
        "requested_enabled": dns_requested,
        "permanently_disabled": True,
        "non_disruptive_mode": True,
        "dry_run": dry_run,
        "flushed": False,
    }

    after = _run_step("collect_after", collect_system_metrics, {}, errors)
    if not isinstance(after, dict):
        after = {}

    delta = _run_step(
        "compute_delta", lambda: compute_delta(before, after),
        {"ram_freed_mb": 0.0, "disk_freed_mb": 0.0}, errors,
    )
    if not isinstance(delta, dict):
        delta = {"ram_freed_mb": 0.0, "disk_freed_mb": 0.0}

    # evaluate_and_schedule_restart always reports "disabled" now; the
    # result is additionally sanitised here so no restart can ever be
    # recorded (or triggered) through this path (§4).
    extra_kwargs = {"force_linux_reboot": True} if force_requested else {}
    restart_raw = _run_step(
        "restart_evaluation",
        lambda: evaluate_and_schedule_restart(
            after, config,
            allow_restart=allow_requested,
            dry_run=dry_run,
            **extra_kwargs,
        ),
        {"status": "disabled", "restart_scheduled": False,
         "reason": RESTART_DISABLED_REASON},
        errors,
    )
    restart_record = _non_disruptive_restart_record(
        restart_raw, allow_requested, force_requested
    )

    retention = config.get("log_retention_days", 14) if isinstance(config, dict) else 14
    pruning = _run_step(
        "log_pruning",
        lambda: prune_old_logs(
            _logs_dir(), retention_days=retention, dry_run=dry_run
        ),
        {"logs_pruned": 0, "files_pruned": 0, "log_files_pruned": 0,
         "bytes_freed": 0, "skipped_locked": 0, "dry_run": dry_run},
        errors,
    )
    if not isinstance(pruning, dict):
        pruning = {"logs_pruned": int(pruning or 0), "files_pruned": 0,
                   "log_files_pruned": 0, "bytes_freed": 0, "skipped_locked": 0}

    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": "warn" if errors else "info",
        "event": "optimizer_run",
        "result": "error" if errors else "ok",
        "dry_run": dry_run,
        "mode": "non_disruptive",
        "non_disruptive_mode": True,
        "restarts_permanently_disabled": True,
        "allow_restart": False,
        "allow_restart_requested": allow_requested,
        "allow_restart_effective": False,
        "force_linux_reboot": False,
        "force_linux_reboot_requested": force_requested,
        "flush_dns_cache": False,
        "flush_dns_cache_requested": dns_requested,
        "min_file_age_hours": min_age_hours,
        "config_path": str(config_path),
        "before": before,
        "after": after,
        "delta": delta,
        "ram_freed_mb": delta.get("ram_freed_mb"),
        "disk_freed_mb": delta.get("disk_freed_mb"),
        "cleanup": cleanup_results,
        "cleanup_results": cleanup_results,
        "cleanup_totals": cleanup_totals,
        "dns_flush": dns_record,
        "dns_flushed": False,
        "restart": restart_record,
        "restart_status": restart_record.get("status"),
        "log_pruning": pruning,
        "logs_pruned": pruning.get("logs_pruned", 0),
        "log_files_pruned": pruning.get("log_files_pruned", 0),
        "errors": errors,
    }
    return record


def format_summary(record):
    """Render the clean human-readable summary for a completed run."""
    delta = record.get("delta") if isinstance(record.get("delta"), dict) else {}
    totals = record.get("cleanup_totals") or {}
    dns = record.get("dns_flush") if isinstance(record.get("dns_flush"), dict) else {}
    restart = record.get("restart") if isinstance(record.get("restart"), dict) else {}
    pruning = record.get("log_pruning") or {}

    if record.get("dns_flushed"):
        dns_text = "flushed"
    else:
        # DNS flushing is permanently disabled in non-disruptive mode.
        dns_text = "disabled (non-disruptive mode)"

    lines = [
        "SysOptimizer run complete (%s)" % ("dry-run" if record.get("dry_run") else "standard"),
        "Cleanup paths: %s" % totals.get("paths_count", 0),
        "Files removed: %s" % totals.get("files_removed", 0),
        "Directories removed: %s" % totals.get("dirs_removed", 0),
        "Bytes freed: %s" % totals.get("bytes_freed", 0),
        "Skipped locked: %s" % totals.get("skipped_locked", 0),
        "DNS flush: %s" % dns_text,
        "RAM freed: %s MB" % delta.get("ram_freed_mb"),
        "Disk freed: %s MB" % delta.get("disk_freed_mb"),
        "Restart: %s - %s" % (restart.get("status"), restart.get("reason", "")),
        "Log files pruned: %s" % pruning.get("log_files_pruned", record.get("logs_pruned", 0)),
        "Run log: %s" % _runs_log_path(),
    ]
    if record.get("errors"):
        lines.append("Errors: %d (see runs.jsonl)" % len(record["errors"]))
    return "\n".join(lines)


def _print_summary(record):
    print(format_summary(record))


# --------------------------------------------------------------------------
# --diagnose: separate, read-only, advisory-only path (AGENTS.md §3).
# No cleaning, DNS flush, restart, locking, or LLM/API call happens here;
# the output is a compact prompt/report for local inspection or piping
# into OpenCode, e.g. `python optimizer.py --diagnose | opencode run`.
# --------------------------------------------------------------------------

def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clean_text(value, limit=120):
    text = str(value if value is not None else "")
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    return text.strip()[:limit]


def _entry_after(entry):
    if not isinstance(entry, dict):
        return {}
    for key in ("after", "after_metrics", "metrics"):
        value = entry.get(key)
        if isinstance(value, dict):
            return value
    return entry


def _entry_delta_value(entry, key):
    if not isinstance(entry, dict):
        return None
    delta = entry.get("delta")
    if isinstance(delta, dict) and delta.get(key) is not None:
        return _to_float(delta.get(key))
    for candidate in (key, key.replace("_mb", ""), "freed_" + key):
        if entry.get(candidate) is not None:
            return _to_float(entry.get(candidate))
    before = entry.get("before")
    after = entry.get("after")
    if isinstance(before, dict) and isinstance(after, dict):
        try:
            computed = compute_delta(before, after)
        except Exception:
            return None
        if isinstance(computed, dict):
            return _to_float(computed.get(key))
    return None


def _entry_disk_free_gb(entry):
    after = _entry_after(entry)
    for source in (after, entry):
        if not isinstance(source, dict):
            continue
        for key in ("system_drive_free_gb", "disk_free_gb", "drive_free_gb",
                    "system_drive_free", "disk_free"):
            if source.get(key) is not None:
                return _to_float(source.get(key))
        for key in ("system_drive_free_mb", "disk_free_mb"):
            if source.get(key) is not None:
                value = _to_float(source.get(key))
                return value / 1024.0 if value is not None else None
    return None


def _entry_top_processes(entry):
    after = _entry_after(entry)
    for source in (after, entry, entry.get("before") if isinstance(entry, dict) else None):
        if not isinstance(source, dict):
            continue
        for key in ("top_5_memory_processes", "top_memory_processes",
                    "top_processes", "top_5_processes"):
            value = source.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _read_last_runs(runs_path=None, limit=10):
    path = Path(runs_path) if runs_path is not None else _diagnose_runs_path()
    entries = deque(maxlen=limit)
    malformed = 0
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    parsed = json.loads(text)
                except ValueError:
                    malformed += 1
                    continue
                if isinstance(parsed, dict):
                    entries.append(parsed)
                else:
                    malformed += 1
    except (PermissionError, OSError):
        return [], malformed
    return list(entries), malformed


def read_last_run_entries(runs_path=None, limit=10):
    """Stream the last ``limit`` valid JSONL entries (default 10)."""
    entries, _malformed = _read_last_runs(runs_path, limit)
    return entries


def summarize_runs(entries):
    """Compute trend summary metrics from run-record dicts."""
    entries = [entry for entry in (entries or []) if isinstance(entry, dict)]

    ram_values = []
    disk_freed_values = []
    disk_series = []
    process_stats = {}

    for index, entry in enumerate(entries):
        ram_freed = _entry_delta_value(entry, "ram_freed_mb")
        if ram_freed is not None:
            ram_values.append(ram_freed)
        disk_freed = _entry_delta_value(entry, "disk_freed_mb")
        if disk_freed is not None:
            disk_freed_values.append(disk_freed)

        free_gb = _entry_disk_free_gb(entry)
        if free_gb is not None:
            ts = entry.get("timestamp")
            disk_series.append({
                "timestamp": _clean_text(ts) if ts else None,
                "free_gb": round(free_gb, 2),
            })

        seen_names = set()
        for proc in _entry_top_processes(entry):
            name = _clean_text(proc.get("name"))
            if not name:
                continue
            rss = _to_float(proc.get("rss_mb"))
            stats = process_stats.setdefault(
                name, {"name": name, "entries": set(), "rss_values": []}
            )
            stats["entries"].add(index)
            if rss is not None:
                stats["rss_values"].append(rss)
            seen_names.add(name)

    def _avg(values):
        return round(sum(values) / len(values), 2) if values else None

    recurring = []
    for stats in process_stats.values():
        rss_values = stats["rss_values"]
        avg_rss = round(sum(rss_values) / len(rss_values), 2) if rss_values else 0.0
        recurring.append(
            {
                "name": stats["name"],
                "count": len(stats["entries"]),
                "appearances": len(stats["entries"]),
                "runs_seen": len(stats["entries"]),
                "avg_rss_mb": avg_rss,
                "average_rss_mb": avg_rss,
            }
        )
    recurring.sort(key=lambda p: (-p["count"], -p["avg_rss_mb"], p["name"]))

    first_free = disk_series[0]["free_gb"] if disk_series else None
    last_free = disk_series[-1]["free_gb"] if disk_series else None
    change = (
        round(last_free - first_free, 2)
        if (first_free is not None and last_free is not None) else None
    )
    per_run = (
        round(change / (len(disk_series) - 1), 2)
        if (change is not None and len(disk_series) > 1) else 0.0
    )
    if change is None:
        direction = "unknown"
    elif change > 0.01:
        direction = "increasing"
    elif change < -0.01:
        direction = "decreasing"
    else:
        direction = "stable"

    return {
        "runs_analyzed": len(entries),
        "avg_ram_freed_mb": _avg(ram_values),
        "average_ram_freed_mb": _avg(ram_values),
        "total_ram_freed_mb": round(sum(ram_values), 2) if ram_values else None,
        "ram_freed_values_mb": [round(v, 2) for v in ram_values],
        "avg_disk_freed_mb": _avg(disk_freed_values),
        "average_disk_freed_mb": _avg(disk_freed_values),
        "recurring_top_processes": recurring,
        "top_memory_processes": recurring,
        "disk_free_series": disk_series,
        "disk_space_trend": {
            "direction": direction,
            "first_free_gb": first_free,
            "last_free_gb": last_free,
            "change_gb": change,
            "per_run_change_gb": per_run,
        },
    }


def build_diagnose_report(entries=None, runs_path=None):
    """Build the compact diagnostic prompt/report text (read-only)."""
    # Allow build_diagnose_report(path) as a convenience overload.
    if isinstance(entries, (str, os.PathLike)) and runs_path is None:
        runs_path = entries
        entries = None

    malformed = 0
    if entries is None:
        entries, malformed = _read_last_runs(runs_path, 10)
    else:
        entries = [e for e in entries if isinstance(e, dict)][-10:]

    summary = summarize_runs(entries)
    trend = summary["disk_space_trend"]

    lines = [
        "SysOptimizer diagnostic report (advisory only - read-only analysis)",
        "Usage: python optimizer.py --diagnose | opencode run",
        "Runs analyzed: %d (last 10 entries from logs/runs.jsonl)"
        % summary["runs_analyzed"],
    ]
    if malformed:
        lines.append("Malformed lines skipped: %d" % malformed)

    avg_ram = summary["avg_ram_freed_mb"]
    if avg_ram is None:
        lines.append("Average RAM freed: N/A (no RAM delta data in last 10 runs)")
    else:
        lines.append(
            "Average RAM freed: %s MB per run (total %s MB over %d runs)"
            % (avg_ram, summary["total_ram_freed_mb"], summary["runs_analyzed"])
        )
    if summary["avg_disk_freed_mb"] is not None:
        lines.append("Average disk freed: %s MB per run"
                     % summary["avg_disk_freed_mb"])

    lines.append("Recurring top memory processes:")
    recurring = summary["recurring_top_processes"]
    if recurring:
        for proc in recurring[:10]:
            lines.append(
                "- %s: appeared in %d runs, avg RSS %s MB"
                % (proc["name"], proc["count"], proc["avg_rss_mb"])
            )
    else:
        lines.append("- none recorded in the last 10 runs")

    if trend["first_free_gb"] is None:
        lines.append("Disk space trend: unknown (no system-drive free-space data)")
    else:
        lines.append(
            "Disk space trend: %s free disk %s GB -> %s GB "
            "(change %s GB, about %s GB/run)"
            % (trend["direction"], trend["first_free_gb"], trend["last_free_gb"],
               trend["change_gb"], trend["per_run_change_gb"])
        )

    lines.append("")
    lines.append("Prompt for OpenCode:")
    lines.append(
        "Diagnose the SysOptimizer trends above. Identify likely causes of "
        "low free RAM / disk pressure and recurring memory-heavy processes. "
        "Suggest safe, read-only next checks only: do not close open "
        "files or applications, kill processes, change system settings, "
        "flush caches, or restart/reboot."
    )
    lines.append("")
    lines.append("Recent runs (compact):")
    if entries:
        for entry in entries:
            after = _entry_after(entry)
            top = ", ".join(
                "%s(%s, %s MB)" % (
                    _clean_text(p.get("name")),
                    p.get("pid"),
                    p.get("rss_mb"),
                )
                for p in _entry_top_processes(entry)[:3]
            ) or "none"
            lines.append(
                "- %s | RAM freed: %s MB | Disk freed: %s MB | "
                "free disk: %s GB | RAM used: %s%% | top: %s"
                % (
                    _clean_text(entry.get("timestamp")) or "unknown",
                    _entry_delta_value(entry, "ram_freed_mb"),
                    _entry_delta_value(entry, "disk_freed_mb"),
                    _entry_disk_free_gb(entry),
                    after.get("ram_used_percent") if isinstance(after, dict) else None,
                    top,
                )
            )
    else:
        lines.append("- no runs recorded yet (logs/runs.jsonl missing or empty)")
    return "\n".join(lines)


def run_diagnose(runs_path=None):
    """Print the diagnostic report and return its text. Read-only."""
    report = build_diagnose_report(runs_path=runs_path)
    print(report)
    return report


diagnose = run_diagnose


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main(argv=None):
    args = parse_args(argv)

    if args.diagnose:
        # Separate advisory path: no lock, no cleanup, no restart.
        print(build_diagnose_report())
        return 0

    config, config_path = _load_config_with_path(args.config)
    try:
        with PIDLock(_lock_path()):
            record = _perform_run(args, config, config_path)
            append_run_record(record)
            _print_summary(record)
            return 0
    except AlreadyRunningError as exc:
        print("Optimizer already running: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
