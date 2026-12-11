# SysOptimizer Agent — a lightweight optimizer for low-end laptops

A deterministic, offline system optimizer that runs every 6 hours using only
the Python standard library and `psutil` — plus a separate, on-demand
AI-diagnostics mode that explains trends without ever taking action on its
own. Built for machines with 4 GB of RAM, an older CPU, and an HDD/SATA SSD.

## Problem statement

Heavy background agents slow down low-end laptops. Always-on AI assistants,
telemetry-heavy monitoring tools, and bundled "PC optimizer" suites assume
modern hardware: they keep resident memory footprints, spawn helper
processes, poll frequently, and make network/API calls just to decide whether
a temp folder should be cleaned. On a low-end laptop that overhead is not
free — it competes with the browser, editor, or office app the person is
actually trying to use, thrashes an HDD with small random I/O, and can push a
4 GB system into swap.

At the same time, the *useful* maintenance work is boring and predictable:
delete stale temp files, flush a stale DNS cache, watch long uptimes and low
free RAM, prune old logs. None of that needs an LLM in the loop every six
hours. This project separates the two concerns:

- **Routine maintenance must be cheap, deterministic, offline, and safe** —
  plain Python, no network, no model calls.
- **Interpretation can be intelligent, but only when a human asks for it** —
  an AI agent reads the accumulated run history and advises; it never acts.

## Two-tier architecture

```
TIER 1 — DETERMINISTIC RUNTIME (scheduled, offline, zero LLM/API calls)
Windows Task Scheduler (every 6 hours, --allow-restart)
        │
        ▼
 optimizer.py ── PID lock (logs/optimizer.lock, stale after 60 min)
        │
        ├─► metrics snapshot        (psutil: CPU, RAM, swap, disk, uptime, top processes)
        ├─► cleanup                 (only configured temp paths, files > 2 h old,
        │                            protected folders never touched, locked files skipped)
        ├─► DNS flush               (if enabled in config.json)
        ├─► metrics snapshot + delta (exact RAM / disk freed, MB)
        ├─► restart gate            (only if uptime ≥ 72 h AND free RAM < 15%,
        │                            with a 90-second abortable grace window)
        ├─► log pruning             (older than log_retention_days)
        └─► one JSONL record        (logs/runs.jsonl) + console summary

TIER 2 — ON-DEMAND AI DIAGNOSTICS (manual, read-only, advisory only)
Human runs:  python optimizer.py --diagnose
        │
        ├─► reads last 10 runs.jsonl entries (streaming, bounded memory)
        ├─► summarises trends: average RAM freed, recurring top-memory
        │   processes, disk-space trend
        └─► prints a compact prompt/report ──► inspect locally, or pipe to
            an AI agent:  ... --diagnose | opencode run
            (advice only — any action still goes through Tier 1's rules)
```

Why this split matters: Tier 1 can run unattended on a weak machine forever
at near-zero cost and with reproducible behaviour. Tier 2 spends tokens only
when a human is curious about a trend — and even then it is advisory, so a
bad suggestion cannot delete files, kill processes, or reboot the machine.

## Safety guardrails

- **No force-kills, no blind restarts.** A reboot is scheduled only when
  *both* uptime exceeds `max_uptime_hours_for_restart` **and** free RAM is
  below `min_free_ram_percent`, and then only via Windows
  `shutdown /r /t 90 /c "... Run 'shutdown /a' to cancel."` — a cancellable
  grace window, never an immediate shutdown. Unknown measurements fail
  closed (no restart).
- **Single instance.** A PID lockfile prevents overlapping runs; locks older
  than 60 minutes are treated as stale and cleared automatically.
- **Surgical cleanup.** Only paths listed in `target_temp_paths` are touched,
  only items older than 2 hours, never folders named in
  `protected_folder_names` (`vscode`, `opencode`, `pip`, `npm-cache`), never
  following symlinked directories. Locked or permission-denied items are
  skipped and counted (`PermissionError`/`OSError` are handled per item).
- **Structured evidence.** Every run appends exactly one JSON line to
  `logs/runs.jsonl` (timestamp, before/after metrics, delta, cleanup totals,
  DNS and restart outcomes), so behaviour is auditable after the fact.

Full rules: see [`AGENTS.md`](AGENTS.md), which is treated as binding for
this repository.

## Repository layout

```
sys_optimizer_agent/
├── optimizer.py                  # CLI: scheduled run + --diagnose mode
├── config.json                   # thresholds, paths, retention (see below)
├── requirements.txt              # psutil only
├── AGENTS.md                     # binding engineering rules
├── scripts/
│   └── install_scheduler.ps1     # register / remove the 6-hour task
├── src/
│   ├── metrics.py                # psutil snapshots + before/after delta
│   ├── cleaner.py                # temp cleanup + DNS flush
│   └── guardrails.py             # PID lock + gated restart evaluation
└── logs/                         # generated at runtime (runs.jsonl, lock)
```

## Setup

**Prerequisites:** Windows 10/11 (for the Scheduled Task installer; the
optimizer itself also runs on Linux), Python 3.10 or newer.

```powershell
git clone <repository-url>
cd sys_optimizer_agent

# Create the local virtual environment the scheduler script expects
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

`requirements.txt` intentionally contains a single dependency:

```
psutil>=5.9.0
```

Everything else is the Python standard library — no frameworks, no SDKs, no
network clients in the scheduled path.

### Configuration (`config.json`)

| Key | Default | Meaning |
| --- | --- | --- |
| `schedule_interval_hours` | `6` | Intended scheduled-run interval (the Task Scheduler trigger is set to 6 hours). |
| `max_uptime_hours_for_restart` | `72` | Reboot gate: minimum uptime before a restart may be considered. |
| `min_free_ram_percent` | `15.0` | Reboot gate: restart only if free RAM is *below* this percent. |
| `restart_grace_seconds` | `90` | Abortable grace window before a scheduled reboot. |
| `log_retention_days` | `14` | Older log files in `logs/` are pruned on each run. |
| `flush_dns_cache` | `true` | Whether to flush the DNS cache each run. |
| `target_temp_paths` | `%TEMP%`, `%LOCALAPPDATA%\Temp`, `%LOCALAPPDATA%\Microsoft\Windows\INetCache`, `/tmp` | The only directories cleanup may touch (Linux `/tmp` fallback included). |
| `protected_folder_names` | `vscode`, `opencode`, `pip`, `npm-cache` | Folder names that are never descended into or deleted. |

## Dry-run verification

Start with a dry run — it reports what *would* be removed/flushed/pruned
without deleting files, flushing DNS, pruning logs, or rebooting (it still
appends a `dry_run: true` record to `logs/runs.jsonl`):

```powershell
.\.venv\Scripts\python.exe optimizer.py --dry-run
```

Expected console summary (values vary by machine):

```
SysOptimizer run complete (dry-run)
Cleanup paths: 2
Files removed: 37
Directories removed: 4
Bytes freed: 182536192
Skipped locked: 3
DNS flush: dry-run (not executed)
RAM freed: 308.24 MB
Disk freed: 174.08 MB
Restart: disabled - Restart disabled (allow_restart=False)
Log files pruned: 0
Run log: ...\sys_optimizer_agent\logs\runs.jsonl
```

Verify the JSONL record was appended:

```powershell
Get-Content .\logs\runs.jsonl -Tail 1
```

Then try the diagnostic mode (read-only):

```powershell
.\.venv\Scripts\python.exe optimizer.py --diagnose
```

## Registering the 6-hour Task Scheduler job

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_scheduler.ps1
```

The installer:

- detects `.venv\Scripts\python.exe`, `optimizer.py`, and `config.json`
  relative to the repository root (and tells you exactly how to create the
  venv if it is missing);
- registers a task named **`LowEndLaptopOptimizer6Hr`** running
  `optimizer.py --allow-restart` every **6 hours** from the project
  directory, as the current interactive user;
- sets `ExecutionTimeLimit` to **30 minutes** and `MultipleInstances` to
  **`IgnoreNew`** (plus the optimizer's own PID lock as a second safeguard);
- is idempotent — re-running it simply replaces the task (`-Force`).

Note that `--allow-restart` in the scheduled command only *permits* the
restart gate to act; a reboot still requires uptime ≥ 72 h **and** free
RAM < 15%, and is announced 90 seconds ahead with a `shutdown /a`
cancellation path.

Verify and optionally start it immediately:

```powershell
Get-ScheduledTask -TaskName LowEndLaptopOptimizer6Hr | Get-ScheduledTaskInfo
Start-ScheduledTask -TaskName LowEndLaptopOptimizer6Hr   # optional manual run
```

Remove the task cleanly (leaves the venv, logs, and project files in place;
a no-op if the task is not registered):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_scheduler.ps1 -Uninstall
```

## On-demand AI diagnostics (Tier 2)

`--diagnose` never calls an LLM itself. It reads the last 10 entries of
`logs/runs.jsonl`, computes trends (average RAM freed, recurring top-memory
processes, disk-space trend), and prints a compact prompt/report. Read it
yourself, or hand it to an AI agent such as OpenCode:

```powershell
.\.venv\Scripts\python.exe optimizer.py --diagnose | opencode run
```

The agent's suggestions are advisory: applying any of them means changing
`config.json` or letting the next deterministic scheduled run act — the
diagnostic path itself cannot delete, flush, kill, or reboot anything.

## Sample JSONL benchmark output

Each scheduled run appends exactly one line like this to `logs/runs.jsonl`
(sample values, illustrative — structure and field names match real output;
use `--diagnose` to average your own history):

```jsonl
{"timestamp": "2026-01-15T09:31:04+00:00", "level": "info", "event": "optimizer_run", "result": "ok", "dry_run": false, "allow_restart": true, "before": {"timestamp": "2026-01-15T09:31:00+00:00", "cpu_percent": 23.5, "total_ram_mb": 8176.0, "available_ram_mb": 1740.22, "ram_used_percent": 78.71, "swap_used_percent": 8.2, "system_drive_free_gb": 96.41, "system_uptime_hours": 31.78, "top_5_memory_processes": [{"name": "chrome.exe", "pid": 8120, "rss_mb": 412.6}, {"name": "Code.exe", "pid": 5408, "rss_mb": 388.1}, {"name": "python.exe", "pid": 9912, "rss_mb": 96.4}]}, "after": {"timestamp": "2026-01-15T09:31:04+00:00", "cpu_percent": 12.1, "total_ram_mb": 8176.0, "available_ram_mb": 2048.46, "ram_used_percent": 74.94, "swap_used_percent": 8.1, "system_drive_free_gb": 96.58, "system_uptime_hours": 31.79, "top_5_memory_processes": [{"name": "chrome.exe", "pid": 8120, "rss_mb": 405.2}, {"name": "Code.exe", "pid": 5408, "rss_mb": 381.7}, {"name": "python.exe", "pid": 9912, "rss_mb": 94.8}]}, "delta": {"ram_freed_mb": 308.24, "disk_freed_mb": 174.08}, "cleanup_totals": {"paths_count": 2, "files_removed": 37, "dirs_removed": 4, "bytes_freed": 182536192, "skipped_locked": 3}, "dns_flush": {"enabled": true, "dry_run": false, "flushed": true}, "restart": {"status": "not_needed", "restart_scheduled": false, "uptime_hours": 31.79, "free_ram_percent": 25.06, "reason": "Thresholds not met: uptime_hours=31.79 (max 72.00), free_ram_percent=25.06 (min 15.00)"}, "restart_status": "not_needed", "logs_pruned": 0, "errors": []}
```

Reading it: available RAM rose `1740.22 → 2048.46 MB` (**308.24 MB freed**),
free disk rose `96.41 → 96.58 GB` (**174.08 MB freed**), cleanup removed
37 files / 4 directories (3 locked items skipped), DNS was flushed, and no
restart was scheduled because uptime (31.79 h) and free RAM (25.06%) are both
comfortably inside the gates. Snapshot deltas are measured on a live system,
so small background fluctuations are normal — `--diagnose` averages them
over the last 10 runs.

## Troubleshooting

- **`Python executable not found: ...\.venv\Scripts\python.exe`** — create
  the venv as shown in Setup; the installer looks for the local `.venv` on
  purpose so the task never depends on a system-wide Python.
- **`Optimizer already running`** — another instance holds the PID lock, or a
  previous run was interrupted. Locks auto-clear after 60 minutes.
- **Execution-policy errors** — run the installer via
  `powershell -ExecutionPolicy Bypass -File .\scripts\install_scheduler.ps1`
  (process-scoped; no persistent policy change needed).
- **Task not found on uninstall** — `-Uninstall` is a safe no-op in that case.
- **A restart was announced** — cancel within the grace window with
  `shutdown /a`, exactly as the shutdown message describes.

## Design principles (see `AGENTS.md`)

Deterministic and offline in Tier 1 · LLM only behind the on-demand
`--diagnose` flag · never force-kill or blindly restart · handle
`PermissionError`/`OSError` per item and log structured JSONL · bounded
memory and sequential I/O for HDD-era hardware.
