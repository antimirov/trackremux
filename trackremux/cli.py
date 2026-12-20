"""
Non-interactive CLI interface for TrackRemux.

Designed for scripts, pipelines, and AI agents with full feature parity across
scanning, filtering, sorting, inspection, track editing/reordering, language
and title updates, HD audio conditioning, batch templating, donor alignment,
profile management, persistent queue execution, and cleanup.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import time
from importlib import resources
from typing import Any, Optional, Sequence

from .core.batch import BatchDetector
from .core.cache import close_default_probe_cache
from .core.config import CONFIG_PATH, AppConfig
from .core.converter import MediaConverter
from .core.history import save_command
from .core.library import (
    FILTER_MODES,
    SORT_MODES,
    apply_track_edits,
    compute_audio_size_bytes,
    discover_external_tracks,
    filter_and_sort_media,
    find_converted_output,
    find_converted_outputs,
    find_donor_candidates,
    format_duration,
    format_remux_summary_parts,
    format_size_bytes,
    get_hd_audio_badge,
    import_donor_tracks,
    media_to_dict,
    normalize_language_code,
    scan_media_path,
    summarize_remux_plan,
)
from .core.models import MediaFile, OutputMode, Track
from .core.probe import MediaProbe
from .core.queue import QueueManager
from .core.worker import QueueWorker
from .tui.progress import (
    STAGING_DIR,
    TRASH_DIR,
    atomic_finalize,
    resolve_batch_output_path,
    resolve_output_path,
    resolve_staging_path,
)

CLI_SUBCOMMANDS = (
    "scan",
    "inspect",
    "remux",
    "batches",
    "donor",
    "profile",
    "queue",
    "cleanup",
    "skill",
)

SKILL_NAME = "trackremux"
SKILL_INSTALL_TARGETS: dict[str, tuple[str, ...]] = {
    "hermes": ("~", ".hermes", "skills", SKILL_NAME, "SKILL.md"),
    "agents": (".agents", "skills", SKILL_NAME, "SKILL.md"),
    "gemini": ("~", ".gemini", "config", "skills", SKILL_NAME, "SKILL.md"),
    "claude": ("~", ".claude", "skills", SKILL_NAME, "SKILL.md"),
}

CLI_EPILOG = """CLI subcommands (non-interactive, script/AI-agent friendly; all support --json):
  scan [PATH]              Scan, filter (dts/hd), sort (name/size/tracks/audio_size/duration)
  inspect FILE             Inspect all tracks, metadata, inferred languages, and external files
  remux FILE [FILE ...]    Select, drop, reorder, retag, condition HD audio, import donor & remux
  batches [PATH]           Detect TV/collection batch groups by structural fingerprint
  donor FILE [SEARCH_PATH] Discover duration-matched donor files and optionally align via ebur128
  profile show|set|check   View, edit, or preview config.toml language/rule profiles
  queue list|run|...       Inspect, execute, retry, remove, or clear queued background jobs
  cleanup [PATH]           Remove leftover .trackremux_trash and .trackremux_staging directories
  skill [--install ...]    Print or install the bundled AI agent SKILL.md

Run 'trackremux <subcommand> --help' for full options."""


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _wants_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False) or getattr(args, "format", "text") == "json")


class _CliLogger:
    """Timestamped stderr logger so verbose/debug logs never pollute JSON stdout."""

    def __init__(self, *, verbose: bool = False, debug: bool = False) -> None:
        self.debug_enabled = debug
        self.verbose_enabled = verbose or debug
        self._start = time.monotonic()

    def _write(self, level: str, message: str) -> None:
        elapsed = time.monotonic() - self._start
        print(f"[{elapsed:7.2f}s] [{level}] {message}", file=sys.stderr, flush=True)

    def info(self, message: str) -> None:
        if self.verbose_enabled:
            self._write("INFO", message)

    def debug(self, message: str) -> None:
        if self.debug_enabled:
            self._write("DEBUG", message)

    def handle_scan_event(self, event: str, data: dict[str, Any]) -> None:
        if not self.verbose_enabled:
            return
        if event == "scandir_start":
            self.info(f"Scanning directory: {data['dir_path']}")
        elif event == "scandir_done":
            self.info(
                f"Listed {data['files']} media file(s), {data['dirs']} subdir(s) "
                f"in {data['elapsed_ms']} ms"
            )
        elif event == "scandir_error":
            self.info(f"Skipping unreadable directory {data['dir_path']}: {data['error']}")
        elif event == "stat_done":
            self.debug(
                f"stat {data['path']} ({data['size_bytes']} B) in {data['elapsed_ms']} ms"
            )
        elif event == "stat_error":
            self.debug(f"stat error {data['path']}: {data['error']}")
        elif event == "cache_lookup_done":
            self.info(
                f"Probe cache: {data['hits']} hit(s), {data['misses']} to probe "
                f"({data['elapsed_ms']} ms)"
            )
            self.debug(f"Probe cache DB: {data['cache_db']}")
        elif event == "probe_start":
            self.info(f"[{data['index']}/{data['total']}] Probing {data['path']} ...")
        elif event == "probe_done":
            if data["error"]:
                self.info(
                    f"[{data['index']}/{data['total']}] ERROR in {data['elapsed_ms']} ms: "
                    f"{data['error']}"
                )
            else:
                self.info(
                    f"[{data['index']}/{data['total']}] Done ({data['tracks']} track(s)) "
                    f"in {data['elapsed_ms']} ms"
                )


def _get_logger(args: argparse.Namespace) -> _CliLogger:
    return getattr(args, "_logger", _CliLogger())


def _add_format_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Shorthand for --format json",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print live progress logs to stderr",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print detailed debug timings and full tracebacks on interrupt to stderr",
    )


def _parse_csv(raw: Optional[str]) -> Optional[list[str]]:
    if raw is None:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_int_csv(raw: Optional[str]) -> Optional[list[int]]:
    parts = _parse_csv(raw)
    if parts is None:
        return None
    values: list[int] = []
    for part in parts:
        if not part.isdigit():
            raise ValueError(f"Expected integer stream index, got '{part}'.")
        values.append(int(part))
    return values


def _parse_kv_list(raw_items: Optional[list[str]], flag: str) -> Optional[list[tuple[str, str]]]:
    if not raw_items:
        return None
    parsed: list[tuple[str, str]] = []
    for item in raw_items:
        if "=" not in item:
            raise ValueError(f"Invalid {flag} value '{item}'. Expected 'INDEX=VALUE'.")
        key, _, value = item.partition("=")
        key = key.strip()
        if not key:
            raise ValueError(f"Invalid {flag} value '{item}'. Track selector cannot be empty.")
        parsed.append((key, value))
    return parsed


def _parse_bool(raw: str) -> bool:
    norm = raw.strip().lower()
    if norm in ("true", "1", "yes", "on"):
        return True
    if norm in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean '{raw}'. Expected true/false.")


def find_cleanup_targets(root: str) -> tuple[list[dict[str, Any]], int]:
    """Find all .trackremux_trash and empty .trackremux_staging directories under root."""
    target_dirs: list[dict[str, Any]] = []
    total_bytes = 0
    abs_root = os.path.abspath(root)

    def _inspect_target(full: str, dir_name: str) -> None:
        nonlocal total_bytes
        if os.path.islink(full):
            return
        files_found: list[str] = []
        size = 0
        has_entries = False
        for dp, subdirs, files in os.walk(full):
            if subdirs or files:
                has_entries = True
            for f in files:
                f_path = os.path.join(dp, f)
                try:
                    size += os.lstat(f_path).st_size
                except OSError:
                    pass
                files_found.append(f)
        # Protect active/in-progress staging directories by removing only empty ones.
        if dir_name == STAGING_DIR and has_entries:
            return
        target_dirs.append({"path": full, "size": size, "files": files_found})
        total_bytes += size

    root_name = os.path.basename(os.path.normpath(abs_root))
    if root_name in (TRASH_DIR, STAGING_DIR) and os.path.isdir(abs_root):
        _inspect_target(abs_root, root_name)
        return target_dirs, total_bytes

    for dirpath, dirnames, _ in os.walk(abs_root):
        for d in list(dirnames):
            if d in (TRASH_DIR, STAGING_DIR):
                full = os.path.join(dirpath, d)
                _inspect_target(full, d)
                dirnames.remove(d)
    return target_dirs, total_bytes


def run_cleanup(
    root: str,
    *,
    as_json: bool = False,
    dry_run: bool = False,
    assume_yes: bool = False,
) -> int:
    """Remove leftover trackremux trash and empty staging directories under root.

    Deletion is destructive and recursive, so it requires explicit consent:
    --yes, or an interactive confirmation prompt. --dry-run only lists what
    would be removed. Non-interactive/JSON runs without --yes refuse.
    """
    target_dirs, total_bytes = find_cleanup_targets(root)
    if not target_dirs:
        if as_json:
            _emit_json(
                {
                    "root": root,
                    "found": 0,
                    "removed": 0,
                    "freed_bytes": 0,
                    "dry_run": dry_run,
                    "directories": [],
                }
            )
        else:
            print("No leftover trackremux directories found.")
        return 0

    size_mb = total_bytes / 1024 / 1024
    noun = "directory" if len(target_dirs) == 1 else "directories"

    if dry_run:
        if as_json:
            _emit_json(
                {
                    "root": root,
                    "found": len(target_dirs),
                    "removed": 0,
                    "freed_bytes": 0,
                    "dry_run": True,
                    "directories": [
                        {
                            "path": str(e["path"]),
                            "size_bytes": int(e["size"]),
                            "file_count": len(e["files"]),
                            "removed": False,
                            "error": None,
                        }
                        for e in target_dirs
                    ],
                }
            )
        else:
            print(f"Found {len(target_dirs)} {noun} ({size_mb:.1f} MB). Dry run, nothing removed:")
            for entry in target_dirs:
                print(f"  Would remove: {entry['path']}  ({int(entry['size']) / 1024 / 1024:.1f} MB)")
        return 0

    if not assume_yes:
        interactive = False
        try:
            interactive = bool(sys.stdin.isatty() and sys.stdout.isatty())
        except Exception:
            interactive = False
        confirmed = False
        if interactive and not as_json:
            print(f"Found {len(target_dirs)} {noun} ({size_mb:.1f} MB):")
            for entry in target_dirs:
                print(f"  {entry['path']}  ({int(entry['size']) / 1024 / 1024:.1f} MB)")
            try:
                answer = input("Permanently delete these directories? [y/N] ")
            except (EOFError, KeyboardInterrupt):
                answer = ""
            confirmed = answer.strip().lower() in ("y", "yes")
        if not confirmed:
            message = (
                "Cleanup aborted: deletion requires confirmation. "
                "Re-run with --yes to delete, or --dry-run to preview."
            )
            if as_json:
                _emit_json(
                    {
                        "root": root,
                        "found": len(target_dirs),
                        "removed": 0,
                        "freed_bytes": 0,
                        "dry_run": False,
                        "aborted": True,
                        "error": message,
                        "directories": [
                            {
                                "path": str(e["path"]),
                                "size_bytes": int(e["size"]),
                                "file_count": len(e["files"]),
                                "removed": False,
                                "error": None,
                            }
                            for e in target_dirs
                        ],
                    }
                )
            else:
                print(message, file=sys.stderr)
            return 1

    if not as_json:
        print(f"Found {len(target_dirs)} {noun} ({size_mb:.1f} MB). Cleaning up...")

    removed = 0
    results: list[dict[str, Any]] = []
    for entry in target_dirs:
        path = str(entry["path"])
        sz = int(entry["size"])
        files = list(entry["files"])
        error: Optional[str] = None
        try:
            if not as_json:
                print(f"  Removing: {path}  ({sz / 1024 / 1024:.1f} MB)")
                for f in files[:5]:
                    print(f"    - {f}")
                if len(files) > 5:
                    print(f"    - ... and {len(files) - 5} more files")
            shutil.rmtree(path)
            removed += 1
        except Exception as exc:
            error = str(exc)
            print(f"  Error removing {path}: {exc}", file=sys.stderr)
        results.append(
            {
                "path": path,
                "size_bytes": sz,
                "file_count": len(files),
                "removed": error is None,
                "error": error,
            }
        )

    freed_bytes = sum(int(r["size_bytes"]) for r in results if r["removed"])
    if as_json:
        _emit_json(
            {
                "root": root,
                "found": len(target_dirs),
                "removed": removed,
                "freed_bytes": freed_bytes,
                "dry_run": False,
                "directories": results,
            }
        )
    else:
        print(
            f"\nDone. {removed}/{len(target_dirs)} directories removed "
            f"({freed_bytes / 1024 / 1024:.1f} MB freed)."
        )
    return 0 if removed == len(target_dirs) else 1


def _resolve_config_path(raw_config: Optional[str], *, must_exist: bool) -> str:
    if raw_config is None:
        return CONFIG_PATH
    if not raw_config.strip():
        raise ValueError("--config path cannot be empty.")
    abs_path = os.path.abspath(raw_config)
    if must_exist and not os.path.isfile(abs_path):
        raise FileNotFoundError(f"Config file not found: {abs_path}")
    return abs_path


def _build_remux_config(args: argparse.Namespace) -> Optional[AppConfig]:
    """Build an AppConfig when profile or rule flags were passed."""
    rule_flags_set = any(
        [
            args.apply_profile,
            args.config is not None,
            args.keep_langs is not None,
            args.discard_langs is not None,
            args.discard_commentaries,
            args.discard_descriptions,
            args.discard_sdh,
            args.prefer_ac3_over_hd,
        ]
    )
    if not rule_flags_set:
        return None

    if args.config is not None:
        cfg_path = _resolve_config_path(args.config, must_exist=True)
        cfg = AppConfig.load(cfg_path)
        if cfg.load_error:
            raise ValueError(f"Failed to load config: {cfg.load_error}")
    elif args.apply_profile:
        cfg = AppConfig.load(CONFIG_PATH)
        if cfg.load_error:
            raise ValueError(f"Failed to load config: {cfg.load_error}")
    else:
        cfg = AppConfig()

    if args.keep_langs is not None:
        cfg.keep_langs = [normalize_language_code(x) for x in (_parse_csv(args.keep_langs) or [])]
    if args.discard_langs is not None:
        cfg.discard_langs = [
            normalize_language_code(x) for x in (_parse_csv(args.discard_langs) or [])
        ]
    if args.discard_commentaries:
        cfg.discard_commentaries = True
    if args.discard_descriptions:
        cfg.discard_descriptions = True
    if args.discard_sdh:
        cfg.discard_sdh = True
    if args.prefer_ac3_over_hd:
        cfg.prefer_ac3_over_hd = True
    return cfg


def _format_track_line(track: Track, pos: int, *, show_enabled: bool = True) -> str:
    state = "[X]" if track.enabled else "[ ]"
    prefix = f"{state} " if show_enabled else ""
    flags: list[str] = []
    if track.is_default:
        flags.append("default")
    if track.is_forced:
        flags.append("forced")
    if track.is_commentary:
        flags.append("commentary")
    if track.is_description:
        flags.append("description")
    if track.is_sdh:
        flags.append("sdh")
    if track.is_attached_pic:
        flags.append("attached_pic")
    if track.source_path:
        off_str = f" offset={track.offset_seconds:+.3f}s" if abs(track.offset_seconds) > 0.001 else ""
        flags.append(f"ext:{os.path.basename(track.source_path)}{off_str}")

    flag_str = f" [{' '.join(flags)}]" if flags else ""
    return f"  pos:{pos:<2} idx:{track.index:<2} {prefix}{track.codec_type:<8} {track.display_info}{flag_str}"


def _cmd_scan(args: argparse.Namespace) -> int:
    log = _get_logger(args)
    target = os.path.abspath(args.path)
    log.debug(
        f"scan target={target} recursive={args.recursive} force={args.force} "
        f"sort={args.sort} filter={args.filter}"
    )
    items = scan_media_path(
        target,
        recursive=args.recursive,
        force=args.force,
        on_event=log.handle_scan_event,
    )
    base_dir = target if os.path.isdir(target) else os.path.dirname(target)
    filtered = filter_and_sort_media(
        items,
        sort_by=args.sort,
        order=args.order,
        reverse=args.reverse,
        filter_mode=args.filter,
        query=args.search or "",
        base_dir=base_dir,
        limit=args.limit,
    )
    conv_t0 = time.monotonic()
    converted_map = find_converted_outputs([m.path for m in filtered])
    log.debug(
        f"Checked converted counterparts for {len(filtered)} file(s) "
        f"in {round((time.monotonic() - conv_t0) * 1000, 1)} ms"
    )

    if _wants_json(args):
        entries = [
            media_to_dict(
                m,
                converted_path=converted_map.get(m.path),
                include_tracks=args.tracks,
            )
            for m in filtered
        ]
        _emit_json(
            {
                "path": target,
                "recursive": args.recursive,
                "sort": args.sort,
                "order": args.order,
                "reverse": args.reverse,
                "filter": args.filter,
                "search": args.search,
                "total_scanned": len(items),
                "matched": len(entries),
                "probe_errors": sum(1 for m in items if m.probe_error),
                "files": entries,
            }
        )
        return 0

    if not filtered:
        print(f"No matching media files found in {target}.")
        return 0

    header = (
        f"{'BADGE':<5} {'AUD':>3} {'TRK':>3} {'AUDIO SZ':>10} {'SIZE':>9} "
        f"{'DURATION':>10} {'LANGS':<16} NAME"
    )
    print(header)
    print("-" * len(header))
    for m in filtered:
        display_name = os.path.relpath(m.path, base_dir) if os.path.isdir(target) else m.filename
        if m.probe_error:
            size_str = format_size_bytes(m.size_bytes)
            print(f"{'ERR':<5} {'-':>3} {'-':>3} {'-':>10} {size_str:>9} {'-':>10} {'-':<16} {display_name} ({m.probe_error})")
            continue
        badge = get_hd_audio_badge(m) or ""
        audio_bytes, est = compute_audio_size_bytes(m)
        audio_sz = ("~" if est else "") + format_size_bytes(audio_bytes)
        size_str = format_size_bytes(m.size_bytes)
        langs = ",".join(t.display_language for t in m.audio_tracks if t.display_language) or "und"
        if len(langs) > 16:
            langs = langs[:13] + "..."
        conv = " [converted]" if converted_map.get(m.path) else ""
        print(
            f"{badge:<5} {len(m.audio_tracks):>3} {len(m.tracks):>3} {audio_sz:>10} {size_str:>9} "
            f"{format_duration(m.duration):>10} {langs:<16} {display_name}{conv}"
        )
        if args.tracks:
            for pos, track in enumerate(m.tracks):
                print(_format_track_line(track, pos, show_enabled=False))

    err_count = sum(1 for m in items if m.probe_error)
    summary = f"\nShowing {len(filtered)}/{len(items)} file(s)"
    if err_count:
        summary += f" ({err_count} probe error(s))"
    print(summary)
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    file_path = os.path.abspath(args.file)
    if not os.path.isfile(file_path):
        print(f"Error: File '{file_path}' not found.", file=sys.stderr)
        return 1

    media = MediaProbe.probe_cached(file_path, force=args.force)
    if args.include_external:
        ext_tracks = discover_external_tracks(file_path, media, force=args.force)
        media.tracks.extend(ext_tracks)

    converted_path = find_converted_output(file_path)
    if _wants_json(args):
        _emit_json(media_to_dict(media, converted_path=converted_path, include_tracks=True))
        return 0

    audio_bytes, est = compute_audio_size_bytes(media)
    badge = get_hd_audio_badge(media)
    print(f"File:       {media.path}")
    print(
        f"Size:       {format_size_bytes(media.size_bytes)}  |  "
        f"Duration: {format_duration(media.duration)}  |  "
        f"Audio Size: {'~' if est else ''}{format_size_bytes(audio_bytes)}"
    )
    if badge:
        print(f"HD Audio:   {badge}")
    if converted_path:
        print(f"Converted:  {converted_path}")
    print(f"Tracks ({len(media.tracks)}):")
    for pos, track in enumerate(media.tracks):
        print(_format_track_line(track, pos, show_enabled=True))
    return 0


def _cmd_batches(args: argparse.Namespace) -> int:
    log = _get_logger(args)
    target = os.path.abspath(args.path)
    items = scan_media_path(
        target, recursive=False, force=args.force, on_event=log.handle_scan_event
    )
    probed = [m for m in items if not m.probe_error]
    groups = BatchDetector.detect_groups(probed)

    if _wants_json(args):
        _emit_json(
            {
                "path": target,
                "group_count": len(groups),
                "groups": [
                    {
                        "name": g.name,
                        "count": g.count,
                        "fingerprint": g.fingerprint,
                        "display_fingerprint": g.display_fingerprint,
                        "files": [f.path for f in g.files],
                    }
                    for g in groups
                ],
            }
        )
        return 0

    if not groups:
        print(f"No batch groups detected in {target}.")
        return 0

    for g in groups:
        print(f"{g.name} ({g.count} files) {g.display_fingerprint}")
        print(f"  fingerprint: {g.fingerprint}")
        for f in g.files:
            print(f"  - {f.filename}")
    return 0


def _cmd_donor(args: argparse.Namespace) -> int:
    file_path = os.path.abspath(args.file)
    if not os.path.isfile(file_path):
        print(f"Error: File '{file_path}' not found.", file=sys.stderr)
        return 1
    search_dir = os.path.abspath(args.search_path or os.path.dirname(file_path))
    if not os.path.isdir(search_dir):
        print(f"Error: Search directory '{search_dir}' not found.", file=sys.stderr)
        return 1

    log = _get_logger(args)
    target_media = MediaProbe.probe_cached(file_path, force=args.force)
    candidates = find_donor_candidates(
        target_media,
        search_dir,
        recursive=args.recursive,
        analyze=args.analyze,
        ref_track=args.ref_track,
        force=args.force,
        on_event=log.handle_scan_event,
    )

    if _wants_json(args):
        _emit_json(
            {
                "target": file_path,
                "search_path": search_dir,
                "analyzed": args.analyze,
                "count": len(candidates),
                "candidates": candidates,
            }
        )
        return 0

    if not candidates:
        print("No duration-matched donor candidates found (±1.5% tolerance).")
        return 0

    for entry in candidates:
        sync_info = ""
        if entry["confidence"] is not None:
            conf_pct = int(entry["confidence"] * 100)
            sync_info = f"  offset={entry['offset_seconds']:+.3f}s  conf={conf_pct}%"
        print(
            f"  [{entry['duration_match_pct']:5.1f}%] {entry['audio_tracks']}a{sync_info}  {entry['path']}"
        )
    return 0


def _resolve_remux_inputs(raw_paths: list[str], batch: bool) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        abs_path = os.path.abspath(raw)
        if os.path.isfile(abs_path):
            if abs_path not in seen:
                files.append(abs_path)
                seen.add(abs_path)
        elif os.path.isdir(abs_path):
            if not batch:
                raise ValueError(
                    f"'{abs_path}' is a directory. Pass --batch to process all files in a directory."
                )
            scanned = scan_media_path(abs_path, recursive=False)
            for m in scanned:
                if not m.probe_error and m.path not in seen:
                    files.append(m.path)
                    seen.add(m.path)
        else:
            raise FileNotFoundError(f"Path not found: {abs_path}")
    if not files:
        raise ValueError("No valid media files found to remux.")
    return files


def _cmd_remux(args: argparse.Namespace) -> int:
    files = _resolve_remux_inputs(args.files, batch=args.batch)
    if args.dry_run and args.enqueue:
        raise ValueError("--dry-run cannot be combined with --enqueue.")
    if getattr(args, "overwrite_existing", False) and args.enqueue:
        raise ValueError(
            "--overwrite-existing cannot be combined with --enqueue; "
            "delete the existing output first or remux synchronously."
        )
    if args.output is not None:
        if not args.output.strip():
            raise ValueError("--output path cannot be empty.")
        if len(files) > 1:
            raise ValueError("--output can only be used when remuxing a single file.")
    if args.donor and len(files) > 1 and args.batch:
        raise ValueError(
            "--donor cannot be combined with multi-file --batch (align and remux each file separately)."
        )
    if args.donor and len(files) > 1 and not args.batch:
        raise ValueError("--donor can only be used for a single file or with --batch.")

    output_mode = OutputMode(args.mode)
    if args.output is not None and output_mode == OutputMode.OVERWRITE:
        raise ValueError("--output cannot be combined with --mode overwrite.")
    cfg = _build_remux_config(args)
    keep = _parse_csv(args.keep)
    drop = _parse_csv(args.drop)
    order = _parse_csv(args.order)
    set_lang = _parse_kv_list(args.set_lang, "--set-lang")
    set_title = _parse_kv_list(args.set_title, "--set-title")
    donor_track_ids = _parse_int_csv(args.donor_tracks)

    # Probe and prepare media files
    template_media: Optional[MediaFile] = None
    prepared: list[MediaFile] = []

    if args.batch and len(files) > 1:
        template_media = MediaProbe.probe_cached(files[0], force=args.force)
        template_fp = BatchDetector.get_fingerprint(template_media)
        if args.include_external:
            template_media.tracks.extend(
                discover_external_tracks(files[0], template_media, force=args.force)
            )
        apply_track_edits(
            template_media,
            keep=keep,
            drop=drop,
            strict_keep=args.strict_keep,
            order=order,
            set_lang=set_lang,
            set_title=set_title,
            config=cfg,
            enable_external=args.enable_external,
        )
        prepared.append(template_media)
        for path in files[1:]:
            target = MediaProbe.probe_cached(path, force=args.force)
            target_fp = BatchDetector.get_fingerprint(target)
            if target_fp != template_fp:
                raise ValueError(
                    f"Batch fingerprint mismatch: '{files[0]}' ({template_fp}) vs "
                    f"'{path}' ({target_fp})."
                )
            if args.include_external:
                target.tracks.extend(discover_external_tracks(path, target, force=args.force))
            BatchDetector.apply_template(
                template_media,
                target,
                copy_titles=bool(set_title),
                copy_external=False,
            )
            if args.enable_external:
                for track in target.tracks:
                    if track.source_path is not None:
                        track.enabled = True
            prepared.append(target)
    else:
        for path in files:
            media = MediaProbe.probe_cached(path, force=args.force)
            if args.include_external:
                media.tracks.extend(discover_external_tracks(path, media, force=args.force))
            protected_ids = set()
            if args.donor:
                imported, _, _ = import_donor_tracks(
                    media,
                    args.donor,
                    donor_tracks=donor_track_ids,
                    ref_track=args.donor_ref_track,
                    offset_seconds=args.donor_offset,
                    language=args.donor_lang,
                    force=args.force,
                )
                protected_ids = {id(t) for t in imported}
            apply_track_edits(
                media,
                keep=keep,
                drop=drop,
                strict_keep=args.strict_keep,
                order=order,
                set_lang=set_lang,
                set_title=set_title,
                config=cfg,
                enable_external=args.enable_external,
                protected_track_ids=protected_ids,
            )
            prepared.append(media)

    results: list[dict[str, Any]] = []
    batch_dir = os.path.dirname(os.path.abspath(files[0]))
    is_batch_multi = bool(args.batch and len(prepared) > 1)
    enqueue_cwd = os.getcwd()
    as_json = _wants_json(args)
    failed = False

    planned_outputs: list[tuple[MediaFile, str]] = []
    seen_outputs: dict[str, str] = {}
    for media in prepared:
        if not any(t.enabled for t in media.tracks):
            raise ValueError(f"No tracks remain enabled for '{media.path}'.")

        if args.output is not None:
            output_path = os.path.abspath(args.output)
            if os.path.isdir(output_path) and not os.path.islink(output_path):
                raise ValueError(f"Output path is a directory: '{output_path}'.")
            if os.path.realpath(output_path) == os.path.realpath(media.path):
                raise ValueError(
                    f"Output path matches input '{media.path}'; use --mode overwrite to replace in place."
                )
        elif is_batch_multi:
            output_path = resolve_batch_output_path(
                media, output_mode, batch_dir, create_dir=False
            )
        else:
            output_path = resolve_output_path(media, output_mode)

        if os.path.isdir(output_path) and not os.path.islink(output_path):
            raise ValueError(f"Output path is a directory: '{output_path}'.")
        norm_out = os.path.realpath(output_path)
        if norm_out in seen_outputs:
            raise ValueError(
                f"Output path collision: '{seen_outputs[norm_out]}' and '{media.path}' "
                f"both resolve to '{output_path}'."
            )
        seen_outputs[norm_out] = media.path
        if (
            output_mode != OutputMode.OVERWRITE
            and os.path.lexists(output_path)
            and not args.dry_run
            and not getattr(args, "overwrite_existing", False)
        ):
            raise ValueError(
                f"Output already exists: '{output_path}'. Refusing to replace it; "
                "delete it first or pass --overwrite-existing."
            )
        planned_outputs.append((media, output_path))

    if args.enqueue:
        qm = QueueManager()
        queued_outputs: dict[str, str] = {}
        for queued in qm.get_tasks():
            if queued.status not in ("pending", "running"):
                continue
            try:
                queued_media = queued.get_media_file()
                queued_mode = queued.get_output_mode()
                if queued.output_path:
                    queued_out = os.path.abspath(queued.output_path)
                elif queued.batch_dir:
                    queued_out = resolve_batch_output_path(
                        queued_media, queued_mode, queued.batch_dir, create_dir=False
                    )
                elif queued_mode == OutputMode.LOCAL and queued.local_cwd:
                    base_name = os.path.splitext(queued_media.filename)[0]
                    queued_out = os.path.join(
                        queued.local_cwd, f"converted_{base_name}.mkv"
                    )
                else:
                    queued_out = resolve_output_path(queued_media, queued_mode)
            except Exception:
                continue
            queued_outputs[os.path.realpath(queued_out)] = queued_media.path
        for media, output_path in planned_outputs:
            collision_source = queued_outputs.get(os.path.realpath(output_path))
            if collision_source is not None and os.path.realpath(
                collision_source
            ) != os.path.realpath(media.path):
                raise ValueError(
                    f"Output path collision with queued task: '{collision_source}' "
                    f"and '{media.path}' both resolve to '{output_path}'."
                )
        for media, output_path in planned_outputs:
            if qm.has_pending_task(media.path):
                results.append(
                    {
                        "source": media.path,
                        "status": "skipped",
                        "reason": "already_queued",
                    }
                )
                continue
            task = qm.add_task(
                media,
                output_mode,
                args.convert_audio,
                output_path=os.path.abspath(args.output) if args.output is not None else None,
                batch_dir=batch_dir if is_batch_multi else None,
                local_cwd=enqueue_cwd if output_mode == OutputMode.LOCAL else None,
            )
            results.append(
                {
                    "source": media.path,
                    "output": output_path,
                    "status": "queued",
                    "task_id": task.id,
                    "output_mode": output_mode.value,
                    "convert_audio": args.convert_audio,
                }
            )
        if as_json:
            _emit_json({"action": "enqueue", "tasks": results})
        else:
            for r in results:
                if r["status"] == "queued":
                    print(f"Queued {r['task_id']}: {r['source']} -> {r['output']}")
                else:
                    print(f"Skipped (already queued): {r['source']}")
        return 0

    for media, output_path in planned_outputs:
        if not args.dry_run and is_batch_multi and output_mode != OutputMode.OVERWRITE:
            os.makedirs(os.path.dirname(output_path), exist_ok=True)

        estimated_bytes = MediaConverter.estimate_output_size(media, args.convert_audio)
        cmd = MediaConverter.build_ffmpeg_command(
            media, output_path, convert_audio=args.convert_audio
        )

        entry: dict[str, Any] = {
            "source": media.path,
            "output": output_path,
            "output_mode": output_mode.value,
            "convert_audio": args.convert_audio,
            "original_size_bytes": media.size_bytes,
            "estimated_size_bytes": estimated_bytes,
            "enabled_tracks": [
                {
                    "index": t.index,
                    "codec_type": t.codec_type,
                    "codec_name": t.codec_name,
                    "language": t.language,
                    "title": t.tags.get("title"),
                    "source_path": t.source_path,
                    "offset_seconds": t.offset_seconds,
                }
                for t in media.tracks
                if t.enabled
            ],
            "command": cmd,
            "command_shell": shlex.join(cmd),
            "output_exists": bool(
                output_mode != OutputMode.OVERWRITE and os.path.lexists(output_path)
            ),
            "warnings": MediaConverter.track_warnings(media),
        }
        if entry["output_exists"] and not getattr(args, "overwrite_existing", False):
            entry["warnings"] = entry["warnings"] + [
                f"Output already exists: {output_path} "
                "(a real run would refuse without --overwrite-existing)"
            ]

        if args.dry_run:
            entry["status"] = "dry_run"
            results.append(entry)
            continue

        staging_path = resolve_staging_path(output_path)
        success, returncode, last_cmd, cancelled = MediaConverter.run_with_fallback(
            media,
            staging_path,
            convert_audio=args.convert_audio,
            on_attempt_failed=lambda label, rc, next_label: (
                None
                if as_json
                else print(
                    f"  Attempt '{label}' failed (rc={rc})"
                    + (f", retrying with {next_label}..." if next_label else ""),
                    file=sys.stderr,
                )
            ),
        )
        entry["command"] = last_cmd
        entry["command_shell"] = shlex.join(last_cmd)

        if success:
            try:
                atomic_finalize(
                    staging_path,
                    output_path,
                    output_mode,
                    allow_existing=bool(getattr(args, "overwrite_existing", False)),
                )
            except Exception as finalize_err:
                failed = True
                entry["status"] = "failed"
                entry["error"] = str(finalize_err)
                results.append(entry)
                continue
            save_command(last_cmd, media.path, output_path)
            try:
                final_size = os.path.getsize(output_path)
            except OSError:
                final_size = 0
            entry["status"] = "completed"
            entry["output_size_bytes"] = final_size
            entry["saved_bytes"] = media.size_bytes - final_size
        else:
            failed = True
            entry["status"] = "cancelled" if cancelled else "failed"
            entry["returncode"] = returncode

        results.append(entry)

    if as_json:
        _emit_json({"action": "dry_run" if args.dry_run else "remux", "results": results})
    else:
        for r in results:
            if r["status"] == "dry_run":
                print(f"[DRY RUN] {r['source']} -> {r['output']}")
                print(f"  Estimated size: {format_size_bytes(r['estimated_size_bytes'])}")
                print(f"  Enabled tracks: {len(r['enabled_tracks'])}")
                print(f"  Command: {r['command_shell']}")
                for warning in r.get("warnings", []):
                    print(f"  Warning: {warning}", file=sys.stderr)
            elif r["status"] == "completed":
                saved_mb = r["saved_bytes"] / 1024 / 1024
                print(
                    f"[OK] {r['source']} -> {r['output']} "
                    f"({format_size_bytes(r['original_size_bytes'])} -> "
                    f"{format_size_bytes(r['output_size_bytes'])}, delta {saved_mb:+.1f} MB)"
                )
            else:
                print(f"[FAILED] {r['source']} (rc={r.get('returncode')})", file=sys.stderr)

    return 1 if failed else 0


def _config_to_dict(cfg: AppConfig, path: str) -> dict[str, Any]:
    return {
        "path": path,
        "exists": os.path.exists(path),
        "keep_langs": cfg.keep_langs,
        "discard_langs": cfg.discard_langs,
        "prefer_ac3_over_hd": cfg.prefer_ac3_over_hd,
        "discard_commentaries": cfg.discard_commentaries,
        "discard_descriptions": cfg.discard_descriptions,
        "discard_sdh": cfg.discard_sdh,
        "load_error": cfg.load_error,
    }


def _cmd_profile(args: argparse.Namespace) -> int:
    action = args.profile_action
    config_path = _resolve_config_path(args.config, must_exist=action in ("show", "check"))

    if action == "show":
        cfg = AppConfig.load(config_path)
        if _wants_json(args):
            _emit_json(_config_to_dict(cfg, config_path))
        else:
            print(f"Profile: {config_path} ({'exists' if os.path.exists(config_path) else 'defaults'})")
            if cfg.load_error:
                print(f"  Load error: {cfg.load_error}")
            print(f"  keep_langs:           {cfg.keep_langs}")
            print(f"  discard_langs:        {cfg.discard_langs}")
            print(f"  prefer_ac3_over_hd:   {cfg.prefer_ac3_over_hd}")
            print(f"  discard_commentaries: {cfg.discard_commentaries}")
            print(f"  discard_descriptions: {cfg.discard_descriptions}")
            print(f"  discard_sdh:          {cfg.discard_sdh}")
        return 0

    if action == "set":
        cfg = AppConfig.load(config_path)
        if cfg.load_error:
            raise ValueError(
                f"Refusing to overwrite malformed config '{config_path}': {cfg.load_error}"
            )
        if args.keep_langs is not None:
            cfg.keep_langs = [
                normalize_language_code(x) for x in (_parse_csv(args.keep_langs) or [])
            ]
        if args.discard_langs is not None:
            cfg.discard_langs = [
                normalize_language_code(x) for x in (_parse_csv(args.discard_langs) or [])
            ]
        if args.prefer_ac3_over_hd is not None:
            cfg.prefer_ac3_over_hd = _parse_bool(args.prefer_ac3_over_hd)
        if args.discard_commentaries is not None:
            cfg.discard_commentaries = _parse_bool(args.discard_commentaries)
        if args.discard_descriptions is not None:
            cfg.discard_descriptions = _parse_bool(args.discard_descriptions)
        if args.discard_sdh is not None:
            cfg.discard_sdh = _parse_bool(args.discard_sdh)
        cfg.save(config_path)
        if _wants_json(args):
            _emit_json(_config_to_dict(cfg, config_path))
        else:
            print(f"Saved profile to {config_path}")
        return 0

    if action == "check":
        cfg = AppConfig.load(config_path)
        if cfg.load_error:
            raise ValueError(f"Failed to load config: {cfg.load_error}")
        log = _get_logger(args)
        items = scan_media_path(
            args.path,
            recursive=args.recursive,
            force=args.force,
            on_event=log.handle_scan_event,
        )
        report: list[dict[str, Any]] = []
        for media in items:
            if media.probe_error:
                continue
            changes = cfg.matches(media)
            if changes:
                states = cfg.get_target_states_by_id(media)
                report.append(
                    {
                        "path": media.path,
                        "changes": [
                            {
                                "index": t.index,
                                "codec_type": t.codec_type,
                                "codec_name": t.codec_name,
                                "language": t.display_language,
                                "title": t.tags.get("title"),
                                "from_enabled": t.enabled,
                                "to_enabled": states[id(t)],
                            }
                            for t in changes
                        ],
                    }
                )
        if _wants_json(args):
            _emit_json({"config": config_path, "matched_files": len(report), "files": report})
        elif not report:
            print("Profile matches no track changes.")
        else:
            for item in report:
                print(item["path"])
                for ch in item["changes"]:
                    arrow = "KEEP" if ch["to_enabled"] else "DROP"
                    print(
                        f"  idx:{ch['index']:<2} {arrow:<4} {ch['codec_type']:<8} "
                        f"{ch['language']} {ch['codec_name']}"
                    )
        return 0

    raise ValueError(f"Unknown profile action: {action}")


def _cmd_queue(args: argparse.Namespace) -> int:
    qm = QueueManager()
    action = args.queue_action

    if action == "list":
        tasks = qm.get_tasks(status=args.status)
        entries: list[tuple[Any, Optional[dict[str, Any]]]] = []
        for t in tasks:
            summary: Optional[dict[str, Any]] = None
            try:
                summary = summarize_remux_plan(
                    t.get_media_file(),
                    convert_audio=t.convert_audio,
                    output_mode=t.output_mode,
                )
            except Exception:
                summary = None
            entries.append((t, summary))

        if _wants_json(args):
            payload_tasks: list[dict[str, Any]] = []
            for t, summary in entries:
                item: dict[str, Any] = {
                    "id": t.id,
                    "status": t.status,
                    "path": t.media_file_dict.get("path"),
                    "output_mode": t.output_mode,
                    "convert_audio": t.convert_audio,
                    "added_at": t.added_at,
                    "error_message": t.error_message,
                }
                if summary is not None:
                    item.update(
                        {
                            "audio_action": summary["audio_action"],
                            "will_transcode": summary["will_transcode"],
                            "before_tracks": summary["before_tracks"],
                            "after_tracks": summary["after_tracks"],
                            "added_external": summary["added_external"],
                            "audio_langs": summary["audio_langs"],
                            "orig_size_bytes": summary["orig_size_bytes"],
                            "est_size_bytes": summary["est_size_bytes"],
                        }
                    )
                payload_tasks.append(item)
            _emit_json({"count": len(tasks), "tasks": payload_tasks})
            return 0
        if not tasks:
            print("Queue is empty.")
            return 0
        for t, summary in entries:
            err = f"  err={t.error_message}" if t.error_message else ""
            if summary is not None:
                parts = format_remux_summary_parts(summary, include_size=True)
                detail = " ".join(
                    seg
                    for seg in (
                        parts["tag"],
                        parts["v"],
                        parts["a"],
                        parts["langs"],
                        parts["s"],
                        parts["size"],
                    )
                    if seg
                )
            else:
                detail = f"mode={t.output_mode:<9} conv={str(t.convert_audio):<5}"
            print(f"  [{t.status:<9}] {t.id[:8]}  {detail}  {t.media_file_dict.get('path')}{err}")
        return 0

    if action == "move":
        moved = qm.move_task(args.task_id, args.direction, allow_prefix=True)
        if not moved:
            print(
                f"Error: Cannot move task '{args.task_id}' "
                "(not found, ambiguous, not pending, or already at boundary).",
                file=sys.stderr,
            )
            return 1
        if _wants_json(args):
            _emit_json({"moved": args.task_id, "direction": args.direction})
        else:
            print(f"Moved task {args.task_id} {args.direction}")
        return 0

    if action == "remove":
        removed = qm.remove_task(args.task_id, allow_prefix=True)
        if not removed:
            print(
                f"Error: Task '{args.task_id}' not found, ambiguous, or currently running.",
                file=sys.stderr,
            )
            return 1
        if _wants_json(args):
            _emit_json({"removed": args.task_id})
        else:
            print(f"Removed task {args.task_id}")
        return 0

    if action == "clear":
        qm.clear_completed()
        if _wants_json(args):
            _emit_json({"cleared": True})
        else:
            print("Cleared completed and failed tasks.")
        return 0

    if action == "retry":
        requeued = qm.retry_failed_tasks()
        if _wants_json(args):
            _emit_json({"requeued": requeued})
        else:
            print(f"Re-queued {requeued} failed task(s).")
        return 0

    if action == "run":
        worker = QueueWorker(qm)
        processed: list[dict[str, Any]] = []
        while True:
            pending_task = qm.get_next_pending()
            if pending_task is None:
                break
            worker._process_task(pending_task)
            refreshed = next((t for t in qm.get_tasks() if t.id == pending_task.id), pending_task)
            processed.append(
                {
                    "id": refreshed.id,
                    "path": refreshed.media_file_dict.get("path"),
                    "status": refreshed.status,
                    "error_message": refreshed.error_message,
                }
            )
            if args.once:
                break
        if _wants_json(args):
            _emit_json({"processed": len(processed), "tasks": processed})
        else:
            for item in processed:
                err = f" ({item['error_message']})" if item["error_message"] else ""
                print(f"  [{item['status']}] {item['id'][:8]} {item['path']}{err}")
            print(f"Processed {len(processed)} task(s).")
        return 1 if any(t["status"] == "failed" for t in processed) else 0

    raise ValueError(f"Unknown queue action: {action}")


def _cmd_cleanup(args: argparse.Namespace) -> int:
    cleanup_path = os.path.abspath(args.path)
    if not os.path.isdir(cleanup_path):
        print(f"Error: '{cleanup_path}' is not a directory.", file=sys.stderr)
        return 1
    return run_cleanup(
        cleanup_path,
        as_json=_wants_json(args),
        dry_run=bool(getattr(args, "dry_run", False)),
        assume_yes=bool(getattr(args, "yes", False)),
    )


def load_skill_markdown() -> str:
    """Load the bundled AI agent SKILL.md from package resources or source checkout."""
    try:
        return (
            resources.files("trackremux")
            .joinpath("skill")
            .joinpath("SKILL.md")
            .read_text(encoding="utf-8")
        )
    except FileNotFoundError:
        repo_skill = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "skills",
            "trackremux",
            "SKILL.md",
        )
        with open(repo_skill, "r", encoding="utf-8") as fh:
            return fh.read()


def _resolve_skill_install_path(target: Optional[str], custom_dir: Optional[str]) -> str:
    if custom_dir is not None:
        stripped = custom_dir.strip()
        if not stripped:
            raise ValueError("--dir must not be empty.")
        normalized = os.path.normpath(os.path.abspath(os.path.expanduser(stripped)))
        if os.path.basename(normalized) == SKILL_NAME:
            return os.path.join(normalized, "SKILL.md")
        return os.path.join(normalized, SKILL_NAME, "SKILL.md")

    if target in SKILL_INSTALL_TARGETS:
        return os.path.abspath(os.path.expanduser(os.path.join(*SKILL_INSTALL_TARGETS[target])))

    raise ValueError(f"Unknown skill install target: {target}")


def _cmd_skill(args: argparse.Namespace) -> int:
    content = load_skill_markdown()
    as_json = _wants_json(args)

    if args.install is None and args.dir is None:
        if as_json:
            _emit_json({"name": SKILL_NAME, "content": content})
        else:
            sys.stdout.write(content)
            if not content.endswith("\n"):
                sys.stdout.write("\n")
        return 0

    dest_path = _resolve_skill_install_path(args.install, args.dir)
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    with open(dest_path, "w", encoding="utf-8") as fh:
        fh.write(content)

    if as_json:
        _emit_json(
            {
                "name": SKILL_NAME,
                "target": args.install or "custom",
                "installed": dest_path,
            }
        )
    else:
        print(f"Installed {SKILL_NAME} skill to {dest_path}")
    return 0


def build_cli_parser(prog: str = "trackremux") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="TrackRemux CLI — non-interactive media inspection, track editing, and remuxing",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # scan
    p_scan = subparsers.add_parser("scan", help="Scan, filter, and sort media files in a folder")
    p_scan.add_argument("path", nargs="?", default=".", help="File or directory to scan")
    p_scan.add_argument("-r", "--recursive", action="store_true", help="Scan subdirectories")
    p_scan.add_argument(
        "--sort",
        choices=SORT_MODES,
        default="name",
        help="Sort key (tracks = audio track count; default: name)",
    )
    order_grp = p_scan.add_mutually_exclusive_group()
    order_grp.add_argument(
        "--order",
        choices=("asc", "desc"),
        default=None,
        help="Explicit sort direction (default: asc for name, desc for numeric keys)",
    )
    order_grp.add_argument(
        "--reverse",
        action="store_true",
        help="Reverse the default sort direction",
    )
    p_scan.add_argument(
        "--filter",
        choices=FILTER_MODES,
        default="all",
        help="Filter files: all, dts (DTS/DTS-HD), or hd (TrueHD/PCM/DTS/FLAC)",
    )
    p_scan.add_argument("--search", help="Case-insensitive substring filter on filename/path")
    p_scan.add_argument("--limit", type=int, help="Maximum number of results to output")
    p_scan.add_argument("--force", action="store_true", help="Bypass probe cache and re-probe")
    p_scan.add_argument("--tracks", action="store_true", help="Include stream details per file")
    _add_format_args(p_scan)
    p_scan.set_defaults(handler=_cmd_scan)

    # inspect
    p_insp = subparsers.add_parser("inspect", help="Inspect streams and metadata of a single file")
    p_insp.add_argument("file", help="Path to the media file")
    p_insp.add_argument(
        "--include-external",
        action="store_true",
        help="Discover matching sibling/subfolder external audio and subtitle files",
    )
    p_insp.add_argument("--force", action="store_true", help="Bypass probe cache and re-probe")
    _add_format_args(p_insp)
    p_insp.set_defaults(handler=_cmd_inspect)

    # remux
    p_rmx = subparsers.add_parser("remux", help="Edit, reorder, retag, condition, and remux files")
    p_rmx.add_argument("files", nargs="+", help="Input file(s), or directory with --batch")
    p_rmx.add_argument(
        "--keep",
        help="Comma-separated stream indices (or pos:N) to keep (video kept unless --strict-keep)",
    )
    p_rmx.add_argument("--drop", help="Comma-separated stream indices (or pos:N) to drop")
    p_rmx.add_argument(
        "--strict-keep",
        action="store_true",
        help="Do not auto-keep unlisted video tracks when using --keep",
    )
    p_rmx.add_argument(
        "--order",
        help="Comma-separated stream indices (or pos:N) specifying desired output order prefix",
    )
    p_rmx.add_argument(
        "--set-lang",
        action="append",
        metavar="INDEX=LANG",
        help="Set track language (repeatable, e.g. --set-lang 1=eng --set-lang 2=rus)",
    )
    p_rmx.add_argument(
        "--set-title",
        action="append",
        metavar="INDEX=TITLE",
        help="Set track title metadata (repeatable, e.g. --set-title 1='Director Commentary')",
    )
    p_rmx.add_argument("--keep-langs", help="Comma-separated languages to keep (overrides profile)")
    p_rmx.add_argument(
        "--discard-langs", help="Comma-separated languages to drop (overrides profile)"
    )
    p_rmx.add_argument("--discard-commentaries", action="store_true")
    p_rmx.add_argument("--discard-descriptions", action="store_true")
    p_rmx.add_argument("--discard-sdh", action="store_true")
    p_rmx.add_argument("--prefer-ac3-over-hd", action="store_true")
    p_rmx.add_argument("--apply-profile", action="store_true", help="Apply saved config.toml")
    p_rmx.add_argument("--config", help="Path to custom TOML profile file")
    p_rmx.add_argument("--include-external", action="store_true", help="Discover external tracks")
    p_rmx.add_argument(
        "--enable-external",
        action="store_true",
        help="Enable discovered external tracks (use with --include-external)",
    )
    p_rmx.add_argument("--donor", help="Donor media file to import audio track(s) from")
    p_rmx.add_argument(
        "--donor-tracks",
        help="Comma-separated donor audio stream indices to import (default: all audio)",
    )
    p_rmx.add_argument(
        "--donor-ref-track",
        type=int,
        help="Reference audio stream index in target file for donor alignment",
    )
    p_rmx.add_argument(
        "--donor-offset",
        type=float,
        help="Manual donor sync offset in seconds (skips ebur128 auto-alignment)",
    )
    p_rmx.add_argument("--donor-lang", help="Override language code for imported donor track(s)")
    p_rmx.add_argument(
        "--convert-audio",
        action="store_true",
        help="Condition HD audio (DTS/TrueHD/FLAC/PCM) to EAC3/AC3 fallback chain",
    )
    p_rmx.add_argument(
        "--mode",
        choices=("local", "remote", "overwrite"),
        default="local",
        help="Output mode (default: local)",
    )
    p_rmx.add_argument("--output", help="Explicit output path (single-file remux only)")
    p_rmx.add_argument(
        "--batch",
        action="store_true",
        help="Apply first file's edits as a batch template across all inputs",
    )
    p_rmx.add_argument(
        "--dry-run",
        action="store_true",
        help="Show ffmpeg command(s) and size estimate without modifying files",
    )
    p_rmx.add_argument(
        "--enqueue",
        action="store_true",
        help="Add job(s) to persistent queue instead of running synchronously",
    )
    p_rmx.add_argument(
        "--overwrite-existing",
        action="store_true",
        help=(
            "Allow replacing an existing output file in local/remote/--output "
            "mode (displaced file is kept in .trackremux_trash). Without this, "
            "an existing output is refused. Not valid with --enqueue."
        ),
    )
    p_rmx.add_argument("--force", action="store_true", help="Bypass probe cache and re-probe")
    _add_format_args(p_rmx)
    p_rmx.set_defaults(handler=_cmd_remux)

    # batches
    p_batch = subparsers.add_parser("batches", help="Detect TV/collection batch groups")
    p_batch.add_argument("path", nargs="?", default=".", help="Directory to scan")
    p_batch.add_argument("--force", action="store_true", help="Bypass probe cache")
    _add_format_args(p_batch)
    p_batch.set_defaults(handler=_cmd_batches)

    # donor
    p_donor = subparsers.add_parser("donor", help="Find and align duration-matched donor files")
    p_donor.add_argument("file", help="Target media file")
    p_donor.add_argument("search_path", nargs="?", help="Directory to search (default: target dir)")
    p_donor.add_argument("-r", "--recursive", action="store_true", help="Search recursively")
    p_donor.add_argument(
        "--analyze",
        action="store_true",
        help="Run ebur128 loudness alignment across all matching candidates",
    )
    p_donor.add_argument("--ref-track", type=int, help="Target audio stream index for alignment")
    p_donor.add_argument("--force", action="store_true", help="Bypass probe cache")
    _add_format_args(p_donor)
    p_donor.set_defaults(handler=_cmd_donor)

    # profile
    p_prof = subparsers.add_parser("profile", help="Manage language/rule config profiles")
    prof_sub = p_prof.add_subparsers(dest="profile_action", required=True)

    p_pshow = prof_sub.add_parser("show", help="Show current profile settings")
    p_pshow.add_argument("--config", help="Path to TOML profile file")
    _add_format_args(p_pshow)

    p_pset = prof_sub.add_parser("set", help="Update profile settings")
    p_pset.add_argument("--config", help="Path to TOML profile file")
    p_pset.add_argument("--keep-langs", help="Comma-separated languages to keep (empty clears)")
    p_pset.add_argument("--discard-langs", help="Comma-separated languages to drop (empty clears)")
    p_pset.add_argument("--prefer-ac3-over-hd", metavar="BOOL")
    p_pset.add_argument("--discard-commentaries", metavar="BOOL")
    p_pset.add_argument("--discard-descriptions", metavar="BOOL")
    p_pset.add_argument("--discard-sdh", metavar="BOOL")
    _add_format_args(p_pset)

    p_pchk = prof_sub.add_parser("check", help="Preview tracks the profile would change")
    p_pchk.add_argument("path", nargs="?", default=".", help="File or directory to check")
    p_pchk.add_argument("--config", help="Path to TOML profile file")
    p_pchk.add_argument("-r", "--recursive", action="store_true")
    p_pchk.add_argument("--force", action="store_true")
    _add_format_args(p_pchk)
    p_prof.set_defaults(handler=_cmd_profile)

    # queue
    p_queue = subparsers.add_parser("queue", help="Manage and execute persistent remux queue")
    q_sub = p_queue.add_subparsers(dest="queue_action", required=True)

    p_qlist = q_sub.add_parser("list", help="List queued jobs")
    p_qlist.add_argument("--status", choices=("pending", "running", "completed", "failed"))
    _add_format_args(p_qlist)

    p_qrun = q_sub.add_parser("run", help="Run pending queued jobs synchronously")
    p_qrun.add_argument("--once", action="store_true", help="Process only one pending job")
    _add_format_args(p_qrun)

    p_qmove = q_sub.add_parser("move", help="Reorder a pending task in the queue")
    p_qmove.add_argument("task_id", help="Task ID (or unique prefix) to move")
    p_qmove.add_argument(
        "direction",
        choices=("up", "down", "top", "bottom"),
        help="Target position relative to other pending tasks",
    )
    _add_format_args(p_qmove)

    p_qrem = q_sub.add_parser("remove", help="Remove a task by ID")
    p_qrem.add_argument("task_id", help="Task ID to remove")
    _add_format_args(p_qrem)

    p_qclr = q_sub.add_parser("clear", help="Clear completed and failed tasks")
    _add_format_args(p_qclr)

    p_qret = q_sub.add_parser("retry", help="Re-queue all failed tasks as pending")
    _add_format_args(p_qret)
    p_queue.set_defaults(handler=_cmd_queue)

    # cleanup
    p_cln = subparsers.add_parser(
        "cleanup",
        help="Remove leftover .trackremux_trash and .trackremux_staging directories",
    )
    p_cln.add_argument("path", nargs="?", default=".", help="Root directory to clean")
    p_cln.add_argument(
        "--dry-run",
        action="store_true",
        help="List directories that would be removed without deleting anything",
    )
    p_cln.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Delete without confirmation (required for non-interactive/JSON runs)",
    )
    _add_format_args(p_cln)
    p_cln.set_defaults(handler=_cmd_cleanup)

    # skill
    p_skill = subparsers.add_parser(
        "skill",
        help="Print or install the bundled AI agent SKILL.md",
    )
    skill_grp = p_skill.add_mutually_exclusive_group()
    skill_grp.add_argument(
        "--install",
        choices=tuple(SKILL_INSTALL_TARGETS.keys()),
        default=None,
        help="Install SKILL.md into an agent skills directory",
    )
    skill_grp.add_argument(
        "--dir",
        default=None,
        help="Install SKILL.md to DIR/trackremux/SKILL.md (or DIR/SKILL.md if basename is trackremux)",
    )
    _add_format_args(p_skill)
    p_skill.set_defaults(handler=_cmd_skill)

    return parser


def run_cli(
    argv: Sequence[str],
    prog: str = "trackremux",
    *,
    verbose: bool = False,
    debug: bool = False,
) -> int:
    """Execute a CLI subcommand invocation and return its exit code."""
    parser = build_cli_parser(prog=prog)
    args = parser.parse_args(list(argv))
    eff_verbose = bool(verbose or getattr(args, "verbose", False))
    eff_debug = bool(debug or getattr(args, "debug", False))
    log = _CliLogger(verbose=eff_verbose, debug=eff_debug)
    args._logger = log
    log.debug(f"Dispatching CLI command: {list(argv)}")
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        if eff_debug:
            raise
        print("\nCancelled (interrupted).", file=sys.stderr, flush=True)
        return 130
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        if eff_debug:
            raise
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            close_default_probe_cache()
        except Exception:
            pass
