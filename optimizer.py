import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import psutil  # type: ignore
except ImportError:
    psutil = None


PROTECTED_NAMES = {
    "windows",
    "system32",
    "syswow64",
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
    "desktop",
    "documents",
    "downloads",
    "pictures",
    "videos",
    "music",
    ".git",
    ".venv",
    "venv",
    "node_modules",
}


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def default_config() -> dict[str, Any]:
    local_app_data = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
    temp_dir = os.environ.get("TEMP", str(Path(local_app_data) / "Temp"))
    return {
        "allow_restart": False,
        "notify_on_run": False,
        "min_age_minutes": 30,
        "max_files_per_run": 5000,
        "target_dirs": [
            temp_dir,
            str(Path(local_app_data) / "Temp"),
            str(Path(local_app_data) / "Microsoft" / "Windows" / "INetCache"),
        ],
        "exclude_paths": [],
    }


def load_config(config_path: Path) -> dict[str, Any]:
    cfg = default_config()
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Warning: could not read config {config_path}: {exc}", file=sys.stderr)
    # Restarts are permanently disabled for non-disruptive operation.
    cfg["allow_restart"] = False
    return cfg


def is_protected_path(candidate: Path, base_dir: Path, excludes: list[Path]) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        return True

    # Never touch the app folder itself or user root drives.
    if resolved == base_dir or base_dir in resolved.parents:
        return True
    if str(resolved) in {resolved.anchor, str(Path.home())}:
        return True

    for excl in excludes:
        if resolved == excl or excl in resolved.parents:
            return True

    parts_lower = {p.lower() for p in resolved.parts}
    if parts_lower & PROTECTED_NAMES:
        # Allow %LOCALAPPDATA%\Temp and INetCache while still guarding AppData roots.
        lower_str = str(resolved).lower()
        allowed_cache_markers = ("\\appdata\\local\\temp", "\\inetcache")
        if not any(marker in lower_str for marker in allowed_cache_markers):
            return True

    return False


def clean_temp_targets(cfg: dict[str, Any], base_dir: Path, dry_run: bool) -> dict[str, Any]:
    min_age_seconds = max(0, int(cfg.get("min_age_minutes", 30))) * 60
    max_items = max(1, int(cfg.get("max_files_per_run", 5000)))
    now = time.time()

    excludes: list[Path] = []
    for item in cfg.get("exclude_paths", []):
        try:
            excludes.append(Path(os.path.expandvars(str(item))).resolve())
        except OSError:
            continue

    scanned_dirs: list[str] = []
    skipped_locked: list[str] = []
    errors: dict[str, str] = {}
    files_removed = 0
    dirs_removed = 0
    bytes_freed = 0

    for raw_target in cfg.get("target_dirs", []):
        expanded = os.path.expandvars(str(raw_target))
        target_path = Path(expanded)
        scanned_dirs.append(str(target_path))

        if not target_path.exists() or not target_path.is_dir():
            continue

        try:
            for root, dirs, files in os.walk(target_path, topdown=False):
                root_path = Path(root)
                if is_protected_path(root_path, base_dir, excludes):
                    continue

                for fname in files:
                    if files_removed >= max_items:
                        break
                    fpath = root_path / fname
                    if is_protected_path(fpath, base_dir, excludes):
                        continue
                    try:
                        st = fpath.stat()
                        if (now - st.st_mtime) < min_age_seconds:
                            continue
                        size = st.st_size
                        if not dry_run:
                            fpath.unlink()
                        files_removed += 1
                        bytes_freed += size
                    except PermissionError:
                        skipped_locked.append(str(fpath))
                    except OSError as exc:
                        errors[str(fpath)] = str(exc)

                for dname in dirs:
                    dpath = root_path / dname
                    if is_protected_path(dpath, base_dir, excludes):
                        continue
                    try:
                        if not dry_run and dpath.exists() and not any(dpath.iterdir()):
                            dpath.rmdir()
                            dirs_removed += 1
                    except (PermissionError, OSError):
                        continue
        except (PermissionError, OSError) as exc:
            errors[str(target_path)] = str(exc)

    return {
        "dry_run": dry_run,
        "scanned_dirs": scanned_dirs,
        "files_removed": files_removed,
        "dirs_removed": dirs_removed,
        "bytes_freed": bytes_freed,
        "mb_freed": round(bytes_freed / (1024 * 1024), 2),
        "skipped_locked_count": len(skipped_locked),
        "errors": errors,
    }


def collect_diagnostics() -> dict[str, Any]:
    diag: dict[str, Any] = {
        "platform": sys.platform,
        "python_version": sys.version.split()[0],
    }
    if psutil is not None:
        try:
            vm = psutil.virtual_memory()
            disk = psutil.disk_usage(Path.home().anchor or "/")
            diag["memory_percent"] = vm.percent
            diag["memory_available_mb"] = round(vm.available / (1024 * 1024), 1)
            diag["disk_free_gb"] = round(disk.free / (1024**3), 2)
            diag["process_count"] = len(psutil.pids())
        except Exception as exc:
            diag["psutil_error"] = str(exc)
    else:
        sh = shutil.disk_usage(Path.home().anchor or "/")
        diag["disk_free_gb"] = round(sh.free / (1024**3), 2)
    return diag


def send_taskbar_notification(title: str, message: str) -> None:
    if sys.platform != "win32":
        return

    safe_title = title.replace('"', "'").replace("\r", " ").replace("\n", " ")
    safe_message = message.replace('"', "'").replace("\r", " ").replace("\n", " ")

    ps_script = (
        "$ErrorActionPreference = 'SilentlyContinue'; "
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        "$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$textNodes = $template.GetElementsByTagName('text'); "
        f"$textNodes.Item(0).AppendChild($template.CreateTextNode('{safe_title}')) | Out-Null; "
        f"$textNodes.Item(1).AppendChild($template.CreateTextNode('{safe_message}')) | Out-Null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($template); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('SysOptimizerApp').Show($toast)"
    )

    try:
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                ps_script,
            ],
            timeout=10,
            check=False,
        )
    except Exception as exc:
        print(f"Warning: notification skipped ({exc})", file=sys.stderr)


def append_run_record(record: dict[str, Any], runs_path: Path) -> bool:
    line = json.dumps(record, sort_keys=True, default=str)
    try:
        runs_path.parent.mkdir(parents=True, exist_ok=True)
        with open(runs_path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
        return True
    except (PermissionError, OSError) as exc:
        print(
            f"Warning: could not append to run log {runs_path} ({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        print(line, file=sys.stderr)
        return False


def build_parser(default_cfg_path: Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="optimizer.py",
        description="Non-disruptive local temporary/cache optimizer for low-spec laptops.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and calculate reclaimable space without deleting files.",
    )
    parser.add_argument(
        "--allow-restart",
        action="store_true",
        help="Ignored; restarts are permanently disabled.",
    )
    parser.add_argument(
        "--force-linux-reboot",
        action="store_true",
        help="Ignored; reboots are permanently disabled.",
    )
    parser.add_argument(
        "--config",
        default=str(default_cfg_path),
        help="Path to config.json.",
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="Include lightweight system resource diagnostics in output/log.",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Show a Windows taskbar toast notification after running.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    base_dir = get_base_dir()
    default_cfg_path = base_dir / "config.json"
    parser = build_parser(default_cfg_path)
    args = parser.parse_args(argv)

    cfg = load_config(Path(args.config))
    cleanup_stats = clean_temp_targets(cfg, base_dir=base_dir, dry_run=bool(args.dry_run))

    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "result": "ok",
        "restart_status": "disabled",
        "restarts_permanently_disabled": True,
        "cleanup": cleanup_stats,
        "errors": cleanup_stats.get("errors", {}),
    }

    if args.diagnose:
        record["diagnostics"] = collect_diagnostics()

    runs_log_path = base_dir / "logs" / "runs.jsonl"
    append_run_record(record, runs_log_path)

    print(json.dumps(record, indent=2, default=str))

    should_notify = bool(args.notify or cfg.get("notify_on_run", False))
    if should_notify:
        mode_label = "Dry-run" if args.dry_run else "Cleanup"
        summary = (
            f"{mode_label} done: {cleanup_stats['mb_freed']} MB "
            f"({cleanup_stats['files_removed']} files), 0 restarts."
        )
        send_taskbar_notification("SysOptimizerApp", summary)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())