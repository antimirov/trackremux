"""
Headless library helpers shared by the CLI and future TUI refactors.

Contains zero curses/UI imports so scripts and AI agents can scan, filter,
sort, inspect, discover external tracks, and apply edits in non-interactive
environments.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Callable, Optional

from .cache import ProbeCache, get_probe_cache
from .config import AppConfig
from .converter import MediaConverter
from .donor import DonorAligner, DonorCache
from .languages import LANGUAGE_MAP
from .models import MediaFile, Track
from .probe import MediaProbe

ProgressCallback = Callable[[str, dict[str, Any]], None]

VIDEO_EXTENSIONS = (".mkv", ".mp4", ".avi", ".mov", ".m4v")
AUDIO_EXTENSIONS = (".ac3", ".mka", ".dts", ".eac3", ".wav", ".flac", ".mp3", ".aac")
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".sub", ".txt", ".vtt")

DTS_FILTER_CODECS = frozenset({"dts", "dts-hd"})
HD_AUDIO_FILTER_CODECS = frozenset(MediaConverter.HD_CODECS)

SORT_MODES = ("name", "size", "tracks", "all_tracks", "audio_size", "duration")
FILTER_MODES = ("all", "dts", "hd")

_ISO_LANG_RE = re.compile(r"^[a-z]{3}$")


def format_duration(seconds: float) -> str:
    """Format seconds into a human-readable duration (e.g., 3h 48m 06s)."""
    if seconds < 60:
        return f"{seconds:.2f}s"

    hours = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)

    if hours > 0:
        return f"{hours}h {mins}m {secs}s"
    return f"{mins}m {secs}s"


def format_size_bytes(size_bytes: float, precision: int = 1) -> str:
    """Format a byte count into KB/MB/GB."""
    size_mb = size_bytes / 1024 / 1024
    if size_mb >= 1024:
        return f"{size_mb / 1024:.{precision}f} GB"
    return f"{size_mb:.{precision}f} MB"


def normalize_language_code(raw: str) -> str:
    """Normalize a language name/alias/code to a 3-letter ISO 639-2/B code."""
    cleaned = raw.strip().lower()
    if not cleaned:
        raise ValueError("Language code cannot be empty.")
    mapped = LANGUAGE_MAP.get(cleaned)
    if mapped:
        return mapped
    if _ISO_LANG_RE.match(cleaned):
        return cleaned
    raise ValueError(
        f"Invalid language '{raw}'. Use a 3-letter code (e.g. eng, rus, nld) "
        "or known language alias."
    )


def guess_language_from_path(rel_path: str) -> Optional[str]:
    """Guess a 3-letter language code from filename tokens first, then parent dirs."""
    normalized = rel_path.lower().replace("\\", "/")
    segments = [s for s in normalized.split("/") if s]
    for segment in reversed(segments):
        parts = [p for p in re.sub(r"[\s_\-\[\]\(\)]+", ".", segment).split(".") if p]
        for token in reversed(parts):
            code = LANGUAGE_MAP.get(token)
            if code and code != "und":
                return code
    return None


def compute_audio_size_bytes(media: MediaFile) -> tuple[float, bool]:
    """Return (estimated_total_audio_bytes, any_bitrate_estimated)."""
    total = 0.0
    any_estimated = False
    for track in media.tracks:
        if track.codec_type == "audio" and track.bit_rate:
            total += (track.bit_rate * media.duration) / 8.0
            if track.bit_rate_is_estimated:
                any_estimated = True
    return total, any_estimated


def get_hd_audio_badge(media: MediaFile) -> Optional[str]:
    """Return the highest-priority HD audio badge ('THD', 'PCM', 'DTS', 'FLAC') or None."""
    badge: Optional[str] = None
    for track in media.tracks:
        if track.codec_type != "audio":
            continue
        c_name = track.codec_name.lower()
        if c_name == "truehd":
            return "THD"
        if c_name in ("pcm_bluray", "pcm_s16le", "pcm_s24le", "pcm_s32le"):
            badge = "PCM"
        elif c_name in DTS_FILTER_CODECS:
            if badge != "PCM":
                badge = "DTS"
        elif c_name == "flac" and badge not in ("PCM", "DTS"):
            badge = "FLAC"
    return badge


def has_dts_audio(media: MediaFile) -> bool:
    """True when the file contains at least one DTS or DTS-HD audio track."""
    return any(
        t.codec_type == "audio" and t.codec_name.lower() in DTS_FILTER_CODECS
        for t in media.tracks
    )


def has_hd_audio(media: MediaFile) -> bool:
    """True when the file contains any HD/lossless audio codec transcodable by TrackRemux."""
    return any(
        t.codec_type == "audio" and t.codec_name.lower() in HD_AUDIO_FILTER_CODECS
        for t in media.tracks
    )


def find_converted_output(file_path: str, cwd: Optional[str] = None) -> Optional[str]:
    """Locate an existing converted output counterpart for file_path, if any."""
    abs_path = os.path.abspath(file_path)
    directory = os.path.dirname(abs_path)
    filename = os.path.basename(abs_path)
    base_name = os.path.splitext(filename)[0]
    dir_name = os.path.basename(os.path.normpath(directory))
    active_cwd = os.getcwd() if cwd is None else os.path.abspath(cwd)

    candidates = [
        os.path.join(active_cwd, f"converted_{base_name}.mkv"),
        os.path.join(directory, f"converted_{base_name}.mkv"),
        os.path.join(active_cwd, f"converted_{filename}"),
        os.path.join(directory, f"converted_{filename}"),
        os.path.join(active_cwd, f"converted_{dir_name}", f"{base_name}.mkv"),
        os.path.join(
            os.path.dirname(os.path.normpath(directory)),
            f"converted_{dir_name}",
            f"{base_name}.mkv",
        ),
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return None


def find_converted_outputs(
    file_paths: list[str], cwd: Optional[str] = None
) -> dict[str, Optional[str]]:
    """
    Bulk-locate existing converted output counterparts using directory listings
    (up to 4 listdir calls per unique directory instead of 4 stats per file).
    """
    if not file_paths:
        return {}

    active_cwd = os.getcwd() if cwd is None else os.path.abspath(cwd)

    def _safe_listdir(dir_path: str) -> set[str]:
        try:
            return set(os.listdir(dir_path))
        except OSError:
            return set()

    cwd_entries = {e for e in _safe_listdir(active_cwd) if e.startswith("converted_")}
    dir_entries_cache: dict[str, set[str]] = {}

    def _cached_listdir(dir_path: str) -> set[str]:
        cached = dir_entries_cache.get(dir_path)
        if cached is None:
            cached = _safe_listdir(dir_path)
            dir_entries_cache[dir_path] = cached
        return cached

    results: dict[str, Optional[str]] = {}
    for file_path in file_paths:
        abs_path = os.path.abspath(file_path)
        directory = os.path.dirname(abs_path)
        filename = os.path.basename(abs_path)
        base_name = os.path.splitext(filename)[0]
        dir_name = os.path.basename(os.path.normpath(directory))

        conv_mkv_name = f"converted_{base_name}.mkv"
        conv_name = f"converted_{filename}"
        batch_name = f"{base_name}.mkv"
        batch_cwd_dir = os.path.join(active_cwd, f"converted_{dir_name}")
        batch_remote_dir = os.path.join(
            os.path.dirname(os.path.normpath(directory)),
            f"converted_{dir_name}",
        )

        output_path: Optional[str] = None
        if conv_mkv_name in cwd_entries:
            output_path = os.path.join(active_cwd, conv_mkv_name)
        elif conv_mkv_name in _cached_listdir(directory):
            output_path = os.path.join(directory, conv_mkv_name)
        elif conv_name in cwd_entries:
            output_path = os.path.join(active_cwd, conv_name)
        elif conv_name in _cached_listdir(directory):
            output_path = os.path.join(directory, conv_name)
        elif batch_name in _cached_listdir(batch_cwd_dir):
            output_path = os.path.join(batch_cwd_dir, batch_name)
        elif batch_name in _cached_listdir(batch_remote_dir):
            output_path = os.path.join(batch_remote_dir, batch_name)

        results[file_path] = output_path
    return results


def scan_directory_entries(
    dir_path: str,
    *,
    on_event: Optional[ProgressCallback] = None,
) -> tuple[list[str], list[str], dict[str, tuple[int, int]], set[str]]:
    """List child directories, media files, stat tuples, and converted_* files."""
    dirs: list[str] = []
    files: list[str] = []
    file_stats: dict[str, tuple[int, int]] = {}
    local_converted: set[str] = set()

    if on_event:
        on_event("scandir_start", {"dir_path": dir_path})
    t0 = time.monotonic()

    with os.scandir(dir_path) as it:
        for entry in it:
            if entry.name.startswith(".") or entry.name.startswith("temp_"):
                continue
            if entry.is_dir():
                if not entry.name.startswith("converted_"):
                    dirs.append(entry.name)
            elif entry.is_file():
                if entry.name.startswith("converted_"):
                    local_converted.add(entry.name)
                elif entry.name.lower().endswith(VIDEO_EXTENSIONS):
                    files.append(entry.name)
                    try:
                        st_t0 = time.monotonic()
                        st = entry.stat(follow_symlinks=True)
                        file_stats[entry.name] = (st.st_size, st.st_mtime_ns)
                        if on_event:
                            on_event(
                                "stat_done",
                                {
                                    "path": entry.path,
                                    "size_bytes": st.st_size,
                                    "elapsed_ms": round((time.monotonic() - st_t0) * 1000, 1),
                                },
                            )
                    except OSError as exc:
                        if on_event:
                            on_event(
                                "stat_error",
                                {"path": entry.path, "error": str(exc)},
                            )

    if on_event:
        on_event(
            "scandir_done",
            {
                "dir_path": dir_path,
                "dirs": len(dirs),
                "files": len(files),
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            },
        )
    return sorted(dirs), sorted(files), file_stats, local_converted


def _probe_directory_once(
    dir_path: str,
    *,
    force: bool = False,
    cache: Optional[ProbeCache] = None,
    on_event: Optional[ProgressCallback] = None,
) -> tuple[list[str], list[MediaFile]]:
    """Scan a single directory using bulk cache lookup and probe uncached files."""
    probe_cache = cache or get_probe_cache()
    dirs, files, file_stats, _ = scan_directory_entries(dir_path, on_event=on_event)

    cache_hits: dict[str, MediaFile] = {}
    if not force:
        c_t0 = time.monotonic()
        cache_hits = probe_cache.get_many(dir_path, file_stats)
        if on_event:
            on_event(
                "cache_lookup_done",
                {
                    "dir_path": dir_path,
                    "hits": len(cache_hits),
                    "misses": len(files) - len(cache_hits),
                    "cache_db": probe_cache.db_path,
                    "elapsed_ms": round((time.monotonic() - c_t0) * 1000, 1),
                },
            )

    uncached_total = sum(1 for fname in files if fname not in cache_hits)
    uncached_idx = 0

    results: list[MediaFile] = []
    for fname in files:
        full_path = os.path.join(dir_path, fname)
        if fname in cache_hits:
            results.append(cache_hits[fname])
            continue
        uncached_idx += 1
        if on_event:
            on_event(
                "probe_start",
                {"path": full_path, "index": uncached_idx, "total": uncached_total},
            )
        p_t0 = time.monotonic()
        try:
            media = MediaProbe.probe_cached(full_path, force=force, cache=probe_cache)
        except Exception as exc:
            size_bytes = file_stats[fname][0] if fname in file_stats else 0
            err_msg = str(exc).strip() or type(exc).__name__
            media = MediaFile(
                path=full_path,
                filename=fname,
                size_bytes=size_bytes,
                probe_error=err_msg,
            )
        if on_event:
            on_event(
                "probe_done",
                {
                    "path": full_path,
                    "index": uncached_idx,
                    "total": uncached_total,
                    "elapsed_ms": round((time.monotonic() - p_t0) * 1000, 1),
                    "error": media.probe_error,
                    "tracks": len(media.tracks),
                },
            )
        results.append(media)
    return dirs, results


def scan_media_path(
    target_path: str,
    *,
    recursive: bool = False,
    force: bool = False,
    cache: Optional[ProbeCache] = None,
    on_event: Optional[ProgressCallback] = None,
) -> list[MediaFile]:
    """Scan a file or directory (optionally recursively), surfacing probe errors."""
    abs_path = os.path.abspath(target_path)
    probe_cache = cache or get_probe_cache()

    if os.path.isfile(abs_path):
        if on_event:
            on_event("probe_start", {"path": abs_path, "index": 1, "total": 1})
        p_t0 = time.monotonic()
        try:
            media = MediaProbe.probe_cached(abs_path, force=force, cache=probe_cache)
        except Exception as exc:
            try:
                size_bytes = os.path.getsize(abs_path)
            except OSError:
                size_bytes = 0
            err_msg = str(exc).strip() or type(exc).__name__
            media = MediaFile(
                path=abs_path,
                filename=os.path.basename(abs_path),
                size_bytes=size_bytes,
                probe_error=err_msg,
            )
        if on_event:
            on_event(
                "probe_done",
                {
                    "path": abs_path,
                    "index": 1,
                    "total": 1,
                    "elapsed_ms": round((time.monotonic() - p_t0) * 1000, 1),
                    "error": media.probe_error,
                    "tracks": len(media.tracks),
                },
            )
        return [media]

    if not os.path.isdir(abs_path):
        raise FileNotFoundError(f"Path not found: {abs_path}")

    items: list[MediaFile] = []
    pending_dirs = [abs_path]
    root_real = os.path.realpath(abs_path)
    visited_dirs: set[tuple[int, int]] = set()
    while pending_dirs:
        current = pending_dirs.pop(0)
        try:
            st_dir = os.stat(current)
            dir_key = (st_dir.st_dev, st_dir.st_ino)
        except OSError as exc:
            if on_event:
                on_event("scandir_error", {"dir_path": current, "error": str(exc)})
            continue
        if dir_key in visited_dirs:
            continue
        visited_dirs.add(dir_key)
        try:
            child_dirs, dir_media = _probe_directory_once(
                current, force=force, cache=probe_cache, on_event=on_event
            )
        except OSError as exc:
            if on_event:
                on_event("scandir_error", {"dir_path": current, "error": str(exc)})
            continue
        items.extend(dir_media)
        if recursive:
            child_paths = []
            for d in child_dirs:
                child = os.path.join(current, d)
                # A symlinked directory must not pull the scan outside the
                # tree the user asked to scan. (Symlinked *files* inside
                # the tree are kept: media libraries commonly use them.)
                if os.path.islink(child):
                    child_real = os.path.realpath(child)
                    try:
                        inside = os.path.commonpath([child_real, root_real]) == root_real
                    except ValueError:
                        inside = False
                    if not inside:
                        if on_event:
                            on_event(
                                "scandir_skip_symlink",
                                {"dir_path": child, "target": child_real},
                            )
                        continue
                child_paths.append(child)
            pending_dirs = child_paths + pending_dirs
    return items


def filter_and_sort_media(
    items: list[MediaFile],
    *,
    sort_by: str = "name",
    order: Optional[str] = None,
    reverse: bool = False,
    filter_mode: str = "all",
    query: str = "",
    base_dir: Optional[str] = None,
    limit: Optional[int] = None,
) -> list[MediaFile]:
    """Filter, search, sort, and optionally limit a list of MediaFile objects."""
    if sort_by not in SORT_MODES:
        raise ValueError(f"Unsupported sort mode '{sort_by}'. Expected one of: {', '.join(SORT_MODES)}.")
    if filter_mode not in FILTER_MODES:
        raise ValueError(
            f"Unsupported filter mode '{filter_mode}'. Expected one of: {', '.join(FILTER_MODES)}."
        )
    if order is not None and order not in ("asc", "desc"):
        raise ValueError("Sort order must be 'asc' or 'desc'.")

    filtered = list(items)

    if filter_mode == "dts":
        filtered = [m for m in filtered if not m.probe_error and has_dts_audio(m)]
    elif filter_mode == "hd":
        filtered = [m for m in filtered if not m.probe_error and has_hd_audio(m)]

    if query:
        q = query.lower()

        def _matches_query(m: MediaFile) -> bool:
            if q in m.filename.lower():
                return True
            if base_dir:
                try:
                    return q in os.path.relpath(m.path, base_dir).lower()
                except ValueError:
                    pass
            return q in m.path.lower()

        filtered = [m for m in filtered if _matches_query(m)]

    if order is not None:
        desc = order == "desc"
    else:
        desc = sort_by != "name"
    if reverse:
        desc = not desc

    if sort_by == "name":
        def _name_key(m: MediaFile) -> str:
            if base_dir:
                try:
                    return os.path.relpath(m.path, base_dir).lower()
                except ValueError:
                    pass
            return m.filename.lower()

        filtered.sort(key=_name_key, reverse=desc)
    elif sort_by == "size":
        filtered.sort(key=lambda m: m.size_bytes, reverse=desc)
    elif sort_by == "tracks":
        filtered.sort(key=lambda m: len(m.audio_tracks), reverse=desc)
    elif sort_by == "all_tracks":
        filtered.sort(key=lambda m: len(m.tracks), reverse=desc)
    elif sort_by == "audio_size":
        filtered.sort(key=lambda m: compute_audio_size_bytes(m)[0], reverse=desc)
    elif sort_by == "duration":
        filtered.sort(key=lambda m: m.duration, reverse=desc)

    if limit is not None and limit >= 0:
        filtered = filtered[:limit]
    return filtered


_EPISODE_PATTERNS = [
    re.compile(r"(?<![a-z0-9])s(\d{1,2})e(\d{1,3})(?![0-9])", re.IGNORECASE),
    re.compile(r"(?<![0-9])(\d{1,2})x(\d{2})(?![0-9])"),
    re.compile(r"(?<![a-z0-9])ep?(\d{1,3})(?![0-9])", re.IGNORECASE),
]


def episode_marker(name: str) -> Optional[tuple[Optional[int], int]]:
    """Extract (season, episode) from a filename stem, or None.

    Season is None for season-less markers (``Ep03``). Bare numbers are
    deliberately not markers: years and resolutions must not match.
    """
    stem = os.path.splitext(os.path.basename(name))[0]
    for pat_idx, pat in enumerate(_EPISODE_PATTERNS):
        m = pat.search(stem)
        if m:
            if pat_idx <= 1:
                return int(m.group(1)), int(m.group(2))
            return None, int(m.group(1))
    return None


def external_matches_media(media_filename: str, external_filename: str) -> bool:
    """True when an external audio/subtitle file belongs to this media file.

    Episode files require the same episode marker on the external file:
    a generic ``Show.srt`` (no marker) must not attach to every episode,
    and ``Show S01E01.srt`` must not attach to S01E02. Movies (no marker
    on the media file) keep the mutual-prefix rule, but an external file
    carrying an episode marker never matches a marker-less media file.
    """
    base = os.path.splitext(os.path.basename(media_filename))[0].lower()
    fname_lower = os.path.basename(external_filename).lower()
    stem_lower = os.path.splitext(fname_lower)[0]

    media_marker = episode_marker(base)
    ext_marker = episode_marker(stem_lower)
    if media_marker is not None or ext_marker is not None:
        if media_marker is None or ext_marker is None:
            return False
        media_season, media_ep = media_marker
        ext_season, ext_ep = ext_marker
        if media_ep != ext_ep:
            return False
        if media_season is not None and ext_season is not None and media_season != ext_season:
            return False

    # Mutual prefix: Movie.en.srt ~ Movie.mkv; Movie.srt ~ Movie[tag].mkv
    if fname_lower.startswith(base):
        rest = fname_lower[len(base):]
        if not rest or rest[0] in (".", "_", "-", " ", "[", "("):
            return True
    if len(stem_lower) >= 3 and base.startswith(stem_lower):
        rest = base[len(stem_lower):]
        if not rest or rest[0] in (".", "_", "-", " ", "[", "("):
            return True
    # Same episode marker but different series prefix style, e.g.
    # "Show.S01E01.mkv" vs "Show S01E01.ukr.srt": compare the part before
    # the marker, normalized.
    if media_marker is not None and ext_marker is not None:
        def _series_prefix(stem: str) -> str:
            for pat in _EPISODE_PATTERNS:
                m = pat.search(stem)
                if m:
                    return re.sub(r"[^a-z0-9]+", "", stem[: m.start()].lower())
            return re.sub(r"[^a-z0-9]+", "", stem.lower())

        media_prefix = _series_prefix(base)
        ext_prefix = _series_prefix(stem_lower)
        if media_prefix and media_prefix == ext_prefix:
            return True
    return False


def discover_external_tracks(
    file_path: str,
    media_file: MediaFile,
    *,
    max_depth: int = 2,
    force: bool = False,
    cache: Optional[ProbeCache] = None,
) -> list[Track]:
    """Discover sibling/subfolder external audio and subtitle tracks for file_path."""
    abs_file = os.path.abspath(file_path)
    directory = os.path.dirname(abs_file)
    probe_cache = cache or get_probe_cache()

    scanned_files: list[str] = []
    root_depth = directory.rstrip(os.sep).count(os.sep)

    try:
        for root, dirs, files in os.walk(directory):
            current_depth = root.rstrip(os.sep).count(os.sep)
            if current_depth - root_depth > max_depth:
                dirs[:] = []
                continue
            for fname in files:
                full = os.path.join(root, fname)
                if full == abs_file:
                    continue
                if fname.startswith(("converted_", "temp_")):
                    continue
                scanned_files.append(full)
    except OSError:
        return []

    discovered: list[Track] = []

    for full in sorted(scanned_files):
        fname = os.path.basename(full)
        fname_lower = fname.lower()
        is_audio = fname_lower.endswith(AUDIO_EXTENSIONS)
        is_sub = fname_lower.endswith(SUBTITLE_EXTENSIONS)
        if not (is_audio or is_sub):
            continue

        if not external_matches_media(media_file.filename, fname):
            continue

        try:
            ext_media = MediaProbe.probe_cached(full, force=force, cache=probe_cache)
        except Exception:
            continue

        rel_path = os.path.relpath(full, directory)
        guessed_lang = guess_language_from_path(rel_path)

        next_tr_id = max(
            (t.trackremux_id if t.trackremux_id is not None else t.index for t in media_file.tracks),
            default=-1,
        ) + 1
        for track in ext_media.tracks:
            if (is_audio and track.codec_type == "audio") or (
                is_sub and track.codec_type == "subtitle"
            ):
                track.source_path = full
                track.enabled = False
                track.trackremux_id = next_tr_id + len(discovered)
                # Preserve embedded language tags; only infer when missing or 'und'
                if guessed_lang and (not track.language or track.language.lower() == "und"):
                    track.language = guessed_lang
                discovered.append(track)

    return discovered


def parse_track_selector(raw: str) -> tuple[str, int]:
    """Parse a track selector: stream index ('1') or list position ('pos:2')."""
    token = raw.strip().lower()
    if token.startswith("pos:"):
        pos_str = token[4:]
        if not pos_str.isdigit():
            raise ValueError(f"Invalid position selector '{raw}'. Expected 'pos:<number>'.")
        return "pos", int(pos_str)
    if not token.isdigit():
        raise ValueError(
            f"Invalid track selector '{raw}'. Expected stream index (e.g. '1') or 'pos:<N>'."
        )
    return "index", int(token)


def resolve_track(tracks: list[Track], selector: str) -> Track:
    """Resolve a track selector to a Track inside tracks (raises ValueError if missing)."""
    kind, num = parse_track_selector(selector)
    if kind == "pos":
        if 0 <= num < len(tracks):
            return tracks[num]
        raise ValueError(f"Track position {num} is out of range (0..{max(0, len(tracks) - 1)}).")

    # Prefer internal stream index first when external tracks share the same index (e.g. 0)
    internal_matches = [t for t in tracks if t.source_path is None and t.index == num]
    if internal_matches:
        return internal_matches[0]
    any_matches = [t for t in tracks if t.index == num]
    if any_matches:
        return any_matches[0]
    raise ValueError(f"Track with stream index {num} not found.")


def import_donor_tracks(
    media_file: MediaFile,
    donor_path: str,
    *,
    donor_tracks: Optional[list[int]] = None,
    ref_track: Optional[int] = None,
    offset_seconds: Optional[float] = None,
    language: Optional[str] = None,
    force: bool = False,
    cache: Optional[ProbeCache] = None,
) -> tuple[list[Track], float, float]:
    """
    Import audio track(s) from donor_path onto media_file.

    If offset_seconds is None, aligns automatically via DonorAligner.
    Returns (imported_tracks, offset_seconds, confidence).
    """
    abs_donor = os.path.abspath(donor_path)
    donor_media = MediaProbe.probe_cached(abs_donor, force=force, cache=cache)
    donor_audio = [t for t in donor_media.tracks if t.codec_type == "audio"]
    if not donor_audio:
        raise ValueError(f"No audio tracks found in donor file: {abs_donor}")

    # Resolve the selection before aligning so only tracks that will
    # actually be imported are aligned (#51).
    if donor_tracks is not None:
        wanted = set(donor_tracks)
        chosen = [t for t in donor_audio if t.index in wanted]
        missing = sorted(wanted - {t.index for t in chosen})
        if missing:
            raise ValueError(f"Donor audio stream index(es) not found: {missing}")
    else:
        chosen = donor_audio

    if offset_seconds is not None:
        resolved_offset = float(offset_seconds)
        confidence = 1.0
    else:
        internal_audio = [t for t in media_file.audio_tracks if t.source_path is None]
        if ref_track is not None:
            target = resolve_track(media_file.tracks, str(ref_track))
            if target.codec_type != "audio" or target.source_path is not None:
                raise ValueError(
                    f"Reference track '{ref_track}' must be an internal audio stream."
                )
            ref_stream = target.index
        elif internal_audio:
            ref_stream = internal_audio[0].index
        else:
            raise ValueError("Target file has no audio track to align against; pass --donor-offset.")
        resolved_offset, confidence = DonorAligner.align_best_track(
            media_file.path,
            ref_stream,
            abs_donor,
            donor_media.tracks,
            track_indexes=[t.index for t in chosen],
        )
        if confidence < DonorAligner.MIN_CONFIDENCE:
            raise ValueError(
                f"Donor alignment confidence {confidence:.0%} is below the "
                f"{DonorAligner.MIN_CONFIDENCE:.0%} minimum; refusing to import "
                "a possibly mis-synced track. Pass --donor-offset to import "
                "with a manual offset."
            )

    norm_lang = normalize_language_code(language) if language else None
    existing_max = max(
        (t.trackremux_id if t.trackremux_id is not None else t.index for t in media_file.tracks),
        default=-1,
    )

    imported: list[Track] = []
    for offset_idx, src_track in enumerate(chosen):
        src_track.source_path = abs_donor
        src_track.offset_seconds = resolved_offset
        src_track.enabled = True
        src_track.trackremux_id = existing_max + 1 + offset_idx
        if norm_lang is not None:
            src_track.language = norm_lang
        media_file.tracks.append(src_track)
        imported.append(src_track)

    return imported, resolved_offset, confidence


def apply_track_edits(
    media_file: MediaFile,
    *,
    keep: Optional[list[str]] = None,
    drop: Optional[list[str]] = None,
    strict_keep: bool = False,
    order: Optional[list[str]] = None,
    set_lang: Optional[list[tuple[str, str]]] = None,
    set_title: Optional[list[tuple[str, str]]] = None,
    config: Optional[AppConfig] = None,
    enable_external: bool = False,
    protected_track_ids: Optional[set[int]] = None,
) -> None:
    """
    Apply metadata edits, profile/language rules, keep/drop filters, and reordering.

    Order of operations:
      1. Optional --enable-external for discovered external tracks
      2. --set-lang and --set-title metadata updates (so rules match updated tags)
      3. Optional AppConfig profile/language/rule filtering (preserving donor tracks)
      4. --keep and --drop explicit selection
      5. --order explicit reordering (unspecified tracks keep relative order after)
    """
    if enable_external:
        for track in media_file.tracks:
            if track.source_path is not None:
                track.enabled = True

    if set_lang:
        for selector, raw_lang in set_lang:
            track = resolve_track(media_file.tracks, selector)
            if track.codec_type == "video":
                raise ValueError(f"Cannot set language on video track '{selector}'.")
            track.language = normalize_language_code(raw_lang)

    if set_title:
        for selector, title in set_title:
            track = resolve_track(media_file.tracks, selector)
            track.tags = dict(track.tags)
            track.tags["title"] = title

    if config is not None:
        # Evaluate the profile once over internal + external tracks together
        # (keyed by object identity, so external index collisions are safe).
        # Splitting the evaluation per source made prefer-AC3-over-HD
        # inconsistent: an external default AC3 could not disable an
        # internal HD track here, while the TUI profile path did (#54).
        protected = protected_track_ids or set()
        states = config.get_target_states_by_id(media_file)
        for track in media_file.tracks:
            if id(track) in protected or track.codec_type == "video":
                continue
            if id(track) in states:
                track.enabled = states[id(track)]

    if keep is not None:
        keep_ids = {id(resolve_track(media_file.tracks, sel)) for sel in keep}
        for track in media_file.tracks:
            if id(track) in keep_ids:
                track.enabled = True
            elif track.codec_type == "video" and not strict_keep:
                continue
            else:
                track.enabled = False

    if drop is not None:
        for sel in drop:
            resolve_track(media_file.tracks, sel).enabled = False

    if order:
        ordered_tracks: list[Track] = []
        seen_ids: set[int] = set()
        for sel in order:
            track = resolve_track(media_file.tracks, sel)
            if id(track) not in seen_ids:
                ordered_tracks.append(track)
                seen_ids.add(id(track))
        for track in media_file.tracks:
            if id(track) not in seen_ids:
                ordered_tracks.append(track)
        media_file.tracks = ordered_tracks


def find_donor_candidates(
    target_media: MediaFile,
    search_dir: str,
    *,
    recursive: bool = False,
    analyze: bool = False,
    ref_track: Optional[int] = None,
    force: bool = False,
    cache: Optional[ProbeCache] = None,
    on_event: Optional[ProgressCallback] = None,
) -> list[dict[str, Any]]:
    """Find duration-matched donor candidates (±1.5%) and optionally align them."""
    candidates = scan_media_path(
        search_dir, recursive=recursive, force=force, cache=cache, on_event=on_event
    )
    donor_cache = DonorCache()
    media_by_path: dict[str, MediaFile] = {}
    for item in candidates:
        if not item.probe_error:
            # DonorCache registers/returns realpaths; key the lookup the
            # same way or candidates reached via a symlinked directory
            # silently lose their media info (#55).
            donor_cache.register(item.path, item.duration)
            media_by_path.setdefault(os.path.realpath(item.path), item)

    matches = donor_cache.get_donors(target_media.path, target_media.duration)
    env_a: Optional[list[float]] = None
    ref_stream: Optional[int] = None

    if analyze and matches:
        internal_audio = [t for t in target_media.audio_tracks if t.source_path is None]
        if ref_track is not None:
            target = resolve_track(target_media.tracks, str(ref_track))
            if target.codec_type != "audio" or target.source_path is not None:
                raise ValueError(
                    f"Reference track '{ref_track}' must be an internal audio stream."
                )
            ref_stream = target.index
        elif internal_audio:
            ref_stream = internal_audio[0].index
        if ref_stream is not None:
            env_a = DonorAligner._extract_envelope(target_media.path, ref_stream)

    results: list[dict[str, Any]] = []
    for donor_path, match_pct in matches:
        donor_media = media_by_path.get(donor_path)
        entry: dict[str, Any] = {
            "path": donor_path,
            "filename": os.path.basename(donor_path),
            "duration": donor_media.duration if donor_media else 0.0,
            "duration_match_pct": match_pct,
            "audio_tracks": len(donor_media.audio_tracks) if donor_media else 0,
            "offset_seconds": None,
            "confidence": None,
        }
        if analyze and ref_stream is not None and donor_media is not None:
            off, conf = DonorAligner.align_best_track(
                target_media.path, ref_stream, donor_path, donor_media.tracks, env_a=env_a
            )
            entry["offset_seconds"] = round(off, 3)
            entry["confidence"] = round(conf, 3)
        results.append(entry)

    if analyze:
        results.sort(
            key=lambda x: (
                x["confidence"] if x["confidence"] is not None else -1.0,
                x["duration_match_pct"],
            ),
            reverse=True,
        )
    return results


def track_to_dict(track: Track, *, position: int, type_index: int) -> dict[str, Any]:
    """Serialize a Track into a JSON-friendly dict for CLI output and agents."""
    return {
        "position": position,
        "index": track.index,
        "type_index": type_index,
        "codec_type": track.codec_type,
        "codec_name": track.codec_name,
        "profile": track.profile,
        "language": track.language,
        "display_language": track.display_language,
        "title": track.tags.get("title"),
        "channels": track.channels,
        "channel_layout": track.channel_layout,
        "width": track.width,
        "height": track.height,
        "pix_fmt": track.pix_fmt,
        "color_space": track.color_space,
        "bit_rate": track.bit_rate,
        "bit_rate_is_estimated": track.bit_rate_is_estimated,
        "nb_frames": track.nb_frames,
        "enabled": track.enabled,
        "is_default": track.is_default,
        "is_forced": track.is_forced,
        "is_attached_pic": track.is_attached_pic,
        "is_commentary": track.is_commentary,
        "is_description": track.is_description,
        "is_sdh": track.is_sdh,
        "is_hd_audio": (
            track.codec_type == "audio"
            and track.codec_name.lower() in HD_AUDIO_FILTER_CODECS
        ),
        "is_dts_hd_ma": track.is_dts_hd_ma,
        "source_path": track.source_path,
        "offset_seconds": track.offset_seconds,
        "trackremux_id": track.trackremux_id,
    }


def media_to_dict(
    media: MediaFile,
    *,
    converted_path: Optional[str] = None,
    include_tracks: bool = True,
) -> dict[str, Any]:
    """Serialize a MediaFile into a JSON-friendly dict for CLI output and agents."""
    audio_size_bytes, audio_size_estimated = compute_audio_size_bytes(media)
    audio_tracks = media.audio_tracks
    langs = [t.display_language for t in audio_tracks if t.display_language]

    data: dict[str, Any] = {
        "path": media.path,
        "filename": media.filename,
        "size_bytes": media.size_bytes,
        "duration": media.duration,
        "track_count": len(media.tracks),
        "audio_track_count": len(audio_tracks),
        "subtitle_track_count": len(media.subtitle_tracks),
        "video_track_count": len(media.video_tracks),
        "audio_size_bytes": round(audio_size_bytes),
        "audio_size_estimated": audio_size_estimated,
        "audio_languages": langs,
        "hd_audio_badge": get_hd_audio_badge(media) if not media.probe_error else None,
        "has_dts": has_dts_audio(media) if not media.probe_error else False,
        "has_hd_audio": has_hd_audio(media) if not media.probe_error else False,
        "converted_path": converted_path,
        "probe_error": media.probe_error,
    }

    if include_tracks:
        type_counters: dict[str, int] = {}
        serialized_tracks: list[dict[str, Any]] = []
        for pos, track in enumerate(media.tracks):
            t_idx = type_counters.get(track.codec_type, 0)
            type_counters[track.codec_type] = t_idx + 1
            serialized_tracks.append(track_to_dict(track, position=pos, type_index=t_idx))
        data["tracks"] = serialized_tracks

    return data


def format_compact_bytes(size_bytes: int) -> str:
    """Format byte count compactly (e.g. 11.9G, 640M) for queue summaries."""
    if size_bytes >= 1024**3:
        return f"{size_bytes / (1024**3):.1f}G"
    if size_bytes >= 1024**2:
        return f"{size_bytes / (1024**2):.0f}M"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.0f}K"
    return f"{size_bytes}B"


def format_track_delta(before: int, after: int) -> str:
    """Format track count change concisely (e.g. '5→2' or '1')."""
    return f"{before}→{after}" if before != after else f"{after}"


def summarize_remux_plan(
    media: MediaFile,
    *,
    convert_audio: bool,
    output_mode: str,
) -> dict[str, Any]:
    """Summarize before/after track counts, audio action, languages, and size estimate."""
    before_v = sum(1 for t in media.tracks if t.codec_type == "video" and t.source_path is None)
    before_a = sum(1 for t in media.tracks if t.codec_type == "audio" and t.source_path is None)
    before_s = sum(1 for t in media.tracks if t.codec_type == "subtitle" and t.source_path is None)

    after_v = sum(1 for t in media.tracks if t.codec_type == "video" and t.enabled)
    after_a = sum(1 for t in media.tracks if t.codec_type == "audio" and t.enabled)
    after_s = sum(1 for t in media.tracks if t.codec_type == "subtitle" and t.enabled)
    added_external = sum(1 for t in media.tracks if t.enabled and t.source_path is not None)

    audio_langs = [
        t.display_language
        for t in media.tracks
        if t.codec_type == "audio" and t.enabled and t.display_language
    ]

    target_codecs: set[str] = set()
    if convert_audio:
        for t in media.tracks:
            if (
                t.enabled
                and t.codec_type == "audio"
                and t.codec_name.lower() in MediaConverter.HD_CODECS
            ):
                chain = MediaConverter.get_audio_fallback_chain(t)
                if chain:
                    target_codecs.add(chain[0]["codec"].upper())

    if not target_codecs:
        audio_action = "COPY"
    elif len(target_codecs) == 1:
        audio_action = next(iter(target_codecs))
    else:
        audio_action = "HD→"

    mode_map = {"local": "LOC", "remote": "REM", "overwrite": "OVR"}
    mode_tag = mode_map.get(output_mode, output_mode[:3].upper())

    orig_size_bytes = media.size_bytes
    est_size_bytes = MediaConverter.estimate_output_size(media, convert_audio=convert_audio)

    return {
        "mode_tag": mode_tag,
        "audio_action": audio_action,
        "will_transcode": bool(target_codecs),
        "before_tracks": {"video": before_v, "audio": before_a, "subtitle": before_s},
        "after_tracks": {"video": after_v, "audio": after_a, "subtitle": after_s},
        "added_external": added_external,
        "audio_langs": audio_langs,
        "orig_size_bytes": orig_size_bytes,
        "est_size_bytes": est_size_bytes,
    }


def format_remux_summary_parts(
    summary: dict[str, Any], *, include_size: bool = True
) -> dict[str, str]:
    """Return formatted columns for aligned TUI/CLI queue rows."""
    bt = summary["before_tracks"]
    at = summary["after_tracks"]
    langs = ",".join(summary["audio_langs"])
    if len(langs) > 12:
        langs = langs[:10] + ".."
    size_str = ""
    if include_size and summary["orig_size_bytes"] > 0 and summary["est_size_bytes"] > 0:
        orig_s = format_compact_bytes(summary["orig_size_bytes"])
        est_s = format_compact_bytes(summary["est_size_bytes"])
        size_str = f"{orig_s}→{est_s}" if orig_s != est_s else orig_s
    return {
        "tag": f"[{summary['mode_tag']}|{summary['audio_action']:<4}]",
        "v": f"v:{format_track_delta(bt['video'], at['video'])}",
        "a": f"a:{format_track_delta(bt['audio'], at['audio'])}",
        "langs": f"({langs})",
        "s": f"s:{format_track_delta(bt['subtitle'], at['subtitle'])}",
        "size": size_str,
    }
