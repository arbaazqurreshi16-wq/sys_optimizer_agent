# AGENTS.md — Strict Engineering Rules

These rules are mandatory for every human and AI contributor working in
this repository. If a proposed change conflicts with this file, the change
**MUST NOT** be merged until this file is explicitly amended.

**Strictly non-disruptive mode is permanent.** This optimizer exists to
quietly remove stale temporary files and report facts. It must never
disturb open work, applications, or system state — see §4, which overrides
any flag, config value, or threshold that suggests otherwise.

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
    file-age checks in §5), or environment-dependent heuristics that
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
  it must not close files or applications, kill processes, change system
  settings, flush caches, or trigger restarts on its own. Any action a
  diagnosis recommends still goes through the normal, deterministic,
  scheduled-path safety rules above — and §4 still forbids restart and
  settings changes outright.

## 4. Strictly Non-Disruptive Mode — No Closing, Killing, Settings, or Restarts

This section is absolute. No flag, config value, environment variable,
threshold, platform, or dry-run combination overrides it.

- **Never close open files, browser tabs, or applications.** Do not close
  handles, windows, tabs, documents, or sockets belonging to anything else,
  for any reason — including to release a locked temp file (§5: skip it
  instead).
- **Never kill processes.** No `kill`, `terminate`, SIGKILL, `taskkill /F`,
  graceful-stop requests, or equivalent against any process, user or system,
  directly or indirectly. Reading process metrics via `psutil` is allowed;
  signalling processes is not.
- **Never change system settings.** No power/network/registry/service/
  timezone/DNS-cache or other system-state changes. In particular, DNS
  flushing is permanently disabled in the scheduled/standard path
  regardless of `flush_dns_cache`.
- **Never trigger a system restart under any condition.** Restarts are
  permanently disabled in non-disruptive mode. This holds even if
  `--allow-restart` is passed, even if `allow_restart` is `true` in
  `config.json`, even if `--force-linux-reboot` is passed, on Windows and
  Linux alike, and regardless of uptime/RAM thresholds.
- When a restart is requested by flag or config, the codepath **MUST NOT**
  construct or run any restart command. It **MUST** instead log — in
  structured JSONL (§6), i.e. the `restart` record with status `disabled`
  and reason "Restarts are permanently disabled in non-disruptive mode",
  plus the console summary — that restarts are permanently disabled, and
  record only the requested-flag values for transparency.
- Uptime/RAM thresholds (`max_uptime_hours_for_restart`,
  `min_free_ram_percent`, `restart_grace_seconds`) may still be recorded
  as informational context in logs/diagnostics, but they **MUST NOT**
  trigger, recommend scheduling, or otherwise cause a restart.
- The PID lock (§8/previous guardrails) remains allowed: it only prevents
  overlapping optimizer runs and never signals or disturbs other processes.

## 5. File Operations

- Every file operation (stat, list, delete, rename, log prune)
  **MUST** handle `PermissionError` and `OSError` gracefully:
  - Catch them per-item, around the single operation.
  - Never let one locked, vanished, or protected item crash the run.
  - Skip the item, continue with the next, and log the failure (§6).
  - "Locked/in-use by a running app" is a normal skip: never close its
    handle, never retry aggressively, and never disturb/kill the locking
    process (see §4).
- Cleanup targets are limited to temporary/stale-cache locations only:
  Windows `%TEMP%`, `%LOCALAPPDATA%\Temp`,
  `%LOCALAPPDATA%\Microsoft\Windows\INetCache`, and `/tmp` on Linux
  (the OS tempdir, e.g. `$TMPDIR`, is the same class of location).
  `resolve_target_paths` **MUST** filter out every configured path that
  is not one of these roots or inside one of them, and the cleaner
  **MUST** re-check before touching any tree. Never expand cleanup to
  user documents, project folders, browser profiles, downloads, or any
  other location — a config entry alone does not authorise a new place.
- Only stale items may be removed: files/subdirectories older than
  `min_file_age_hours` in `config.json` (default: 2 hours). When in
  doubt, skip. Deletion is irreversible on HDD-era workflows — err
  toward leaving files behind.
- Any file or directory whose name matches `protected_folder_names`
  (default: `vscode`, `opencode`, `pip`, `npm-cache`) is **never**
  descended into or deleted, even if it appears under a target path.
  Match case-insensitively.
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
    `restart_disabled`, `optimizer_run`)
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
  - `allow_restart`: false (restarts are permanently disabled regardless;
    see §4)
  - `flush_dns_cache`: false (DNS flushing is permanently disabled
    regardless; see §4)
  - `min_file_age_hours`: 2 (only older temp items may be removed)
  - `log_retention_days`: 14
  - `target_temp_paths`: `%TEMP%`, `%LOCALAPPDATA%\Temp`,
    `%LOCALAPPDATA%\Microsoft\Windows\INetCache`, `/tmp` on Linux
  - `protected_folder_names`: files/folders that are never touched
  - Retained for informational logging only, never to trigger a restart:
    `max_uptime_hours_for_restart`: 72, `min_free_ram_percent`: 15.0,
    `restart_grace_seconds`: 90

## 8. Review Checklist

Before merging any change, verify:

- [ ] Scheduled path imports only stdlib + `psutil`; no network/LLM calls.
- [ ] `--diagnose` is the only path that can reach an LLM, and it is
      advisory-only.
- [ ] Strictly non-disruptive (§4): nothing closes files/tabs/apps, kills
      processes, changes system settings, or triggers a restart — even
      with `--allow-restart`, which only logs that restarts are
      permanently disabled in non-disruptive mode.
- [ ] Every file operation catches `PermissionError` / `OSError` per item
      and emits a JSONL record.
- [ ] Behaviour is deterministic (sorted iteration, no randomness) and
      light enough for a 4 GB, HDD laptop.
- [ ] `protected_folder_names` and `target_temp_paths` are honoured.
