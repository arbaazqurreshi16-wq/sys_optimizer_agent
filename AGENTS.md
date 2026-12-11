# AGENTS.md — Strict Engineering Rules

These rules are mandatory for every human and AI contributor working in
this repository. If a proposed change conflicts with this file, the change
**MUST NOT** be merged until this file is explicitly amended.

## 1. Target Hardware

- The system targets **low-end laptops only**: limited RAM (assume 4 GB or
  less), older / low-core-count CPUs, and HDD or SATA SSD storage.
- All work **MUST** be designed for that hardware first. Never assume a
  modern multi-core CPU, SSD/NVMe, large RAM, or a fast network.
- Scheduled code **MUST**:
  - Stay single-threaded (or use a worker count of 1) unless a change
    proves, with measurements on low-end hardware, that more is safe.
  - Use O(1) / streaming memory where possible: iterate directory entries
    and files one at a time; never load whole files, whole directory
    listings of large trees, or large trees into RAM.
  - Avoid busy-waiting, tight polling loops, and high-frequency timers.
  - Minimise disk seeks and small random writes on HDDs: batch log writes,
    avoid rewriting large files, and sort paths before traversal so I/O is
    sequential and deterministic.
  - Yield / sleep briefly between heavy batches so the user's foreground
    work is not starved.
  - Prefer stdlib streaming APIs (`os.scandir`, chunked reads) over
    third-party loaders or in-memory materialisation.

## 2. The 6-Hour Scheduled Optimizer Is Deterministic and Offline

- The scheduled optimizer runs every `schedule_interval_hours` (default:
  6 hours, see `config.json`) and **MUST** be 100% deterministic Python.
- It **MAY** use only:
  - the Python standard library, and
  - `psutil`.
- It **MUST NOT** use any other third-party dependency. Adding one requires
  registry approval and an update to this file.
- During scheduled runs there must be **zero** LLM calls and **zero** API /
  network calls of any kind:
  - No LLM inference, no cloud APIs, no HTTP clients, no telemetry beacons.
  - No `requests` / `urllib` / socket use for remote services.
  - No randomness, wall-clock-dependent branching (other than the explicit
    uptime / age checks in §4), or environment-dependent heuristics that
    make the same inputs produce different actions.
- The same machine state + the same `config.json` **MUST** always produce
  the same actions in the same order. Sort every directory listing,
  process list, and candidate list before acting on it.
- Scheduled runs **MUST** be idempotent and resumable: re-running after an
  interruption must not cause duplicate damage, and finishing one item
  must not depend on the previous item succeeding.
- A failure in one step **MUST NOT** abort the whole run; log it (§5) and
  continue with the next independent step.

## 3. LLM Usage Is Reserved for `--diagnose` Only

- LLM / API usage is permitted **only** behind the separate, on-demand
  `--diagnose` CLI flag, invoked explicitly by a human at a terminal.
- The scheduled path, imports, background loop, and default CLI invocation
  **MUST NOT** import, initialise, or call any LLM client — not even for
  logging, summarisation, retries, or "fallback" behaviour.
- `--diagnose` code paths **MUST** be physically separate from the scheduled
  optimizer (separate module / guarded entry point) so that a scheduled run
  cannot reach them accidentally.
- `--diagnose` output is advisory only. It **MUST NOT** gain new powers:
  it must not delete files, kill processes, flush caches, or trigger
  reboots on its own. Any action a diagnosis recommends still goes through
  the normal, deterministic, scheduled-path safety rules above.

## 4. Process and Reboot Safety

- **Never force-kill user applications.** No `kill`, `terminate`, SIGKILL,
  `taskkill /F`, or equivalent against user processes — directly or
  indirectly. If a process cannot be stopped gracefully, leave it alone
  and log it.
- **Never perform blind restarts.** There is no "restart because it has been
  a while", no restart on a timer, and no restart after the optimizer runs.
- A reboot is allowed **only** when **both** conditions hold at decision
  time (logical AND, not OR):
  1. System uptime exceeds `max_uptime_hours_for_restart`
     (`config.json`, default 72 hours; referred to as `max_uptime_hours`
     in requirements), **and**
  2. Free RAM is below `min_free_ram_percent`
     (`config.json`, default 15.0%).
- Every permitted reboot **MUST** be preceded by an abortable grace window
  of `restart_grace_seconds` (default: 90 seconds; never hard-code a
  shorter value) during which the user can cancel with Ctrl+C or an
  explicit prompt. Aborting **MUST** clean up and exit without rebooting.
- The reboot decision, both measured values, the thresholds compared
  against, and the grace-window outcome **MUST** be logged (§5) before
  any reboot is issued.
- If either measurement cannot be obtained (e.g. `psutil` error), treat
  the condition as **not met**. Fail closed: no reboot on unknown state.

## 5. File Operations

- Every file operation (stat, list, delete, truncate, rename, cache flush)
  **MUST** handle `PermissionError` and `OSError` gracefully:
  - Catch them per-item, around the single operation.
  - Never let one locked, vanished, or protected file crash the run.
  - Skip the item, continue with the next, and log the failure (§6).
  - "Locked by a running app" is a normal skip, not a reason to retry
    aggressively or to kill the locking process (see §4).
- Cleanup targets are limited to `target_temp_paths` in `config.json`
  (Windows `%TEMP%`, `%LOCALAPPDATA%\Temp`,
  `%LOCALAPPDATA%\Microsoft\Windows\INetCache`, with `/tmp` as the Linux
  fallback). Never expand cleanup to user documents, project folders, or
  any path outside this configured list without an explicit config change.
- Folders listed in `protected_folder_names` (default: `vscode`,
  `opencode`, `pip`, `npm-cache`) are **never** descended into or deleted,
  even if they appear under a target path. Match case-insensitively.
- Prefer deleting only stale items per the configured age policy; when in
  doubt, skip. Deletion is irreversible on HDD-era workflows — err toward
  leaving files behind.
- Path handling **MUST** use `os.path` / `pathlib` with `%VAR%` expansion
  (`os.path.expandvars`) so the same config works across user accounts.

## 6. Logging — Structured JSONL Metrics

- Every operation outcome **MUST** be logged as structured JSON lines
  (JSONL): exactly one JSON object per line, appended to the log file.
  No free-form print debugging in scheduled runs.
- Each record **MUST** include at minimum:
  - `timestamp` (ISO 8601, UTC)
  - `level` (`info` / `warn` / `error`)
  - `event` (stable snake_case name, e.g. `file_deleted`, `file_skipped`,
    `reboot_check`, `dns_flush`)
  - `path` or `target` when the event concerns a file/process
  - `result` (`ok` / `skipped` / `error`)
  - `error_type` and `error` when `result` is `error`
    (e.g. `"PermissionError"`, `"OSError"`)
- Log writes themselves are file operations: a failed log write **MUST
  NOT** crash the optimizer. Swallow `PermissionError` / `OSError` from
  the logger after a best-effort fallback (stderr), and continue.
- Logs are subject to `log_retention_days` (default 14): pruning expired
  logs follows the same per-item error-handling rules and is itself
  logged. Never delete the log file that the current run is writing to.

## 7. Configuration

- All thresholds, intervals, and paths live in `config.json`. Do not
  hard-code values that exist there; read them at startup with sane
  fallbacks matching the committed defaults.
- Required keys and defaults:
  - `schedule_interval_hours`: 6
  - `max_uptime_hours_for_restart`: 72
  - `min_free_ram_percent`: 15.0
  - `restart_grace_seconds`: 90
  - `log_retention_days`: 14
  - `flush_dns_cache`: true
  - `target_temp_paths`: Windows temp locations, with `/tmp` fallback
  - `protected_folder_names`: folders that are never touched

## 8. Review Checklist

Before merging any change, verify:

- [ ] Scheduled path imports only stdlib + `psutil`; no network/LLM calls.
- [ ] `--diagnose` is the only path that can reach an LLM, and it is
      advisory-only.
- [ ] No force-kill and no blind restart; reboot gate is uptime **AND**
      low free RAM, with the full 90-second abortable grace window.
- [ ] Every file operation catches `PermissionError` / `OSError` per item
      and emits a JSONL record.
- [ ] Behaviour is deterministic (sorted iteration, no randomness) and
      light enough for a 4 GB, HDD laptop.
- [ ] `protected_folder_names` and `target_temp_paths` are honoured.
