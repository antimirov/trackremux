---
name: trackremux
description: >-
  Use TrackRemux in non-interactive CLI mode to scan, filter, sort, inspect,
  select, drop, reorder, retag languages/titles, condition HD audio (DTS,
  TrueHD, FLAC, PCM to EAC3/AC3), import synced donor audio tracks, manage
  profiles/queues, and batch-remux video files with structured JSON output.
  Use when the user asks to inspect, clean up, optimize, or remux MKV/MP4/AVI/MOV/M4V
  media libraries or tracks without launching the interactive curses TUI.
---

# TrackRemux CLI Skill

TrackRemux is a lossless (video stream-copy) media track manager and remuxer.
Always use explicit CLI subcommands with `--json` when calling it from an AI
agent or script.

> **Do not invoke bare `trackremux` or `trackremux <path>`** in a non-interactive
> shell: it detects the missing TTY, prints a warning to `stderr`, prints CLI
> help to `stdout`, and exits with status `2` instead of launching the `curses`
> TUI.

## Prerequisites

- Verify `trackremux` is available (`trackremux --version`; or run via
  `uv run trackremux` inside the repository) and that `ffmpeg`/`ffprobe` are
  on `PATH`.
- Check `--cli` (`trackremux --cli`) or `trackremux <subcommand> --help` if
  unsure about any option.

## Recommended Workflow

1. **Discover & prioritize** with `scan --json`:
   ```bash
   # Largest audio tracks first, DTS/DTS-HD only
   trackremux scan /path/to/movies --sort audio_size --filter dts --json

   # Most audio tracks first across all HD codecs (TrueHD, PCM, DTS, FLAC)
   trackremux scan /path/to/movies --sort tracks --filter hd -r --json
   ```
   - `--sort`: `name`, `size`, `tracks` (audio track count), `all_tracks`,
     `audio_size`, `duration`. Default direction is `asc` for `name` and `desc`
     for numeric modes; override with `--order asc|desc` or `--reverse` (mutually
     exclusive).
   - `--filter`: `all`, `dts` (`dts`/`dts-hd` only), `hd` (`truehd`, `pcm_*`,
     `dts`, `dts-hd`, `flac`).
   - Other useful flags: `--search QUERY`, `--limit N`, `--tracks`, `--force`
     (bypass SQLite probe cache), `-v`/`--verbose` (live progress logs to
     `stderr`), `--debug` (per-file `stat` timings, cache DB path, full tracebacks
     on interrupt). Logs always go to `stderr`, so `--json` stdout stays clean.
     Note: root `trackremux -v` still prints version; place `-v` after the
     subcommand (or use `--verbose`/`--debug` before or after it).
   - Always check `probe_errors` / per-file `probe_error` in the JSON output.

2. **Inspect streams** before editing:
   ```bash
   trackremux inspect "/path/to/movie.mkv" --include-external --json
   ```
   - Use each track's `index` (ffprobe stream index) in remux flags.
   - If an external track shares a stream `index` with an internal track (common
     with `index=0`), target it unambiguously using `pos:<N>` (the 0-based
     `position` field from `inspect`).
   - Inspect `display_language` (inferred from title when `language` is `und`),
     `is_default`, `is_forced`, `is_commentary`, `is_description`, `is_sdh`,
     `is_hd_audio`, `hd_audio_badge`, `source_path`, and `converted_path`.

3. **Dry-run first** before writing media files:
   ```bash
   trackremux remux "/path/to/movie.mkv" \
     --keep 1,2 \
     --order 0,2,1 \
     --set-lang 2=rus \
     --set-title "2=Russian Dub" \
     --convert-audio \
     --mode local \
     --dry-run --json
   ```
   - Review `output`, `estimated_size_bytes`, `enabled_tracks`, and
     `command_shell` before executing without `--dry-run`.
   - `--keep` **auto-keeps video tracks** unless you also pass `--strict-keep`
     or explicitly list the video stream in `--drop`.
   - **Order of operations** inside `remux`:
     1. Discover external tracks (`--include-external`; `--enable-external` implies it and enables them)
        and import donor tracks (`--donor ...` on single-file remux).
     2. Apply `--set-lang` (updates language rules) and `--set-title`
        (updates commentary/description/SDH classifiers and output title metadata).
     3. Apply profile/rule flags (`--apply-profile`, `--config`, `--keep-langs`,
        `--discard-langs`, `--discard-commentaries`, `--discard-descriptions`,
        `--discard-sdh`, `--prefer-ac3-over-hd`). Imported donor tracks stay
        protected from profile filtering unless dropped explicitly.
     4. Apply `--keep` and `--drop`.
     5. Apply `--order` (listed tracks move first in that exact order; remaining
        tracks keep their relative order after them).
   - Output modes (`--mode`):
     - `local` (default, safest): `<cwd>/converted_<name>.mkv` (or
       `<cwd>/converted_<dir>/<name>.mkv` for multi-file `--batch`).
     - `remote`: next to the source file as `converted_<name>.mkv` (or
       `<source_parent>/converted_<dir>/<name>.mkv` for multi-file `--batch`).
     - `overwrite`: atomic staging swap replacing the source file (confirm with
       the user before overwriting originals).
     - `--output PATH`: explicit output path for single-file remux only
       (cannot be combined with `--mode overwrite`).

4. **Verify the result**:
   - Check the JSON result (`status == "completed"`, `output_size_bytes`,
     `saved_bytes`), then re-run `trackremux inspect "<output>" --force --json`
     when verifying metadata, ordering, or transcoded codecs.

## Common Workflows

### Batch-process a TV season or collection
```bash
# 1. Detect matching structural-fingerprint groups
trackremux batches /path/to/show --json

# 2. Preview template edits applied across all files in the folder/batch
trackremux remux /path/to/show --batch --apply-profile --convert-audio --mode remote --dry-run --json

# 3. Execute (omit --dry-run), or enqueue for sequential execution
trackremux remux /path/to/show --batch --apply-profile --convert-audio --mode remote --enqueue --json
trackremux queue run --json
```

### Find and import a synced donor audio track (hybrid remux)
```bash
# Find duration-matched candidates (±1.5%) and score sync offset via ebur128
trackremux donor "/path/to/target.mkv" /path/to/library -r --analyze --json

# Dry-run importing donor audio stream 1 (omit --donor-offset to auto-align)
trackremux remux "/path/to/target.mkv" \
  --donor "/path/to/donor.mkv" \
  --donor-tracks 1 \
  --donor-lang ukr \
  --donor-offset 0.5 \
  --dry-run --json
```

### Manage language/rule profiles
```bash
trackremux profile show --json
trackremux profile set --keep-langs eng,rus --discard-commentaries true --prefer-ac3-over-hd true --json
trackremux profile check /path/to/movies -r --json
```
Language flags accept 3-letter ISO codes (`eng`, `rus`, `nld`, `ukr`, ...) or
known aliases (`en`, `english`, `ru`, `russian`, `nl`, `dutch`, ...).

### Queue management & cleanup
```bash
trackremux queue list --json                  # optional: --status pending|running|completed|failed (includes before/after track & size delta)
trackremux queue move <TASK_ID> up --json     # reorder pending task: up|down|top|bottom (supports unique ID prefix)
trackremux queue run --once --json            # process one pending task synchronously
trackremux queue retry --json                 # re-queue failed tasks as pending
trackremux queue remove <TASK_ID> --json
trackremux queue clear --json                 # clear completed and failed tasks
trackremux cleanup /path/to/library --json    # remove leftover .trackremux_trash / .trackremux_staging
```

## Safety Guidelines

- Prefer `--dry-run --json` before modifying files, and prefer `--mode local` or
  `--output` over `--mode overwrite` unless the user explicitly asks to replace
  originals in place.
- Confirm with the user before running `remux --mode overwrite` or `cleanup` on
  a production media library.
- Always use `--json` (or `--format json`) when parsing output programmatically.
  Errors under `--json` are structured: `{"error": {"message": ..., "type": ...}}`
  on stdout with a non-zero exit code. Use `--` before a path named like a
  subcommand (e.g. `trackremux -- scan`).
- Remember `--convert-audio` transcodes HD audio (`dts`, `dts-hd`, `truehd`,
  `flac`, `pcm_*`) through the EAC3/AC3 fallback chain without re-encoding
  video.
- Do not modify `config.toml` via `profile set` unless requested; pass
  per-command overrides (`--keep-langs`, `--discard-langs`, `--config PATH`,
  etc.) to `remux` instead.

## Exit Codes

- `0`: success
- `1`: operational error (missing file, invalid selector/language, failed remux
  or queue task)
- `2`: argument error, or bare `trackremux` / `trackremux <path>` invoked in a
  non-interactive terminal without a CLI subcommand
- `130`: interrupted (`Ctrl-C` / `KeyboardInterrupt`; pass `--debug` for full
  traceback)
