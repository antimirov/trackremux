# Changelog

All notable changes to this project will be documented in this file.

## [0.15.9] - 2026-12-26

### Fixed
- **TUI State Safety, Crash Fixes & Donor Alignment Lifecycle** (`#69`, `#75`): Deep-copied `MediaFile` in `TrackEditor.__init__` and deduplicated external tracks by `(source_path, index)` so explorer/scanner caches are never mutated in-place; guarded empty donor track lists against `IndexError` in `KEY_SPACE`/`KEY_ENTER`; clamped `selected_idx`/`scroll_idx` to `>= 0` and bounds-checked list accesses in `FileExplorer`, `QueueView`, and `BatchSelectorView`; added `_donor_gen`/`_donor_lock` synchronization and wired `DonorAligner.cancel_active()` on overlay cancel and app exit; retained `pending_refreshes` until `FileExplorer` is active; applied `_recognize_existing_output()` atomically under `_tracks_lock`; displayed `last_probe_error` in the error banner, synchronized `metadata`/`dts_badge_cache` reads, allowed batch `OVERWRITE` unless all batch episodes are queued, moved `stdscr.refresh()` after the Subtitle Preview Overlay, and persisted `local_cwd` for single-file `LOCAL` tasks (`#59`).
- **Cleanup TOCTOU, Atomic Finalize, MKV Attachments & Worker Safety** (`#70`, `#74`, `#55`, `#59`): Switched `.trackremux_staging` removal in `run_cleanup()` to atomic `os.rmdir()` (skipping `ENOTEMPTY`/`EEXIST`) and propagated `run_cleanup()`'s exit code from `trackremux --cleanup`; surfaced `trash_path` in a `RuntimeError` if `OVERWRITE` rollback fails; switched `robust_move()` to `os.replace()`, extended retries to transient I/O errnos with `fsync`, used `os.path.lexists()` for trash symlinks, and rejected symlink-to-directory output paths; normalized relative `batch_source_dir` with `os.path.abspath()`; preserved embedded MKV attachments/fonts via `-map 0:t?`, registered main-file offset tracks in the `-i` pre-scan, closed post-`Popen` cancellation races in `MediaConverter` and `QueueWorker`, retried transient `atomic_finalize()` errors with staging cleanup on failure, fixed the unreachable `frame=` progress branch, and caught per-file `atomic_finalize()` errors in `_cmd_remux`.
- **CLI, Batch, Probe & Donor Correctness** (`#71`, `#73`): Preserved `protected_track_ids` (imported `--donor` tracks) during `--keep`; scoped `--batch --set-title` title copying to only explicitly edited track positions; pruned hidden/`.trackremux_*`/`converted_*`/`temp_*`/`@eaDir` directories in `discover_external_tracks()`; updated `BatchDetector` to support 100+ episode numbers, `S01.E01`/bare `S01E01`, and normalized `-`/multi-space series names; skipped `is_attached_pic` and bounded `fps` in `nb_frames`/`total_frames`; added case-insensitive `None`-safe `Track.title`; clamped `+inf` loudness in `DonorAligner._extract_envelope()`; exited `1` from `profile show` on config load errors and rejected empty `--donor-tracks`.
- **Core Hardening (`prefer_ac3_over_hd`, Model Invariants & Queue PID Checks)** (`#59`, `#72`): Updated `prefer_ac3_over_hd` to match `ac3`/`eac3` without requiring `is_default=True`, exclude commentary/description tracks, and skip `"und"` cross-track suppression; added `__post_init__` invariants on `Track` and `MediaFile` and recognized `"dts-hd"` in `is_dts_hd_ma`; memoized `_is_owner_alive(pid)` per scan under `flock`, checked executable basename in `_is_ffmpeg_pid()`, and normalized paths via `os.path.realpath()` in `has_pending_task()`.

## [0.15.8] - 2026-12-20

### Fixed
- **Transient SMB/I/O Auto-Retries & Error Extraction** (`#46`): Expanded `QueueWorker`'s rolling `ffmpeg` line buffer to 40 lines, skipped `[out#...]` muxer summary lines and bare `Conversion failed!`, and prioritized lines matching error keywords so failures surface the actual read/write/muxer error. Added automatic retries (`MAX_IO_RETRIES = 2`, 3s → 6s interruptible backoff via `_stop_event.wait()`) for exit code `251`/`-5` (`EIO`), transient SMB/network error messages, and retryable `OSError` errnos (`EIO`, `ETIMEDOUT`, `ESTALE`, `EHOSTDOWN`, `ECONNRESET`, `ENETDOWN`, `ENETUNREACH`), skipping retries on permanent errors (`no space left`, `permission denied`, `read-only file system`). Resets to `pending` if cancelled during backoff, records `(after N attempts)` on exhausted retries, and documents retries in `QueueView` Help.

## [0.15.7] - 2026-12-20

### Changed
- **In-App Help Legends (`QueueView` & `TrackEditor`)**: Documented output mode tags (`OVR`, `REM`, `LOC`), audio actions (`COPY`, `AC3`, `EAC3`, `HD→`), track/size delta format (`v`/`a`/`s` `before→after`, `(langs)`, estimated size), status badges, `[PID:...]` ownership, and restart behavior (no mid-file `ffmpeg` resume) in `trackremux/tui/help.py`.

## [0.15.6] - 2026-12-20

### Changed
- **Single-Source `SKILL.md` Packaging (`hatchling`)** (`#45`): Switched the build backend from `setuptools` to `hatchling>=1.27.0`, mapped `skills/trackremux/SKILL.md` into `trackremux/skill/SKILL.md` via `[tool.hatch.build.targets.wheel.force-include]` (and included it in sdists), and removed the duplicate `trackremux/skill/SKILL.md` from git. Added a source-checkout fallback in `load_skill_markdown()`, replaced the parity test with `test_single_canonical_skill_file()`, and added an isolated wheel `trackremux skill --json` check to CI.

## [0.15.5] - 2026-12-20

### Added
- **Before/After Queue Summaries & Reordering** (`#44`): Added `summarize_remux_plan()`, `format_remux_summary_parts()`, `format_track_delta()`, and `format_compact_bytes()` in `trackremux/core/library.py`, plus `QueueManager.move_task(task_id, action, allow_prefix=...)` (`up`/`down`/`top`/`bottom`, keeping non-pending tasks anchored under `flock`). Updated `QueueView` with column-aligned `[MODE|CODEC] v: a: (langs) s: size` deltas (`COPY`/`AC3`/`EAC3`/`HD→` based on actual kept HD tracks; size column shown when width ≥ 115), fixed-width status labels, `Shift+↑`/`Shift+↓` reordering, and row-3 error/hint display. Added `trackremux queue move` and enriched `trackremux queue list` text/`--json` output, and updated `HelpView`, `README.md`, and `SKILL.md`.

### Fixed
- **Queue Worker Progress Bar Overlap** (`#44`): Positioned the `QueueView` progress bar dynamically after `Queue Worker: PROCESSING ` instead of hardcoded column `25`, preventing the `PROCESSIN` truncation.

## [0.15.4] - 2026-12-20

### Added
- **Deferred Queue Startup, Same-Volume Scan Pause & Directory Snapshots** (`#43`): Deferred `QueueWorker.start()` until the initial `FileExplorer` scan finishes (or a 10s fallback deadline; `single_file` mode still starts immediately) so `ffmpeg` does not starve startup directory listings. Added pure-string volume-prefix matching in `TrackRemuxApp` and `GlobalScanner.should_pause_background` to pause unprioritized `background_queue` probing on the active remux volume while keeping `priority_queue` items and other volumes running. Added a `dir_snapshot` SQLite table in `ProbeCache` so `FileExplorer` renders cached listings immediately with a `Syncing...` badge, skips SMB `os.listdir` during snapshot render, reconciles/prunes after live scans succeed, and preserves snapshots on scan failure. Updated the loading screen to display live scan counts and active queue job context (`Queue busy: <file> (<pct>%) — [V] Queue | [Q] Quit`).

## [0.15.3] - 2026-12-20

### Fixed
- **Non-Blocking TUI on Slow/SMB Mounts** (`#42`): Replaced `os.path.isdir()` in `FileExplorer` Enter/double-click handlers with `self.dirs` lookups; deferred `MediaProbe.ensure_verified()`, existing/residual output `os.path.exists()` checks, and `os.access(source_dir, os.W_OK)` into `TrackEditor._background_init()`; scheduled `TrackEditor._refresh_output_status()` asynchronously with a generation guard when `output_mode` changes instead of blocking `draw()`; pruned unrelated top-level subdirectories in `TrackEditor._scan_external_tracks()` while preserving track/language folders and movie-name matches.
- **Queue Failure Diagnostics** (`#42`): Captured the last meaningful non-progress, non-banner `ffmpeg` output line (skipping bare `Conversion failed!`) in `QueueWorker` and appended it to `error_message` in `queue.json`.

## [0.15.2] - 2026-12-20

### Added
- **Bundled `SKILL.md` & `trackremux skill` Command** (`#41`): Packaged `trackremux/skill/SKILL.md` as package data in wheels and sdists (verified byte-for-byte against `skills/trackremux/SKILL.md` by unit tests). Added `trackremux skill` to print the bundled markdown (`--json` wraps it in JSON), `--install {hermes,agents,gemini,claude}` to install into standard agent skill directories, and `--dir DIR` for custom targets. Updated the non-interactive TTY warning and `README.md` accordingly.

## [0.15.1] - 2026-12-20

### Fixed
- **Queue Durability, PID Safety & Concurrency** (`#24`, `#30`, `#36`): Guarded PID checks with `pid > 0` and verified `ffmpeg`/`trackremux` command lines before signaling (`SIGTERM` → `SIGKILL`); backed up corrupt/malformed `queue.json` instead of wiping it to `[]`; ignored unknown fields in `QueuedTask.from_dict()`; made `get_next_pending()` atomically claim tasks as `"running"`; added active in-process task tracking so `clean_stale_tasks()` skips live same-PID jobs; synchronized `reload_if_changed()` with `st_ino`; guarded `set_task_ffmpeg_pid()` to `"running"` tasks; added atomic `retry_failed_tasks()`; hardened `remove_task()` against running/missing/ambiguous IDs (supporting unique prefix match); extended `QueueWorker.stop()` join timeout during `atomic_finalize()`, reset interrupted tasks to `"pending"`, and isolated `on_task_completed` exceptions from task status.
- **Atomic Finalize, Staging, Output Collisions & Converter Cleanup** (`#25`, `#26`, `#32`, `#37`): Added unique `.{pid}.{uuid8}` staging filenames; rejected existing directories and identical staging/final paths in `atomic_finalize()`; restricted cross-device fallback to `errno.EXDEV` with temp-copy + `os.replace` and rollback cleanup; checked cancellation before each attempt, escalated `terminate()` → `kill()` + pipe close + staging cleanup on cancel/`BaseException` (`KeyboardInterrupt`); deduplicated inputs by `(abs_path, round(offset, 6))`; rejected zero enabled tracks; preserved stereo/mono DTS-HD MA channel counts, `(LANG)` suffix on titled transcoded audio, and external/donor tracks in `estimate_output_size()`; stopped unlinking `output_path` before `Popen`; enforced CLI `--output` validation, input deduplication, output uniqueness checks, and no-mkdir `--dry-run --batch`.
- **Batch Templating, Enqueue, Config, Cleanup & ProbeCache Shutdown** (`#27`, `#31`, `#38`): Mapped batch logical positions in original `track.index` order so reordering is preserved, filtered `source_path is None` on internal targets, eliminated cross-type positional fallback clobbering, and added `copy_titles`/`copy_external` flags; deep-copied `batch.files[0]` in `BatchSelectorView`; enforced matching fingerprints and per-file external discovery in CLI `--batch`, rejected `--donor` + multi-file `--batch` and `--dry-run` + `--enqueue`, validated tracks/outputs before enqueueing, and persisted `output_path`/`batch_dir`/`local_cwd` on `QueuedTask`; aborted `profile set` on malformed config and rejected empty/missing `--config` paths; skipped non-empty `.trackremux_staging` and symlinked targets in `cleanup`, used `os.lstat`, checked `root` itself, reported actual `freed_bytes`, and exited `1` on removal failure; added `close_default_probe_cache()` and clean CLI error handling for unexpected `ffprobe` failures.
- **Donor Alignment, AppConfig, Languages, Probe, Cache & Preview** (`#29`, `#32`, `#34`, `#39`): Expanded `DonorAligner._sliding_mae()` to the full overlapping envelope with a variance/silence floor and `ebur128` `t:` timestamp gridding; added killable `Popen` handles and thread-safe `DonorCache` with `realpath` self-exclusion and duration updates; switched `AppConfig` to identity-keyed `get_target_states_by_id()`, atomic `save()`, strict TOML type checks (with section-scoped/escaped Python 3.10 fallback), normalized `display_language` in `prefer_ac3_over_hd`, audio-only `discard_descriptions`, and `"director's cut"` exclusion; added `ja`/`ice`/`slo` aliases, right-to-left path language guessing preserving embedded tags, unique `trackremux_id` on discovered externals, `follow_symlinks=True` statting, symlink-cycle protection in recursive scans, and internal-audio `ref_track` validation; hardened `MediaProbe` (`-v error`, `timeout=60`, reachable `cp1251` fallback, `"N/A"`/`null`/case-insensitive tag parsing, pre-probe TOCTOU guard), `ProbeCache` (closed retry connections, lock-free mini-hash reads, fail-closed verify), and `MediaPreview` (locked state, kill escalation, missing-player cleanup).
- **TUI Safety, Converted `.mkv` Detection, HD Filter, EAC3 Badges & Docs** (`#28`, `#32`, `#33`, `#35`, `#40`): Computed overwrite residuals via `resolve_output_path`/`resolve_batch_output_path`, checked `has_pending_task` before prompting, and deleted residuals only after queuing succeeded; passed `batch_dir`/`local_cwd` for TUI batches; caught probe errors when opening `TrackEditor`; locked full-path `pending_refreshes`, scoped `refresh_metadata()`, and preserved `force=True` refreshes in `priority_queue`; snapshotted `queue_worker.current_task`; hardened donor overlay and `_recognize_existing_output()` locking; detected `converted_<base>.mkv` for non-MKV files; broadened `[D]` filter to `MediaConverter.HD_CODECS` (including big-endian/float/u8 PCM codecs); recognized `eac3` for conditioned badges/restore; fixed audio preview stream mapping after reordering; caught `UnicodeEncodeError` in `safe_addstr`, used East Asian display widths in `get_display_name`, clamped tiny-terminal modals/help/`_edit_language`, fixed `TrackEditor` mouse hitboxes, fixed unused `ProgressView`/`BatchProgressView` bugs, and aligned `SKILL.md` and `profile check`.

## [0.15.0] - 2026-12-20

### Added
- **Non-Interactive CLI Mode** (`#20`, `#21`): Added headless subcommands (`scan`, `inspect`, `remux`, `batches`, `donor`, `profile`, `queue`, `cleanup`) with `--format text|json` / `--json` output backed by a zero-`curses` helper module (`trackremux/core/library.py`). Supports probe-cache-backed directory scanning with bulk `os.listdir()` converted-output detection, filtering (`all`, `dts`, `hd`), sorting (`name`, `size`, `tracks`, `all_tracks`, `audio_size`, `duration`), external track discovery, donor discovery and `ebur128` alignment/import, track selection (`--keep`, `--drop`, `--strict-keep`, `pos:N` selectors for colliding external indices), reordering, language/title edits, HD audio conditioning (`EAC3 → AC3` fallback), batch templating, `--dry-run`, and queue execution.
- **Non-Interactive Terminal Detection** (`#20`, `#21`): Invoking `trackremux` or `trackremux <path>` without a TTY emits a warning to `stderr`, prints CLI help to `stdout`, and exits with status `2` instead of launching `curses`. Added `--cli` to show CLI help inside a TTY.
- **Live Verbose/Debug Logging & Clean Interrupt Handling** (`#21`): Added `-v`/`--verbose` and `--debug` on all CLI subcommands (plus leading `--verbose`/`--debug` before a subcommand) writing timestamped progress, probe-cache hits/misses, and per-file `stat` timings to `stderr` so `--json` stdout stays clean. `KeyboardInterrupt` exits cleanly with status `130` (or full traceback with `--debug`).
- **AI Agent Skill** (`#21`): Added `skills/trackremux/SKILL.md` documenting CLI workflows, selector semantics, order of operations, safety guidelines, and exit codes.
- **All-Branch CI with `ruff` and `ty`** (`#22`, `#23`): Expanded `.github/workflows/ci.yml` to run on pushes to all branches (`**`), all pull requests, and `workflow_dispatch` with per-ref concurrency cancellation. Added `ruff` and `ty` checks alongside `flake8`, `mypy`, `compileall`, unit tests, `--version`/`--cli` smoke checks, and wheel verification.

### Fixed
- **Lint & Type Safety Cleanup** (`#22`, `#23`): Resolved pre-existing `ruff` and `ty` diagnostics across core, TUI, and test modules, including Python 3.10 `tomllib` conditional typing, `_donor_list` typing, `residual_file_to_delete` null guards, and safe `metadata` dictionary lookups.

## [0.14.3] - 2026-12-17

### Fixed
- **Surface Probe Failures in Media Browser**: `GlobalScanner._worker()` previously swallowed exceptions from `MediaProbe.probe_cached()` without invoking the completion callback, leaving unprobeable files (such as broken `ffprobe` installs or corrupt containers) stuck indefinitely on `Scanning:` and `[ .. probing .. ]`. Failed files now populate `MediaFile.probe_error`, advance scan completion, display a red `[       PROBE ERROR       ]` badge and `Scan Complete (N failed)` status, and show the underlying error message above the footer while still allowing `[R]escan` to retry.

## [0.14.2] - 2026-12-14

### Fixed
- **Table-Driven Title Language Inference**: Replaced the 3-language (`rus`/`jpn`/`eng`) special-case check in `Track.display_language` with `infer_language_from_title()` backed by `LANGUAGES`/`LANGUAGE_MAP` in `languages.py`. Track titles written for containers without ISO-639 stream language persistence (such as `(NLD)` in `.avi` files) and native aliases like `"русский"` resolve uniformly across all supported languages.

## [0.14.1] - 2026-12-14

### Fixed
- **Queue Concurrency, HD Audio Fallback & Atomic Swaps** (`#2`, `#3`, `#4`, `#5`, `#6`): Added `fcntl.flock` inter-process locking and unique atomic temp writes to `QueueManager`; unified `QueueWorker`, `ProgressView`, and `BatchProgressView` onto `MediaConverter.run_with_fallback()` (`EAC3 → AC3` fallback, history logging, staging cleanup, and `Track.nb_frames` progress); added `OVERWRITE` rollback recovery in `atomic_finalize()`, private `0700` temp dirs in `MediaPreview`, and empty-track / identity-safe discard guards in `TrackEditor`.
- **Terminal Bounds, Quoting, Batch Accuracy & TOML Config** (`#7`, `#8`, `#9`, `#10`, `#11`, `#12`): Added `safe_addstr()` and `clamp_modal()` across TUI views; switched command history/clipboard to `shlex.join()` and normalized FFmpeg input paths; aligned footer mouse hitboxes; made audio snippet extraction non-blocking and `QueueView` reloads mtime-gated; enforced `>= 2` files in `BatchDetector.detect_groups()` with stats-safe template application; migrated `AppConfig` to `tomllib` with language alias normalization.
- **UX Polish, Code Hygiene & CI Coverage** (`#13`, `#14`, `#15`): Rendered `[C]` copy feedback, scoped `convert_audio` per editor view, added `/` incremental search in `FileExplorer`, resolved all `mypy` and `flake8` issues, added 1 MB `history.log` rotation, and enabled `flake8`, `mypy`, and `unittest` checks in GitHub Actions CI.

## [0.14.0] - 2026-12-14

### Added
- **Persistent Global Probe Cache**: Added a multi-instance-safe SQLite (WAL mode) probe cache at `$XDG_CACHE_HOME/trackremux/probe_cache.db` (default `~/.cache/trackremux/probe_cache.db`).
- **Mount-Agnostic Identity & Mini-Hash Verification**: Keyed cached entries by `(filename, size_bytes, mtime_ns)` and dynamically rebound paths to the active mount point, surviving mount-point shifts (e.g., `/Volumes/Media` vs `/Volumes/Media2`) across sessions. Computes a fast 128 KB (`64 KB head + 64 KB tail`) BLAKE2b mini-hash with `F_RDAHEAD=0` once per probe for mtime-drift fallback and single-file verification on open.
- **Directory Load & Converted Badge Optimizations**: Consolidated file stat collection into the `os.scandir` pass, bulk-checked `converted_*` counterparts via directory listings, cached badge probes, and deduplicated queued scan items.

## [0.13.4] - 2026-11-26

### Added
- **Automated CI/CD & PyPI Release Workflows**: Added GitHub Actions workflows ([ci.yml](.github/workflows/ci.yml) and [release.yml](.github/workflows/release.yml)) using `uv` to verify builds, publish distributions to PyPI (`uv build` + `uv publish`) on `v*` tag pushes, and create GitHub Releases with changelog notes and attached wheel/sdist artifacts.

### Security
- **Dependabot Alert #2 (`black`)**: Upgraded the `black` dev dependency to `>=26.10.1` in `pyproject.toml` and `uv.lock` to remediate `GHSA-cg8m-r9f2-5wm2` (`CVE-2026-114134`).
- **Secret & Artifact Hygiene**: Ignored `.env`, `.env.*`, and `dist/` in `.gitignore`.

## [0.13.3] - 2026-11-26

### Fixed
- **Single-File Save & Exit Bug**: Fixed a bug where launching `trackremux <file>` directly and starting a conversion (`[S]` → Overwrite/Local/Remote) switched `TrackEditor` to `back_view=None`, immediately terminating the application and stopping the background worker before the task could run. Single-file launches now transition into `QueueView` to monitor the active conversion.
- **Single-File Active Task Quit Guard**: Added a quit confirmation dialog to `TrackEditor` when launched in single-file mode (`back_view=None`), preventing accidental `Q`/`ESC`/`Ctrl+C` exits while background queue tasks are active. Also added `[V]` in `TrackEditor` to open `QueueView` directly.
- **Residual Local Output Path Check**: Fixed `_handle_output_dialog()` in `TrackEditor` using `self.app.start_path` (which is a file path in single-file mode) instead of the current working directory when checking for residual `converted_*` files.

## [0.13.2] - 2026-09-20

### Added
- **Lossless FLAC Audio Transcoding**: Added `flac` to the high-definition audio conditioning set (`HD_CODECS`). Enabling the `'C'` toggle in the editor or CLI will now transcode high-bitrate lossless FLAC audio streams into compatible AC3 tracks (192 kbps for stereo, 640 kbps for 5.1/surround), significantly reducing media file sizes without requiring manual command lines.
- **Accurate FLAC Size Savings Estimation**: Updated `estimate_output_size()` to accurately model lossless FLAC source bitrates (~350 kbps per channel), correctly reflecting space savings in the TUI progress and preview views.
- **FLAC HD Badge & Title Cleanup**: The Media Browser now displays a `FLAC` badge in the HD audio indicators, and track title metadata rewrites automatically reflect new codec labels when transcoding FLAC, TrueHD, PCM, or DTS streams.

## [0.13.1] - 2026-05-25

### Added
- **Graceful Active Process Shutdown on Quit**: When quitting trackremux via `Q`, `ESC`, or `Ctrl+C`, the TUI now displays a clean "Shutting down active worker thread cleanly..." status screen while the background worker terminates. Any active `ffmpeg` subprocesses spawned during the current session are gracefully shut down with `SIGTERM` (and forcefully killed with `SIGKILL` if they fail to terminate within a 1.5s timeout) to prevent orphan/zombie processes. Active tasks are automatically reverted to `pending` in `queue.json` so they can be resumed cleanly on next launch.
- **Background PID Tracking**: Added robust logging and active tracking of `ffmpeg_pid` in the persistent `queue.json` file. The PID is saved immediately upon launching a conversion task and cleared cleanly upon completion or abort, enabling precise startup cleanup of orphan processes.
- **Detailed Failed Jobs List in Startup Prompt**: Enhanced the startup prompt for failed jobs to list the filenames of the first five failed tasks, providing visual clarity on what will be re-queued.
- **Shutdown Status Screen**: Added a clear visual indicator screen when exiting the application with active conversions, showing that the background worker is shutting down cleanly.

### Fixed
- **Queue Manager Thread-Safety Race Condition**: Fixed a race condition where the TUI thread drawing frames called `load()` concurrently with the background worker thread mutating task statuses and writing updates to disk. This could cause the loaded stale task status to overwrite the memory state before the worker completed a write, reverting completed tasks back to `"running"` status (e.g. leaving successfully completed tasks stuck in the UI). Added a reentrant lock (`threading.RLock`) to `QueueManager` to synchronize all disk and memory state modifications.
- **Donor Sync False-Positive on Volume-Mismatched Tracks**: `DonorAligner._sliding_mae()` was computing absolute loudness differences between the reference and donor envelopes. When the two tracks had significantly different average volume levels (e.g. a heavily compressed Russian dub vs. a dynamic French original, ~18 dB apart), the raw MAE stayed artificially high (~15 dB) across every shift position, making every candidate look equally terrible and causing the algorithm to return a random low-confidence offset (often 14–18 seconds). The comparison now applies **zero-mean normalization** to each overlapping segment before computing the MAE, so the matching operates on the *shape* of the loudness envelope rather than absolute levels. This yields correct sub-frame offsets (≈ 0.0 s) with high confidence (≥ 80%) in cases that previously failed completely.

## [0.13.0] - 2026-05-23

### Added
- **Startup Failed-Jobs Prompt**: On launch, if any tasks in the persistent queue have `failed` status from a previous run (e.g. due to a network dropout), the TUI now shows a modal dialog prompting you to re-queue them all to `pending` with a single `[Y]` keypress, or leave them failed with `[N]`/`ESC`.

### Fixed
- **Selection Highlight Override Bug**: Files displayed with a status colour override in the file browser (e.g. already queued or completed) were overriding the cursor selection background, making the active row invisible when scrolling over them. The row-drawing logic now always enforces the selection colour on the highlighted row while keeping any status attributes (bold/dim) cleanly layered on top.
- **Ghost Task Double-Bind Lock**: Deleting a task from the queue while it was technically in `running` state was silently blocked by a safety guard. If the underlying `ffmpeg` process had already died but the task never transitioned away from `running`, users were locked out: they could not delete the task and could not re-add the file because `has_pending_task()` still considered it active. The deletion guard in the Queue View is now relaxed to `task.status != "running" or not self.worker.is_running()` — pausing the queue lets you delete any task, including ghost ones.
- **Worker Thread Restart Leaves Ghost Running Tasks**: Stopping and restarting the background worker within the same process session (e.g. pausing/resuming the queue) left the previous task's `status = "running"` with the current PID. `get_next_pending()` would then skip it forever because the owner looked alive. `QueueWorker.start()` now calls `clean_stale_tasks()` before spawning the thread, automatically resetting any orphan running tasks owned by the current process back to `pending`.
- **Progress Percentage Stalling on Stream-Copy Jobs**: The progress bar could stall at 0% for pure remux (stream-copy) operations that produce no `frame=` events. The ffmpeg progress parser now additionally reads `total_size` bytes and compares against the pre-calculated `estimated_size_mb`, and also extracts the `time=` field from inline `frame=...` status lines, ensuring smooth percentage and ETA updates even for fast stream-copy tasks.

## [0.12.3] - 2026-05-08

### Added
- **Live Queue Status in TUI**: The Media Browser now actively displays `[ RUNNING xx% ]` or `[ PENDING ]` badges directly on files that are in the background queue.
- **Active Task Protection**: The Track Editor now displays a prominent `⚙ BACKGROUND PROCESSING: xx%` banner at the top of the screen if you open a file that is actively being remuxed, serving as a visual warning.
- **Dynamic Versioning**: The `[ ABOUT ]` screen in the Help menu now automatically detects and displays the correct package version from metadata instead of using a hardcoded string. 

### Fixed
- **Aggressive Zombie Process Hunting**: Fixed a severe issue where an orphaned `ffmpeg` process could indefinitely hang at 100% CPU if TrackRemux crashed or was forcefully killed during a network remux. The Queue Manager now explicitly hunts down and kills (`SIGKILL`) the specific `ffmpeg` PID associated with an abandoned task before adopting it back to the pending queue.
- **Project Lore Restoration**: Restored the original, authentic "Vibe coded on a Friday evening" project description across the README and Help screens.

## [0.12.2] - 2026-04-25

### Fixed
- **Startup Crash Hotfix**: Fixed a critical `NameError` introduced in 0.12.1 where missing imports for `KEY_CTRL_C` caused the application to crash instantly upon launch before the UI could even render.

## [0.12.1] - 2026-04-25

### Fixed
- **Multi-Instance Safety**: Added PID-based ownership to queued tasks. If you run multiple instances of TrackRemux (e.g., in different directories), they will no longer steal each other's background tasks. A central queue is maintained, and "abandoned" tasks from closed instances are automatically adopted by active ones. Queue view (`[V]`) now clearly labels tasks owned by other instances.
- **Atomic Queue Saves**: Upgraded queue file saving to use atomic file swaps, preventing file corruption when multiple instances try to save the queue simultaneously.
- **Duplicate Queue Prevention**: Added strict guards to the Track Editor. If a file is already `pending` or `running` in the background queue, trying to queue it again will be blocked with an error message, preventing duplicated processing and wasted resources.
- **Audio Previews**: Fixed a bug where track audio previews would continue playing in the background when navigating to overlays (like Save, Profile, or Language dialogs).
- **Quit Confirmation**: Added a safety dialog when attempting to quit the application (`Q` or `ESC`) while there are active tasks in the background queue. This prevents accidental interruption of your remuxing batch.
- **Zombie Task Recovery**: Fixed a bug where background worker threads were not auto-starting upon application launch, causing "zombie" tasks from crashed or forcefully closed terminal sessions to be permanently ignored. The worker now auto-starts, detects dead processes, and automatically adopts and resumes their stuck tasks.
- **Ctrl-C Safety**: Added `Ctrl-C` to the standard exit handlers. Pressing `Ctrl-C` will now correctly trigger the active tasks confirmation dialog instead of instantly and silently killing the app without warning.

## [0.12.0] - 2026-04-24

### Added
- **Asynchronous Batch Queueing**: Remuxing operations are now fully offloaded to a persistent background worker. Pressing `[S]ave` instantly queues the file without blocking the UI, allowing you to quickly queue up dozens of files and walk away.
- **Background Queue View**: Added a new dedicated `[V] Queue` view that lets you monitor the background worker, see realtime progress of ongoing jobs, and view detailed stats for queued and completed tasks directly from the TUI.

## [0.11.0] - 2026-04-24

### Added
- **Auto-Exclude Commentary & Extras**: Added a major new feature to automatically filter out non-main tracks. You can now configure your profile to discard:
  - **Commentaries**: Tracks with "Commentary", "Director's", "VFX" in the title or marked with `comment` disposition.
  - **Audio Descriptions**: Tracks for the visually impaired.
  - **SDH Subtitles**: "Subtitles for the Deaf and Hard of Hearing" (e.g. titles with `(SDH)`).
- **Profile UI Update**: Expanded the `[P] Profile` overlay with three new toggles for these exclusions, providing instant library-wide cleanup.

### Fixed
- **Improved Size Estimation**: Expanded bitrate estimation to support **Opus**, **Vorbis**, **TrueHD**, **ALAC**, and **DTS-HD MA** tracks. Also added a threshold to ignore "dummy" reported bitrates (< 1kbps) that were previously causing files to show as 0.0MB.

## [0.10.3] - 2026-04-23

### Fixed
- **0.0MB Audio Size Bug**: Resolved an issue where audio tracks with missing bitrate information in their metadata were reported as "0.0MB". Added a conservative bitrate estimation fallback (e.g., 192kbps for HE-AAC 5.1) and updated the TUI to indicate estimated sizes with a `~` prefix (e.g., `~351.5MB`).
- **Robust Metadata Probing**: Improved stream bitrate detection to perform case-insensitive searches for tags like `BPS` and `bitrate`, ensuring better compatibility with older remuxes.

## [0.10.2] - 2026-04-03

### Changed
- **Strict Batch Fingerprinting**: Improved batch grouping safety. The Structural Fingerprint now strictly factors in audio/subtitle codecs and channel counts, not just the track language and count. This prevents TrackRemux from mistakenly grouping differing releases (e.g., Blu-Ray and WebDL) of the same season together, which previously caused dangerous mismatches when applying templates.

## [0.10.1] - 2026-04-03

### Fixed
- **CLI Parsing Bug**: Fixed a dangerous bug where passing `--cleanup` at the end of the command (`trackremux /path/ --cleanup`) caused `argparse` to misinterpret the flag, defaulting to `.` (the current working directory) and cleaning up the execution directory instead of the provided target `PATH`. Command line arguments are now evaluated safely.

## [0.10.0] - 2026-03-28

### Added
- **`[?]` Help Overlay**: Added a comprehensive, context-aware help system across all screens. Press `?` anywhere to see an explanation of the current view, detailed action guides, and "Why" context for advanced features like audio conditioning.
- **`--cleanup` CLI flag**: Run `trackremux --cleanup [PATH]` to find and delete all leftover `.trackremux_trash/` and `.trackremux_staging/` directories under a given path. Now lists the specific files found in each directory before removal, providing visibility into exactly what is being deleted.

### Changed
- **Cleaner Progress View**: Removed the live ffmpeg log panel during conversion — it was noisy, unscrollable, and provided no actionable information. The screen now focuses on progress bar, ETA, speed, and status. On failure, the last relevant ffmpeg error lines are shown prominently.
- **Inline Command Removed**: The full ffmpeg command is no longer shown in the UI during conversion. Use `[C]` to copy it to the clipboard at any time.
- **Wider Progress Bar**: The bar now uses `█` fill and is wider (up to 70 chars) for better visual clarity.

### Fixed
- **Stale Status Message**: Progress view no longer shows a frozen `"Attempting..."` label during normal stream-copy operations. Status now correctly reads `"Encoding: <codec>..."` only during actual audio transcoding.
- **Trash Auto-Cleanup**: Leftover `.trackremux_trash/` directories are now automatically removed after a successful overwrite. The safety net (holding the original) is created and deleted within the same atomic operation.

## [0.9.2] - 2026-03-24

### Fixed
- **Smart Language Inference**: Using stream titles to automatically infer track languages (e.g., "Japanese" -> `jpn`) when container metadata is missing or set to `und`.
- **AVI Metadata Bridge**: Automatically syncs chosen track languages into stream titles for metadata persistence in containers like AVI.
- **Seamless Batch Workflow**: The TUI now automatically returns to the updated `Batch Selection` menu after conversion, enabling a "process next batch" without manual rescans.
- **Improved Batch Fingerprinting**: Refined batch detection to include track-language sequence, preventing incorrect grouping.
- **Logical Batch Reordering**: Overhauled batch processing to use logical track-type mapping (e.g., "1st audio track"), ensuring precise reordering across entire batches.
- **Robust File Finalization**: Added exponential backoff retries for file moves to handle transient filesystem locks on network shares.
- **Legacy Tag Recovery**: Improved probe logic for legacy `cp1251` and `koi8-r` encodings.
- **Unicode Robustness**: Standardized internal decoding to handle arbitrary bytes safely, preventing crashes.

## [0.9.1] - 2026-03-09

### Fixed
- **Hotfix**: Resolved a critical syntax error in the Editor's output mode dialog introduced in 0.9.0.

## [0.9.0] - 2026-03-07

### Added
- **Donor Audio Track Import (Hybrid Remuxing)**: Seamlessly import dubbed audio tracks from alternative releases. Press `[D]` in the Editor on any audio track to open the Donor File Picker.
- **Bulk Deep Analysis**: Press `[A]` in the Donor picker to instantly calculate exact sync offsets for all candidates in the list using FFmpeg `ebur128` loudness enveloping.
- **Exhaustive Track Scanning**: The deep analysis algorithm automatically scans all audio tracks within a donor container to find the absolute best match without guessing.
- **TrueHD & PCM Support**: Added full support for high-resolution Dolby TrueHD and raw PCM audio streams.
- **Dynamic HD Audio Badging**: Explorer UI now dynamically detects and displays the highest-tier codec badge (`THD`, `PCM`, or `DTS`) for each file.
- **Smart Profile Protection**: The `prefer_ac3_over_hd` logic now intelligently checks for the `default` disposition flag. It will only drop HD audio if a native primary AC3 track exists, ensuring director's commentaries and secondary tracks don't accidentally suppress the main soundtrack.

### Changed
- **HD Audio Terminology**: Unified "DTS" branding into "HD Audio" across filters and toggles. 
  - Explorer filter `[D]` is now labeled `Filter: HD Aud`.
  - Editor toggle `[C]` is now labeled `HD Audio Conditioning (THD/DTS → EAC3/AC3)`.
  - Config key renamed to `prefer_ac3_over_hd` (with legacy fallback for `prefer_ac3_over_dts`).
- **UI Interaction Consistency**: Standardized Editor overlay keybindings to allow pressing `Q` or `ESC` interchangeably to cancel or close dialogs (e.g. Donor Picker, Profile Manager, Save Prompt).

### Fixed
- **Remux Progress ETA**: Resolved a persistent bug where conversion tasks involving only stream-copying (no transcoding) would display a 0s ETA. The estimate now robustly falls back to calculating media time from current frame counts.

## [0.8.1] - 2026-03-01

### Fixed
- **Explorer Filter Badges**: Resolved a visual bug where the explicit `DTS` badge disappeared from the 'TRACKS / AUDIO SIZE' column when the library was actively filtered by the `[D]` hotkey. DTS and `DTS>AC3` tags now persistently render when filtered.

## [0.8.0] - 2026-03-01

### Added
- **Intelligent Audio Fallback**: Advanced chain conversion. DTS-HD MA tracks now target high-quality EAC3 5.1 (1024kbps) instead of immediately downmixing to AC3. If a conversion fails due to ffmpeg encoder limitations, the system automatically catches the failure and falls back to the next codec in the chain (AC3 5.1) seamlessly.
- **Live Codec UI**: The progress header dynamically reflects the active codec processing attempt, while the completion screen appends a full visual history of fallback paths (e.g., `EAC3 5.1 ✘ (code 234) → AC3 5.1 ✔`).
- **Clean Track Formatting**: Track labels correctly present standard `Language: eng, Format: DTS-HD MA, Channels: 7.1` formatting and append exact transcoding targets cleanly `[→ EAC3 5.1]` to the tail of the string.

### Fixed
- **Accurate Progress & ETA**: Completely overhauled progress tracking during conversion. It now parses exact frame counts instead of arbitrary byte streams, resolving an issue where the progress bar would leap to 99% and ETA would read as 0.00s.
- **Dynamic File Size Estimates**: Fixed fundamentally flawed output size estimations during audio transcoding. The editor UI now accurately calculates file size reductions by dynamically swapping the original codec bitrates with encoded target bitrates, providing a realistic estimate instead of just repeating the original file size.


## [0.7.1] - 2026-02-28

### Fixed
- Fixed issue where the `[A]` Apply Profile hint didn't display correctly when evaluating boolean audio-conditioning logic alongside exact language matches.
- Minor refactors to improve TUI reliability across external track parsing edge cases.

## [0.7.0] - 2026-02-22

### Added
- **💾 Output Modes**: Introduced three save modes via an interactive `[O/L/R]` overlay dialog:
  - `[O]verwrite` — atomic in-place replacement of source files
  - `[L]ocal` — save `converted_*` files to the current working directory
  - `[R]emote` — save `converted_*` files next to the source files
  - Mode selection is remembered per session to avoid repetitive prompts.
- **📁 Smart Batch Output**: Batch conversions (TV seasons, collections) now create a `converted_<directory>/` folder with original filenames preserved inside, instead of prefixing every individual file.
- **🛡️ NAS-Safe Atomic Swaps**: All conversions write to a hidden `.trackremux_staging/` directory first, then atomically swap into place. Original files are safely moved to `.trackremux_trash/` during overwrites. Staging directories are automatically cleaned up after completion.
- **🔊 Audio Conditioning (DTS → AC3)**: Toggle `[C]` to transcode DTS/DTS-HD/TrueHD audio to universally compatible AC3 640k, ensuring Direct Play on devices like LG WebOS TVs without touching video streams.
- **⚡ Smart Default Profiles**: Configurable language preferences (`keep_langs`, `discard_langs`, `prefer_ac3_over_dts`) stored in `~/.config/trackremux/config.toml`. Interactive profile editor via `[P]` with cursor-based inline text editing and instant toggle saves. Auto-apply matching profiles to files with `[A]`.
- **🔍 Track Identity Preservation**: Injects a case-insensitive `trackremux_id` metadata tag into MKV streams for deterministic track re-mapping when reloading converted files, completely bypassing FFmpeg codec obfuscation.
- **🔐 Read-Only FS Detection**: The Save dialog automatically detects read-only source filesystems and warns users before attempting Overwrite or Remote saves.
- **📊 Contextual Save Dialog**: The Save overlay now shows exactly what will be created per mode — full output paths for single files, or directory names with file counts for batch operations.
- **🔍 Filter by DTS**: Added `[D]` hotkey to explicitly filter media list views exclusively to files with DTS-encoded formats.

### Changed
- **Batch Progress UI**: Batch conversions now show a dedicated progress view with file-by-file progress (`1/10`, `2/10`...), per-file progress bar, and a completion summary screen.

## [0.6.0] - 2026-01-26

### Added
- **🎯 Batch Processing**: Automatic detection and sequential processing of TV series and collections
  - **Smart Category Detection**: Recognizes series patterns (`S01E01`, `01x01`, `Ep01`) and groups by season.
  - **Anime-Style Support**: Smart detection of bare episode numbers (e.g., `Name 02`) with grouping logic that preserves the series context without creating redundant single-file seasons.
  - **Structural Fingerprinting**: Ensures all files in a batch share identical track configurations (video/audio/subtitle counts and languages).
  - **Batch Selector UI**: Review and select detected groups by pressing `[B]` in the Explorer view.
  - **Unified Conversion**: Edit one representative file and apply selections to the entire batch with per-file progress tracking.
- **🖱️ Comprehensive Mouse Interaction**:
  - **Fully Clickable Footer**: All footer actions across Explorer and Editor now respond to single mouse clicks.
  - **Smart Seek Controls**: Individual clickable `[←/→]` buttons in the editor for precise audio seeking.
  - **Track Reordering**: Clickable `[Shift+↑/↓]` icons in the footer to reorder tracks via mouse.
  - **Double-Click Support**: Files and directories now respond immediately to double-click without requiring prior selection.
- **📄 Version Flag**: Added `-v` / `--version` support pulling name, version, and description directly from package metadata.

### Changed
- **UI Architecture**:
  - **Split Footer Layout**: Sort controls are now left-aligned and actions right-aligned to prevent UI shifting during navigation.
  - **Simplified Navigation**: Removed the redundant header `[X]` button; all back/quit navigation is now consolidated in the footer.
- **Mouse Detection**: Switched to dynamic, position-based click detection for improved reliability across different terminal sizes.

### Fixed
- **Seek Backward**: Restored the missing `LEFT` arrow key handler in the audio preview.
- **Code Quality**: Removed all conversational/AI-generated comments for professional consistency.
- **Linting**: Resolved all `flake8` warnings regarding whitespace and indentation.

## [0.5.0] - 2026-01-25

### Added
- **Global Background Scanner**: Scanning no longer stops when navigating between folders. It runs persistently in the background.
- **Smart Prioritization**: The scanner now detects which files are visible on screen and bumps them to the front of the queue. Scrolling to "Z..." instantly scans "Z..." files.
- **Asynchronous Loading**: Large directories now open instantly with a "Loading..." spinner, eliminating startup freeze.
- **Rescan Hotkey**: Press `[R]` to force a re-scan of the current directory (bypassing cache).
- **Graceful Exit**: Added global `Ctrl+C` support to force-quit the application safely from any screen.
- **Dynamic Footer**: Context-aware footer labels (`Back` vs `Quit`).

### Fixed
- **Performance**: Fixed massive rendering lag on network drives by caching directory checks.
- **Startup**: Fixed 5+ second hang when opening large directories.
- **Consistency**: Unified `ESC`/`Q` behavior across the entire app.

## [0.4.0] - 2026-01-18

### Added
- **External Track Support**: Automatically detects audio (.ac3, .mka, etc.) and subtitle (.srt, .ass, etc.) files.
- **Recursive Scanning**: Scans `Audio/`, `Subs/` and other subdirectories (depth 2) for component files.
- **Language Detection**: Guesses track language from filenames (e.g., `movie.nld.ac3` -> Dutch) and directory names (`Subs/Eng/file.srt`). Support added for 30+ languages including Chinese, Arabic, Swahili, and more.
- **Manual Language Editing**: Select any track and press `[L]` to manually set its language code (e.g., `und` -> `eng`).
- **Robust Conversion**: 
    - Automatically forces **MKV** output for maximum compatibility.
    - Fixes "Invalid timestamp" errors for AVI source files using `-fflags +genpts`.
- **UI Enhancements**:
    - **Smart Filenames**: Truncates long filenames and removes redundant prefixes (e.g., matching movie name) for cleaner display in the list.
    - **Directory Navigation**: `FileExplorer` now supports navigating nested directories.
- **Track Reordering**: Move tracks up/down using `Shift+Up`/`Shift+Down`.
- **Mouse Support**: Complete mouse interaction for all lists and buttons.

### Changed
- **Default Selection**: External tracks are disabled by default to keep the workflow fast.
- **Navigation**: Standardized `[ESC]` / `[Q]` for Back/Quit across all views.

## [0.3.1] - 2026-01-17

### Changed
- **Entry Point**: Enabled module execution and running as uv tool.

## [0.3.0] - 2026-01-17

### Fixed
- Fixed GitHub URLs in `pyproject.toml`.

## [0.2.0] - 2026-01-17

### Trying to publish to PyPI

## [0.1.0] - 2026-01-17

- Initial release with TUI, track toggling, and basic FFmpeg conversion.
