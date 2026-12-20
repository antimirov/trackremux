import curses
import os
import threading
import time
import unicodedata

from ..core.batch import BatchDetector
from ..core.cache import get_probe_cache
from ..core.converter import MediaConverter
from ..core.probe import MediaProbe
from .batch_selector import BatchSelectorView
from .constants import (
    FILE_LIST_Y_OFFSET,
    KEY_A_LOWER,
    KEY_A_UPPER,
    KEY_B_LOWER,
    KEY_B_UPPER,
    KEY_CTRL_C,
    KEY_D_LOWER,
    KEY_D_UPPER,
    KEY_ENTER,
    KEY_ESC,
    KEY_H_LOWER,
    KEY_H_UPPER,
    KEY_HELP,
    KEY_M_LOWER,
    KEY_M_UPPER,
    KEY_N_LOWER,
    KEY_N_UPPER,
    KEY_Q_LOWER,
    KEY_Q_UPPER,
    KEY_R_LOWER,
    KEY_R_UPPER,
    KEY_S_LOWER,
    KEY_S_UPPER,
    KEY_T_LOWER,
    KEY_T_UPPER,
    KEY_V_LOWER,
    KEY_V_UPPER,
    MARGIN,
)
from .editor import TrackEditor
from .formatters import format_size
from .help import HelpView
from .state import load_ui_state, save_ui_state
from .ui_helpers import clamp_modal, safe_addstr


def get_display_name(name, width):
    """Normalize and truncate name to fit visual terminal column width."""
    normalized = unicodedata.normalize("NFC", name)

    def _char_width(ch: str) -> int:
        return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1

    def _display_width(s: str) -> int:
        return sum(_char_width(ch) for ch in s)

    if _display_width(normalized) <= width:
        pad = max(0, width - _display_width(normalized))
        return normalized + (" " * pad)
    target = max(0, width - 3)
    out: list[str] = []
    used = 0
    for ch in normalized:
        cw = _char_width(ch)
        if used + cw > target:
            break
        out.append(ch)
        used += cw
    res = "".join(out) + "..."
    return res + (" " * max(0, width - _display_width(res)))


class FileExplorer:
    def __init__(self, app, path, back_view=None):
        self.app = app
        self.path = os.path.abspath(path)
        self.back_view = back_view
        self.confirming_quit = False
        self.searching = False
        self.search_query = ""

        # Initialize empty lists for async loading
        self.dirs = []
        self.files = []
        self.filenames = []
        self.loading = True
        self.syncing = False
        self.load_status = "Listing directory contents..."
        self.initial_load_done = threading.Event()

        # Metadata storage: {filename: media_file_object}
        self.metadata = {}
        self.metadata_lock = threading.Lock()

        self.selected_idx = 0
        self.scroll_idx = 0
        # Restore persisted sort/filter from the previous session.
        _ui_state = load_ui_state()
        _saved_sort_mode = _ui_state.get("sort_mode")
        self.sort_mode: str = (
            _saved_sort_mode
            if _saved_sort_mode in ("name", "size", "tracks", "audio_size")
            else "name"
        )
        self.sort_reverse = bool(_ui_state.get("sort_reverse", False))
        self.probed_count = 0
        self.total_count = 0
        self.probe_error_count = 0
        self.last_probe_error = None
        self.batches = []  # Detected BatchGroup objects

        # Cache for expensive DTS>AC3 probe checks: { filename: bool }
        self.dts_badge_cache = {}

        self.dts_filter = bool(_ui_state.get("dts_filter", False))  # [D] HD-audio filter

        # Track priority requests to avoid spamming the scanner queue
        self.priority_requested = set()

        # Start async loading
        self.load_start_time = time.time()
        threading.Thread(target=self._async_load, daemon=True).start()

    def _shorten_path(self, path, max_len):
        """
        Shortens path using Unix-shell style (e.g. /Volumes/Media -> /V/M).
        """
        if len(path) <= max_len:
            return path

        parts = path.split(os.sep)
        # Handle root slash for absolute paths
        if path.startswith(os.sep):
            parts = [p for p in parts if p]  # remove empty strings
            prefix = os.sep
        else:
            prefix = ""

        if not parts:
            return path

        # Always keep the last part full (current dir)
        last = parts[-1]

        # Iteratively shorten leading parts
        candidates = list(parts[:-1])  # copy

        # Calculate current full length
        # len(prefix) + sum(len(p) for p in candidates) + len(last) + len(candidates) (separators)

        def get_len(cands):
            return len(prefix) + sum(len(c) for c in cands) + len(last) + len(cands)

        # Loop and shorten from left
        for i in range(len(candidates)):
            if get_len(candidates) <= max_len:
                break
            # Shorten candidates[i]
            if candidates[i]:
                candidates[i] = candidates[i][0]

        result = prefix + os.sep.join(candidates + [last])

        # If still too long, truncate the middle of the result? or just the end?
        if len(result) > max_len:
            # Truncate end of last part if possible, or ellipsify
            if len(result) > max_len:
                return result[: max_len - 3] + "..."

        return result

    def _async_load(self):
        """Load snapshot immediately from local SQLite, then reconcile with live directory."""
        try:
            cache = get_probe_cache()
            snapshot = cache.get_dir_snapshot(self.path)
            if snapshot is not None:
                snap_dirs, snap_files, snap_stats, snap_converted = snapshot
                self.dirs = snap_dirs
                self.files = snap_files
                self.filenames = snap_dirs + snap_files
                self.total_count = len(snap_files)
                snap_hits = cache.get_many(self.path, snap_stats)
                self._apply_initial_metadata(
                    snap_stats, snap_hits, snap_converted, check_converted=False
                )
                self.syncing = True
                self.loading = False

            live_dirs, live_files, file_stats, local_converted, ok = self._scan_directory()
            if not ok:
                # Keep snapshot entries if live scan failed (e.g. temporarily unavailable share)
                return

            cache.put_dir_snapshot(self.path, live_dirs, live_files, file_stats, local_converted)

            live_file_set = set(live_files)
            with self.metadata_lock:
                stale_keys = [
                    k
                    for k in list(self.metadata.keys())
                    if k not in live_file_set
                    and not (
                        (k.endswith("_has_converted") and k[: -len("_has_converted")] in live_file_set)
                        or (k.endswith("_output_path") and k[: -len("_output_path")] in live_file_set)
                    )
                ]
                for k in stale_keys:
                    del self.metadata[k]

            self.dirs = live_dirs
            self.files = live_files
            self.filenames = live_dirs + live_files
            self.total_count = len(live_files)

            # Seed file sizes from scandir stat results and apply bulk cache lookup
            self.load_status = "Checking probe cache..."
            cache_hits = cache.get_many(self.path, file_stats)
            self._apply_initial_metadata(
                file_stats, cache_hits, local_converted, check_converted=True
            )

            # Submit only uncached files to the background scanner
            uncached_files = [f for f in self.files if f not in cache_hits]
            if uncached_files:
                self._submit_scan_tasks(files=uncached_files)
        except Exception:
            pass
        finally:
            self.syncing = False
            self.loading = False
            self.initial_load_done.set()

    def _apply_initial_metadata(self, file_stats, cache_hits, local_converted, check_converted=True):
        """Populate metadata with cache hits and unprobed placeholders in one pass."""
        donor_cache = getattr(self.app, "donor_cache", None)
        scanner = getattr(self.app, "scanner", None)

        with self.metadata_lock:
            for f in self.files:
                if f in cache_hits:
                    existing = self.metadata.get(f)
                    if existing is None or not getattr(existing, "probed", False):
                        media = cache_hits[f]
                        media.probed = True
                        self.metadata[f] = media
                        if scanner is not None:
                            scanner.seed_cached(media.path, media)
                        if donor_cache is not None:
                            donor_cache.register(media.path, media.duration)
                elif f not in self.metadata:
                    size = file_stats[f][0] if f in file_stats else 0
                    self.metadata[f] = type(
                        "obj",
                        (object,),
                        {"size_bytes": size, "probed": False, "tracks": [], "filename": f},
                    )
            self.probed_count = sum(
                1 for m in self.metadata.values() if getattr(m, "probed", False)
            )

        if cache_hits:
            if check_converted:
                self._bulk_check_converted_status(list(cache_hits.keys()), local_converted)
            if self.probed_count >= 2:
                self._detect_batches()

    def _bulk_check_converted_status(self, filenames, local_converted):
        """Check converted counterparts for many files using directory listings (4 stats max)."""
        if not filenames:
            return

        current_dir_name = os.path.basename(os.path.normpath(self.path))
        cwd = os.getcwd()
        batch_cwd_dir = os.path.join(cwd, f"converted_{current_dir_name}")
        batch_remote_dir = os.path.join(
            os.path.dirname(os.path.normpath(self.path)),
            f"converted_{current_dir_name}",
        )

        def _safe_listdir(dir_path):
            try:
                return set(os.listdir(dir_path))
            except OSError:
                return set()

        cwd_entries = {e for e in _safe_listdir(cwd) if e.startswith("converted_")}
        batch_cwd_entries = _safe_listdir(batch_cwd_dir)
        batch_remote_entries = _safe_listdir(batch_remote_dir)

        updates = {}
        for filename in filenames:
            base_name = os.path.splitext(filename)[0]
            conv_mkv_name = f"converted_{base_name}.mkv"
            conv_name = "converted_" + filename
            batch_name = f"{base_name}.mkv"

            output_path = None
            if conv_mkv_name in cwd_entries:
                output_path = os.path.join(cwd, conv_mkv_name)
            elif conv_mkv_name in local_converted:
                output_path = os.path.join(self.path, conv_mkv_name)
            elif conv_name in cwd_entries:
                output_path = os.path.join(cwd, conv_name)
            elif conv_name in local_converted:
                output_path = os.path.join(self.path, conv_name)
            elif batch_name in batch_cwd_entries:
                output_path = os.path.join(batch_cwd_dir, batch_name)
            elif batch_name in batch_remote_entries:
                output_path = os.path.join(batch_remote_dir, batch_name)

            if output_path:
                updates[filename] = output_path

        if updates:
            with self.metadata_lock:
                for filename, output_path in updates.items():
                    self.metadata[f"{filename}_has_converted"] = True
                    self.metadata[f"{filename}_output_path"] = output_path

    def _submit_scan_tasks(self, force=False, files=None):
        """Submit files to the global scanner background queue."""
        target_files = self.files if files is None else files
        tasks = []
        for f in target_files:
            full_path = os.path.join(self.path, f)
            # We pass the filename as context to the callback so we know which entry to update
            tasks.append((full_path, lambda p, m, fname=f: self._on_probe_complete(fname, m)))

        self.app.scanner.add_background_items(tasks, force=force)

    def _detect_batches(self):
        """Run batch detection on the current set of probed files."""
        # This could be expensive, so we might want to debounce or limit it
        # But for typical folder sizes (100-200), the regex/grouping is fast.
        with self.metadata_lock:
            # Filter only fully probed MediaFile objects (not placeholders)
            probed_files = [
                m
                for m in self.metadata.values()
                if getattr(m, "probed", False)
                and hasattr(m, "tracks")
                and not getattr(m, "probe_error", None)
            ]

        # Don't run if we have very strictly few files?
        if len(probed_files) < 2:
            return

        new_batches = BatchDetector.detect_groups(probed_files)
        # Update self.batches safely
        # We don't need a lock for UI read unless we want to be super safe
        self.batches = new_batches

    def refresh_metadata(self, filenames):
        """Forces a re-probe of specifically named files belonging to this directory."""
        tasks = []
        norm_dir = os.path.normpath(self.path)
        for item in filenames:
            if os.path.isabs(item):
                if os.path.normpath(os.path.dirname(item)) != norm_dir:
                    continue
                f = os.path.basename(item)
            else:
                f = item
            if f not in self.files:
                continue
            with self.metadata_lock:
                if f in self.metadata:
                    if getattr(self.metadata[f], "probed", False):
                        self.probed_count -= 1
                    self.metadata[f].probed = False
            full_path = os.path.join(self.path, f)
            tasks.append((full_path, lambda p, m, fname=f: self._on_probe_complete(fname, m)))

        if tasks:
            self.app.scanner.add_priority_items(tasks, force=True)

    def _on_probe_complete(self, filename, media):
        """Callback from global scanner when probing is done."""
        with self.metadata_lock:
            self.metadata[filename] = media
            media.probed = True
            # Update counts?
            # We don't strictly track probed_count vs total_count reliably for "Scanner"
            # because the scanner is global. But we can just count how many in our metadata have probed=True.
            self.probed_count = sum(
                1 for m in self.metadata.values() if getattr(m, "probed", False)
            )
            self.probe_error_count = sum(
                1 for m in self.metadata.values() if getattr(m, "probe_error", None)
            )
            if getattr(media, "probe_error", None):
                self.last_probe_error = media.probe_error

        # Seed donors cache with this file's path and duration
        donor_cache = getattr(self.app, "donor_cache", None)
        if donor_cache is not None:
            donor_cache.register(media.path, media.duration)

        # Check for converted counterpart in background
        threading.Thread(target=self._check_converted_status, args=(filename,), daemon=True).start()

        # Run detection occasionally?
        # Every 5 files or if done?
        if self.probed_count % 5 == 0 or self.probed_count == self.total_count:
            self._detect_batches()

        # Trigger redraw if this is the active view?
        # The main loop redraws constantly on input, but if idle, we rely on timeout.
        # APP_TIMEOUT_MS handles the refresh rate.

    def _check_converted_status(self, filename):
        """Check if a converted version of the file exists on disk (async)."""
        base_name = os.path.splitext(filename)[0]
        current_dir_name = os.path.basename(os.path.normpath(self.path))

        # Potential output paths
        candidates = [
            os.path.join(os.getcwd(), f"converted_{base_name}.mkv"),
            os.path.join(self.path, f"converted_{base_name}.mkv"),
            os.path.join(os.getcwd(), "converted_" + filename),
            os.path.join(self.path, "converted_" + filename),
            os.path.join(os.getcwd(), f"converted_{current_dir_name}", f"{base_name}.mkv"),
            os.path.join(
                os.path.dirname(os.path.normpath(self.path)),
                f"converted_{current_dir_name}",
                f"{base_name}.mkv",
            ),
        ]

        output_path = None
        for path in candidates:
            if os.path.exists(path):
                output_path = path
                break

        if output_path:
            with self.metadata_lock:
                self.metadata[f"{filename}_has_converted"] = True
                self.metadata[f"{filename}_output_path"] = output_path

    def _scan_directory(self):
        extensions = (".mkv", ".mp4", ".avi", ".mov", ".m4v")
        dirs, files = [], []
        file_stats = {}
        local_converted = set()
        self.load_status = "Listing directory contents..."
        try:
            with os.scandir(self.path) as it:
                for entry in it:
                    if entry.name.startswith(".") or entry.name.startswith("temp_"):
                        continue
                    if entry.is_dir():
                        if not entry.name.startswith("converted_"):
                            dirs.append(entry.name)
                            self.load_status = (
                                f"Scanning directory... ({len(dirs)} dirs, {len(files)} videos)"
                            )
                    elif entry.is_file():
                        if entry.name.startswith("converted_"):
                            local_converted.add(entry.name)
                        elif entry.name.lower().endswith(extensions):
                            files.append(entry.name)
                            self.load_status = (
                                f"Scanning directory... ({len(dirs)} dirs, {len(files)} videos)"
                            )
                            try:
                                st = entry.stat(follow_symlinks=False)
                                file_stats[entry.name] = (st.st_size, st.st_mtime_ns)
                            except OSError:
                                pass

            return sorted(dirs), sorted(files), file_stats, local_converted, True
        except Exception:
            return [], [], {}, set(), False

    def _get_items_separated(self):
        dirs, files, _, _, _ = self._scan_directory()
        return dirs, files

    def _prioritize_visible(self, force=False):
        """Re-submit visible unprobed files to the front of the scanner queue."""
        height, width = self.app.stdscr.getmaxyx()
        list_height = height - 5
        sorted_files = self._get_sorted_files()

        # Calculate visible range
        start = self.scroll_idx
        end = min(len(sorted_files), self.scroll_idx + list_height)
        visible_files = sorted_files[start:end]

        tasks_to_prioritize = []
        for filename in visible_files:
            # Skip directories
            if filename in self.dirs:
                continue

            # Check if needs probing, UNLESS forced
            needs_probing = True
            if not force:
                with self.metadata_lock:
                    if filename in self.metadata and getattr(
                        self.metadata[filename], "probed", False
                    ):
                        needs_probing = False

            if needs_probing:
                full_path = os.path.join(self.path, filename)
                tasks_to_prioritize.append(
                    (full_path, lambda p, m, fname=filename: self._on_probe_complete(fname, m))
                )

        if tasks_to_prioritize:
            # Clear previous priority items to focus on this view
            self.app.scanner.add_priority_items(
                tasks_to_prioritize, clear_priority=True, force=force
            )

    def _persist_ui_state(self):
        save_ui_state(
            {
                "sort_mode": self.sort_mode,
                "sort_reverse": self.sort_reverse,
                "dts_filter": self.dts_filter,
            }
        )

    def _apply_directory_listing(self, dirs, files, file_stats):
        """Adopt a fresh directory listing: new files appear, vanished ones go."""
        with self.metadata_lock:
            live = set(files)
            for key in list(self.metadata.keys()):
                base = key
                for suffix in ("_has_converted", "_output_path"):
                    if key.endswith(suffix):
                        base = key[: -len(suffix)]
                if base not in live:
                    del self.metadata[key]
            for f in files:
                if f not in self.metadata:
                    size = file_stats[f][0] if f in file_stats else 0
                    self.metadata[f] = type(
                        "obj",
                        (object,),
                        {"size_bytes": size, "probed": False, "tracks": [], "filename": f},
                    )
                else:
                    self.metadata[f].probed = False
                    if hasattr(self.metadata[f], "probe_error"):
                        self.metadata[f].probe_error = None
            self.probed_count = 0
            self.probe_error_count = 0
            self.last_probe_error = None
        self.dirs = dirs
        self.files = files
        self.filenames = dirs + files
        self.total_count = len(files)
        total = len(dirs) + len(files)
        self.selected_idx = min(self.selected_idx, max(0, total - 1))
        self.scroll_idx = min(self.scroll_idx, max(0, total - 1))

    def _rescan_directory(self):
        """Re-list the directory (picking up added/removed files) and re-probe."""
        dirs, files, file_stats, _local_converted, ok = self._scan_directory()
        if not ok:
            return
        self._apply_directory_listing(dirs, files, file_stats)
        self._submit_scan_tasks(force=True)
        self._prioritize_visible(force=True)

    def _get_sorted_files(self):
        # Use cached dirs and files list to avoid repeated os.path.isdir calls
        dirs = self.dirs
        files = list(self.files)  # Copy to avoid mutating original

        with self.metadata_lock:
            rev = self.sort_reverse
            if self.sort_mode == "name":
                files = sorted(files, reverse=rev)
            elif self.sort_mode == "size":
                files = sorted(
                    files,
                    key=lambda f: self.metadata[f].size_bytes if f in self.metadata else 0,
                    reverse=rev,
                )
            elif self.sort_mode == "tracks":
                files = sorted(
                    files,
                    key=lambda f: (
                        len([t for t in self.metadata[f].tracks if t.codec_type == "audio"])
                        if f in self.metadata and hasattr(self.metadata[f], "tracks")
                        else 0
                    ),
                    reverse=rev,
                )
            elif self.sort_mode == "audio_size":
                files = sorted(
                    files,
                    key=lambda f: (
                        sum(
                            (t.bit_rate * getattr(self.metadata[f], "duration", 0)) / 8
                            for t in self.metadata[f].tracks
                            if t.codec_type == "audio" and t.bit_rate
                        )
                        if f in self.metadata and hasattr(self.metadata[f], "tracks")
                        else 0
                    ),
                    reverse=rev,
                )

            # HD Audio filter: show files with any HD/lossless codec (TrueHD, PCM, DTS, FLAC)
            if self.dts_filter:
                files = [
                    f
                    for f in files
                    if f in self.metadata
                    and getattr(self.metadata[f], "probed", False)
                    and any(
                        t.codec_type == "audio"
                        and t.codec_name.lower() in MediaConverter.HD_CODECS
                        for t in self.metadata[f].tracks
                    )
                ]

        return dirs + files

    def _get_filtered_items(self):
        items = self._get_sorted_files()
        if self.search_query:
            q = unicodedata.normalize("NFC", self.search_query).casefold()
            items = [
                item
                for item in items
                if q in unicodedata.normalize("NFC", item).casefold()
            ]
        return items

    def draw(self):
        self.app.stdscr.erase()
        height, width = self.app.stdscr.getmaxyx()

        sorted_files = self._get_filtered_items()

        # Header
        self.app.stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        safe_addstr(self.app.stdscr, 0, 0, " " * width)  # Clear the line

        label = "Media Browser: "

        # Calculate available width for path
        # Width - Label - Right Area (Sort + Batch + Padding + Scanning Progress estimate)
        # Scan progress is roughly 35 chars: " Scanning: [##########] 9999/9999 "
        # Sort block is roughly 30 chars.
        # Header [X] is 4 chars.
        # Batch is variable but usually ~20 chars.

        # Maximize path width, but stop before overlapping.

        # Re-calculate right-side content first to know space?
        # Sort area x
        sort_label = self.sort_mode.replace("_", " ").title()
        dir_arrow = "↓" if self.sort_reverse else "↑"
        sort_text = f" [ Sorted by: {sort_label} {dir_arrow} ] "
        sort_x = width - len(sort_text)

        left_limit = sort_x

        if self.batches:
            batch_text = f" [B]ATCH: {len(self.batches)} groups "
            batch_x = sort_x - len(batch_text) - 2
            left_limit = batch_x

        # Also account for "Scanning..." text which comes AFTER the path.
        # If we render path, we implicitly push scanning text to the right.
        # But we want scanning text to be visible.
        # So: Path + Scanning should <= Left Limit.

        scanning_width = 35  # Reserve space for scanning status

        max_path_width = max(10, left_limit - len(label) - scanning_width - 2)

        # Shorten path
        path_str = self._shorten_path(self.path, max_path_width) + " "

        start_x = 0
        safe_addstr(self.app.stdscr, 0, start_x, label, curses.color_pair(1) | curses.A_BOLD)
        safe_addstr(self.app.stdscr, 0, start_x + len(label), path_str, curses.A_DIM)
        header_end = start_x + len(label) + len(path_str)

        self.app.stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        # Probing Progress
        with self.metadata_lock:
            p_count = self.probed_count
            t_count = self.total_count
            err_count = self.probe_error_count
            last_err = self.last_probe_error

        # Batch Indicator in Header

        if self.syncing and not self.loading:
            sync_text = " Syncing... "
            start_col = header_end + 2
            if width > start_col + len(sync_text):
                safe_addstr(self.app.stdscr, 0, start_col, sync_text, curses.color_pair(3))
        elif t_count > 0:
            if p_count < t_count:
                # Progress bar (10 chars wide)
                bar_len = 10
                filled = int(p_count / t_count * bar_len)
                bar = "#" * filled + "-" * (bar_len - filled)
                err_suffix = f" ({err_count} err)" if err_count > 0 else ""
                progress_text = f" Scanning: [{bar}] {p_count}/{t_count}{err_suffix} "
                # Position after the Media Browser info
                start_col = header_end + 2
                if width > start_col + len(progress_text):
                    safe_addstr(self.app.stdscr, 0, start_col, progress_text, curses.color_pair(2))
            else:
                if err_count > 0:
                    complete_text = f" Scan Complete ({err_count} failed) "
                    complete_attr = curses.color_pair(4) | curses.A_BOLD
                else:
                    complete_text = " Scan Complete "
                    complete_attr = curses.color_pair(2) | curses.A_BOLD
                start_col = header_end + 2
                if width > start_col + len(complete_text):
                    safe_addstr(
                        self.app.stdscr, 0, start_col, complete_text, complete_attr
                    )

        # Sorted By Label (right-aligned)
        sort_label = self.sort_mode.replace("_", " ").title()
        dir_arrow = "↓" if self.sort_reverse else "↑"
        sort_text = f" [ Sorted by: {sort_label} {dir_arrow} ] "
        sort_x = width - len(sort_text)
        if width > len(sort_text):  # Ensure it fits
            safe_addstr(self.app.stdscr, 0, sort_x, sort_text, curses.color_pair(3) | curses.A_BOLD)

        # Batch Indicator in Header (Positioned left of Sort)
        if self.batches:
            batch_text = f" [B]ATCH: {len(self.batches)} groups "
            batch_len = len(batch_text)
            batch_x = sort_x - batch_len - 2
            if batch_x > 20:
                safe_addstr(self.app.stdscr, 0, batch_x, batch_text, curses.color_pair(5) | curses.A_BOLD)

        # Column Headers
        fixed_width = 55 + MARGIN
        name_col_width = max(10, width - fixed_width)

        headers = f" {'TRACKS / AUDIO SIZE':<26} {'FILENAME':<{name_col_width}} {'LANGUAGES':<15}  {'SIZE':>10}"
        safe_addstr(
            self.app.stdscr, 1, 0, headers[: max(1, width - 1)].ljust(max(1, width - 1)), curses.A_BOLD | curses.A_UNDERLINE
        )

        if self.searching or self.search_query:
            cursor_ch = "_" if self.searching else ""
            search_line = f" Filter: /{self.search_query}{cursor_ch}  ({len(sorted_files)} matches)   [ESC] Clear "
            safe_addstr(
                self.app.stdscr,
                2,
                0,
                search_line[: max(1, width - 1)].ljust(max(1, width - 1)),
                curses.color_pair(3) | (curses.A_BOLD if self.searching else curses.A_DIM),
            )

        # File List
        list_height = max(1, height - 5)

        if self.loading:
            # Debounce: Only show loading if it takes longer than 200ms
            if time.time() - self.load_start_time < 0.2:
                self._draw_footer(height, width)
                self.app.stdscr.refresh()
                return

            # Show Loading State with live progress and active queue context
            status_text = getattr(self, "load_status", "Loading directory contents...")
            msg = f" {status_text} "
            y = height // 2
            max_w = max(1, width - 2)
            msg_draw = msg[:max_w]
            x = max(0, (width - len(msg_draw)) // 2)
            safe_addstr(self.app.stdscr, y, x, msg_draw, curses.color_pair(5) | curses.A_BOLD)

            spinner = "|/-\\"
            cycle = int(time.time() * 10) % 4
            safe_addstr(self.app.stdscr, y + 1, width // 2, spinner[cycle], curses.color_pair(3))

            worker = getattr(self.app, "queue_worker", None)
            active_task = worker.current_task if worker is not None else None
            if worker is not None and active_task is not None:
                active_name = (
                    active_task.media_file_dict.get("filename")
                    or os.path.basename(active_task.media_file_dict.get("path", ""))
                )
                busy_msg = (
                    f" Queue busy: {active_name} ({worker.percent}%) — [V] Queue | [Q] Quit "
                )
                if len(busy_msg) > max_w:
                    busy_msg = busy_msg[: max(1, max_w - 3)] + "..."
                bx = max(0, (width - len(busy_msg)) // 2)
                if y + 3 < height - 1:
                    safe_addstr(self.app.stdscr, y + 3, bx, busy_msg, curses.color_pair(3))

            self._draw_footer(height, width)
            self.app.stdscr.refresh()
            return

        if self.selected_idx >= len(sorted_files):
            self.selected_idx = max(0, len(sorted_files) - 1)

        if self.selected_idx < self.scroll_idx:
            self.scroll_idx = self.selected_idx
        elif self.selected_idx >= self.scroll_idx + list_height:
            self.scroll_idx = self.selected_idx - list_height + 1

        visible_files = sorted_files[self.scroll_idx : self.scroll_idx + list_height]

        queued_paths = {}
        if hasattr(self.app, "queue_manager"):
            for t in self.app.queue_manager.get_tasks():
                if t.status in ("pending", "running"):
                    path = t.media_file_dict.get('path')
                    if path:
                        queued_paths[path] = t.status

        for i, filename in enumerate(visible_files):
            idx = i + self.scroll_idx
            attr = curses.A_NORMAL
            if idx == self.selected_idx:
                attr = curses.color_pair(5)

            with self.metadata_lock:
                # Directory handling
                # Optimization: Check if filename is in self.dirs set/list instead of os.path.isdir?
                # We know sorted_files is [dirs] + [files].
                # But simple check is fast enough if we don't stat.
                # Since we constructed it, we know the first len(self.dirs) are dirs IF we didn't mix them.
                # But safer to just check existence in self.dirs
                if filename in self.dirs:
                    display_filename = get_display_name(filename + "/", name_col_width)
                    dir_tag = " [ DIR                 ]"
                    line = f"{dir_tag} {display_filename}"
                    safe_addstr(
                        self.app.stdscr,
                        i + FILE_LIST_Y_OFFSET,
                        0,
                        line[: max(1, width - 1)].ljust(max(1, width - 1)),
                        attr | curses.A_BOLD,
                    )
                    continue

                media = self.metadata.get(filename)

            if media and getattr(media, "probe_error", None):
                size_mb = media.size_bytes / 1024 / 1024
                size_str = format_size(size_mb, precision=1)
                display_filename = get_display_name(filename, name_col_width).ljust(name_col_width)
                err_badge = f"[ {'PROBE ERROR':^23} ]"
                line = f" {err_badge} {display_filename} {' ':15}  {size_str:>10}"
                if idx != self.selected_idx:
                    attr = curses.color_pair(4) | curses.A_BOLD
            elif media and getattr(media, "probed", False):
                audio_tracks = [t for t in media.tracks if t.codec_type == "audio"]
                audio_size_mb = 0
                any_estimated = False
                for t in audio_tracks:
                    if t.bit_rate:
                        audio_size_mb += (t.bit_rate * media.duration) / 8 / 1024 / 1024
                        if getattr(t, "bit_rate_is_estimated", False):
                            any_estimated = True

                langs = ",".join([t.display_language for t in audio_tracks if t.display_language]) or "und"
                size_mb = media.size_bytes / 1024 / 1024

                size_str = format_size(size_mb, precision=1)

                # Format audio size with ~ if any track size is estimated
                a_size_val = format_size(audio_size_mb, precision=1).replace(" ", "")
                if any_estimated:
                    a_size_str = f"~{a_size_val}"
                else:
                    a_size_str = a_size_val

                # Set HD Audio badge logic
                highest_hd_audio = None
                for t in audio_tracks:
                    if t.codec_type == "audio":
                        c_name = t.codec_name.lower()
                        if c_name == "truehd":
                            highest_hd_audio = "THD"
                        elif c_name in ("pcm_bluray", "pcm_s16le", "pcm_s24le", "pcm_s32le"):
                            if highest_hd_audio != "THD":
                                highest_hd_audio = "PCM"
                        elif c_name in ("dts", "dts-hd"):
                            if highest_hd_audio not in ("THD", "PCM"):
                                highest_hd_audio = "DTS"
                        elif c_name == "flac":
                            if highest_hd_audio not in ("THD", "PCM", "DTS"):
                                highest_hd_audio = "FLAC"

                has_dts = highest_hd_audio is not None

                # Check for converted counterpart or temp status early for badge logic
                is_converted = filename.startswith("converted_")
                is_temp = filename.startswith("temp_")

                # Badge logic moved to background check to avoid UI lag on remote mounts
                has_converted = self.metadata.get(f"{filename}_has_converted", False)
                output_path = self.metadata.get(f"{filename}_output_path")

                dts_tag = "    "
                if has_dts:
                    dts_tag = f" {highest_hd_audio}"

                    # If this file was already processed, peek into cache or probe it once
                    if has_converted:
                        if filename in self.dts_badge_cache:
                            if self.dts_badge_cache[filename]:
                                dts_tag = f"{highest_hd_audio}>AC3"
                        else:
                            # Not in cache, probe it asynchronously to prevent UI freeze
                            self.dts_badge_cache[filename] = False  # Default to false while probing

                            def _probe_badge(path=output_path, name=filename, tracks=audio_tracks):
                                if not path or not os.path.exists(path):
                                    return

                                try:
                                    ex_media = MediaProbe.probe_cached(path)
                                    is_t = False
                                    for ex_track in ex_media.tracks:
                                        lower_tags = {
                                            k.lower(): v for k, v in ex_track.tags.items()
                                        }
                                        if (
                                            "trackremux_id" in lower_tags
                                            and ex_track.codec_type == "audio"
                                            and ex_track.codec_name.lower() in ("ac3", "eac3")
                                        ):
                                            src_idx = int(lower_tags["trackremux_id"])
                                            if any(
                                                t.index == src_idx
                                                and t.codec_name.lower()
                                                in MediaConverter.HD_CODECS
                                                for t in tracks
                                            ):
                                                is_t = True
                                                break
                                    if is_t:
                                        self.dts_badge_cache[name] = True
                                except Exception:
                                    pass

                            threading.Thread(target=_probe_badge, daemon=True).start()

                # Format appropriately: DTS is 4 chars, DTS>AC3 is 7 chars.
                f_dts_tag = dts_tag.ljust(7)

                full_path = os.path.join(self.path, filename)
                q_status = queued_paths.get(full_path)

                attr_override = None
                if q_status == "running":
                    pct_str = ""
                    worker = getattr(self.app, "queue_worker", None)
                    active_task = worker.current_task if worker is not None else None
                    if worker is not None and active_task and active_task.media_file_dict.get("path") == full_path:
                        pct_str = f" {worker.percent}%"
                    track_info = f"[ {('RUNNING' + pct_str):^23} ]"
                    attr_override = curses.color_pair(3) | curses.A_BOLD
                elif q_status == "pending":
                    track_info = f"[ {'PENDING':^23} ]"
                    attr_override = curses.color_pair(3) | curses.A_DIM
                else:
                    # Ensure the total size of track_info is exactly 27 characters
                    track_info = f"[{len(audio_tracks):>2} aud: {f_dts_tag} {a_size_str:>8} ]"
                # Truncate and pad filename to exactly name_col_width
                display_filename = get_display_name(filename, name_col_width).ljust(name_col_width)

                # Language column exactly 15 chars
                lang_str = f"({langs[:13]})".ljust(15)

                # Size column exactly 10 chars
                sz_str = f"{size_str:>10}"

                # Compose line with exact spacing
                # 1(space) + 26(track) + 1(space) + name_col_width + 1(space) + 15(lang) + 2(space) + 10(size)
                # Note: `track_info` is exactly 26 chars long due to `DTS>AC3` (7 chars) + strict padding
                line = f" {track_info} {display_filename} {lang_str}  {sz_str}"

                # Draw the base line
                if idx == self.selected_idx:
                    draw_attr = attr
                    if attr_override:
                        # Keep bold/dim/etc but use selection color
                        draw_attr |= (attr_override & curses.A_ATTRIBUTES & ~curses.A_COLOR)
                else:
                    draw_attr = attr_override if attr_override else attr

                safe_addstr(
                    self.app.stdscr,
                    i + FILE_LIST_Y_OFFSET,
                    0,
                    line[: max(1, width - 1)].ljust(max(1, width - 1)),
                    draw_attr,
                )

                # Overwrite size with color if interesting
                if idx != self.selected_idx:
                    size_x = max(0, len(line) - 10)
                    if size_x + 10 <= width - 1:
                        if is_converted:
                            safe_addstr(
                                self.app.stdscr,
                                i + FILE_LIST_Y_OFFSET,
                                size_x,
                                sz_str,
                                curses.color_pair(2) | curses.A_BOLD,
                            )
                        elif is_temp:
                            safe_addstr(
                                self.app.stdscr,
                                i + FILE_LIST_Y_OFFSET,
                                size_x,
                                sz_str,
                                curses.color_pair(3) | curses.A_DIM,
                            )
                        elif has_converted:
                            safe_addstr(
                                self.app.stdscr, i + FILE_LIST_Y_OFFSET, size_x, sz_str, curses.color_pair(1)
                            )
                continue  # Skip the default addstr below
            elif media:
                size_mb = media.size_bytes / 1024 / 1024
                size_str = format_size(size_mb, precision=1)
                display_filename = get_display_name(filename, name_col_width)
                line = f" [ .. probing ..   ] {display_filename} {' ':17}  {size_str:>10}"
                if not attr & curses.color_pair(5):
                    attr |= curses.A_DIM
            else:
                line = f" [ ?? probing ??   ] {get_display_name(filename, name_col_width)}"
                if not attr & curses.color_pair(5):
                    attr |= curses.A_DIM

            safe_addstr(
                self.app.stdscr,
                i + FILE_LIST_Y_OFFSET,
                0,
                line[: max(1, width - 1)].ljust(max(1, width - 1)),
                attr,
            )

        self._draw_probe_error_banner(height, width, sorted_files, err_count, last_err)
        self._draw_footer(height, width)

        if self.confirming_quit:
            my_pid = os.getpid()
            active_tasks = [t for t in self.app.queue_manager.get_tasks() if t.status in ("pending", "running") and t.owner_pid == my_pid]
            count = len(active_tasks)

            msg1 = f" You have {count} active task(s) in the background queue. "
            msg2 = " Quitting will pause them. Resume next time? "
            msg3 = " [Y] Quit / [N] Cancel "

            desired_w = max(len(msg1), len(msg2), len(msg3)) + 4
            w, h, sy, sx = clamp_modal(height, width, desired_w, 5)

            for i in range(h):
                safe_addstr(self.app.stdscr, sy + i, sx, " " * w, curses.color_pair(3))

            safe_addstr(self.app.stdscr, sy + 1, sx + max(0, (w - len(msg1)) // 2), msg1[:w], curses.color_pair(3) | curses.A_BOLD)
            safe_addstr(self.app.stdscr, sy + 2, sx + max(0, (w - len(msg2)) // 2), msg2[:w], curses.color_pair(3))
            safe_addstr(self.app.stdscr, sy + 3, sx + max(0, (w - len(msg3)) // 2), msg3[:w], curses.color_pair(3) | curses.A_BOLD)

        self.app.stdscr.refresh()

        # Trigger prioritization for current view
        self._prioritize_visible()

    def _draw_probe_error_banner(self, height, width, sorted_files, err_count, last_err):
        """Show the active probe failure reason above the footer so errors aren't silent."""
        if height < 4 or width < 10:
            return

        selected_err = None
        if sorted_files and 0 <= self.selected_idx < len(sorted_files):
            sel_name = sorted_files[self.selected_idx]
            with self.metadata_lock:
                sel_media = self.metadata.get(sel_name)
            selected_err = getattr(sel_media, "probe_error", None)

        if selected_err:
            err_line = next((ln.strip() for ln in selected_err.splitlines() if ln.strip()), selected_err)
            msg = f" Probe error: {err_line}"
        elif err_count > 0:
            detail = ""
            if last_err:
                err_line = next((ln.strip() for ln in last_err.splitlines() if ln.strip()), last_err)
                detail = f": {err_line}"
            msg = f" {err_count} file(s) failed to probe{detail}"
        else:
            return

        max_len = max(1, width - 1)
        if len(msg) > max_len:
            msg = msg[: max(1, max_len - 3)] + "..."
        safe_addstr(self.app.stdscr, height - 2, 0, msg.ljust(max_len), curses.color_pair(4))

    def _build_footer_parts(self, width):
        """Return (left_text, right_text, x_pos) shared between rendering and mouse hitboxes."""
        mouse_status = "APP" if self.app.mouse_enabled else "TERM"
        filter_tag = " HD Aud" if self.dts_filter else " All"
        sort_footer = f" Sort: [N]ame, [S]ize, [T]racks, [A]ud Size | [D] Filter:{filter_tag} "

        quit_label = "Back" if self.back_view else "Quit"
        mouse_footer = f"[M] Mouse: {mouse_status}"
        batch_opt = "[B]atch | " if self.batches else ""
        action_footer = f"[?] Help | [ENTER] Open | {batch_opt}[V] Queue | [R]escan | [Q/ESC] {quit_label} "

        left_text = sort_footer[: max(1, width - 1)]
        right_text = f" {mouse_footer} | {action_footer}"
        x_pos = max(len(left_text) + 2, width - len(right_text) - 1)
        return left_text, right_text, x_pos

    def _draw_footer(self, height, width):
        left_text, right_text, x_pos = self._build_footer_parts(width)

        # Draw left-aligned sort section
        safe_addstr(self.app.stdscr, height - 1, 0, left_text, curses.color_pair(3))

        # Draw right-aligned action section
        if 0 < x_pos < width - 1:
            max_len = width - x_pos - 1
            if max_len > 0:
                safe_addstr(self.app.stdscr, height - 1, x_pos, right_text[:max_len], curses.color_pair(3))

        self.app.stdscr.refresh()

    def handle_input(self, key):
        height, width = self.app.stdscr.getmaxyx()
        sorted_files = self._get_filtered_items()
        list_height = max(1, height - 5)

        if self.searching:
            if key == KEY_ESC:
                self.searching = False
                self.search_query = ""
                self.selected_idx = 0
                self.scroll_idx = 0
            elif key == KEY_ENTER:
                self.searching = False
            elif key in (curses.KEY_BACKSPACE, 127, 8):
                self.search_query = self.search_query[:-1]
                self.selected_idx = 0
                self.scroll_idx = 0
            elif key >= 32 and not 256 <= key <= 511 and chr(key).isprintable():
                # 256-511 is the curses special-key range (arrows, mouse, ...);
                # everything else printable is text, incl. Cyrillic/CJK.
                self.search_query += chr(key)
                self.selected_idx = 0
                self.scroll_idx = 0
            return

        if key == ord("/"):
            self.searching = True
            return

        if self.confirming_quit:
            if key in (ord('y'), ord('Y'), KEY_ENTER):
                if self.app.mouse_enabled:
                    self.app.toggle_mouse()
                self.app.switch_view(None)
            elif key in (ord('n'), ord('N'), KEY_Q_LOWER, KEY_Q_UPPER, KEY_ESC, KEY_CTRL_C):
                self.confirming_quit = False
            return

        if key in (KEY_Q_LOWER, KEY_Q_UPPER, KEY_ESC, KEY_CTRL_C):
            if self.search_query and key == KEY_ESC:
                self.search_query = ""
                self.selected_idx = 0
                self.scroll_idx = 0
                return
            if self.back_view:
                self.app.switch_view(self.back_view)
            else:
                my_pid = os.getpid()
                active_tasks = [t for t in self.app.queue_manager.get_tasks() if t.status in ("pending", "running") and t.owner_pid == my_pid]
                if active_tasks and not self.confirming_quit:
                    self.confirming_quit = True
                    return

                if self.app.mouse_enabled:
                    self.app.toggle_mouse()
                self.app.switch_view(None)
        elif key in (KEY_M_LOWER, KEY_M_UPPER):
            self.app.toggle_mouse()
        elif key in (KEY_R_LOWER, KEY_R_UPPER):
            # Re-list the directory (added/removed files) and re-probe.
            threading.Thread(target=self._rescan_directory, daemon=True).start()
        elif key in (KEY_B_LOWER, KEY_B_UPPER):
            # Enter Batch Mode
            if self.batches:
                self.app.switch_view(BatchSelectorView(self.app, self))
        elif key in (KEY_N_LOWER, KEY_N_UPPER):
            if self.sort_mode == "name":
                self.sort_reverse = not self.sort_reverse
                self._persist_ui_state()
            else:
                self.sort_mode = "name"
                self.sort_reverse = False
            self._persist_ui_state()
        elif key in (KEY_S_LOWER, KEY_S_UPPER):
            if self.sort_mode == "size":
                self.sort_reverse = not self.sort_reverse
                self._persist_ui_state()
            else:
                self.sort_mode = "size"
                self.sort_reverse = True  # Default descending for size
            self._persist_ui_state()
        elif key in (KEY_T_LOWER, KEY_T_UPPER):
            if self.sort_mode == "tracks":
                self.sort_reverse = not self.sort_reverse
                self._persist_ui_state()
            else:
                self.sort_mode = "tracks"
                self.sort_reverse = True
            self._persist_ui_state()
        elif key in (KEY_A_LOWER, KEY_A_UPPER):
            if self.sort_mode == "audio_size":
                self.sort_reverse = not self.sort_reverse
                self._persist_ui_state()
            else:
                self.sort_mode = "audio_size"
                self.sort_reverse = True
            self._persist_ui_state()
        elif key in (KEY_D_LOWER, KEY_D_UPPER):
            self.dts_filter = not self.dts_filter
            self._persist_ui_state()
            # Reset selection so we don't point at an out-of-range index
            self.selected_idx = 0
            self.scroll_idx = 0
        elif key in (KEY_HELP, KEY_H_LOWER, KEY_H_UPPER):
            self.app.switch_view(HelpView(self.app, "FileExplorer", back_view=self))
        elif key in (KEY_V_LOWER, KEY_V_UPPER):
            from .queue_view import QueueView
            self.app.switch_view(QueueView(self.app, back_view=self))
        elif key == curses.KEY_UP:
            if self.selected_idx > 0:
                self.selected_idx -= 1
        elif key == curses.KEY_DOWN:
            if self.selected_idx < len(sorted_files) - 1:
                self.selected_idx += 1
        elif key == curses.KEY_PPAGE:  # Page Up
            self.selected_idx = max(0, self.selected_idx - list_height)
        elif key == curses.KEY_NPAGE:  # Page Down
            self.selected_idx = min(len(sorted_files) - 1, self.selected_idx + list_height)
        elif key == curses.KEY_HOME:
            self.selected_idx = 0
        elif key == curses.KEY_END:
            self.selected_idx = len(sorted_files) - 1
        elif key == curses.KEY_MOUSE:
            if not self.app.mouse_enabled:
                return
            try:
                _, mx, my, _, bstate = curses.getmouse()
                if bstate & curses.BUTTON_SHIFT:
                    return  # Ignore if shift is held to allow terminal selection

                # List starts at row FILE_LIST_Y_OFFSET.
                row_in_list = my - FILE_LIST_Y_OFFSET
                if 0 <= row_in_list < list_height:
                    target_idx = self.scroll_idx + row_in_list
                    if target_idx < len(sorted_files):
                        # Check for double-click first
                        if bstate & curses.BUTTON1_DOUBLE_CLICKED:
                            # Open file/directory on double click
                            filename = sorted_files[target_idx]
                            file_path = os.path.join(self.path, filename)

                            if filename in self.dirs:
                                # Enter directory
                                self.app.switch_view(
                                    FileExplorer(self.app, file_path, back_view=self)
                                )
                            else:
                                # Open file in editor
                                with self.metadata_lock:
                                    media = self.metadata.get(filename)
                                target = (
                                    media
                                    if media
                                    and getattr(media, "probed", False)
                                    and not getattr(media, "probe_error", None)
                                    else file_path
                                )
                                try:
                                    self.app.switch_view(TrackEditor(self.app, target, back_view=self))
                                except Exception as exc:
                                    with self.metadata_lock:
                                        self.last_probe_error = str(exc)
                        else:
                            # Single click - just select
                            self.selected_idx = target_idx

                # Footer buttons (row is height - 1)
                if my == height - 1:
                    sort_footer, right_text, right_start = self._build_footer_parts(width)

                    def find_button(text, search_string):
                        idx = search_string.find(text)
                        if idx != -1:
                            return idx, idx + len(text)
                        return None, None

                    buttons_left = [
                        ("[N]ame", KEY_N_LOWER),
                        ("[S]ize", KEY_S_LOWER),
                        ("[T]racks", KEY_T_LOWER),
                        ("[A]ud Size", KEY_A_LOWER),
                        ("[D]", KEY_D_LOWER),
                    ]

                    for button_text, key_code in buttons_left:
                        start, end = find_button(button_text, sort_footer)
                        if start is not None and start <= mx <= end:
                            self.handle_input(key_code)
                            return

                    buttons_right = [
                        ("[?]", KEY_HELP),
                        ("[M]", KEY_M_LOWER),
                        ("[B]atch", KEY_B_LOWER),
                        ("[ENTER]", KEY_ENTER),
                        ("[V] Queue", KEY_V_LOWER),
                        ("[R]escan", KEY_R_LOWER),
                        ("[Q/ESC]", KEY_Q_LOWER),
                    ]

                    for button_text, key_code in buttons_right:
                        start, end = find_button(button_text, right_text)
                        if start is not None:
                            abs_start = right_start + start
                            abs_end = right_start + end
                            if abs_start <= mx <= abs_end:
                                self.handle_input(key_code)
                                return

            except Exception:
                pass
        elif key == KEY_ENTER:  # Enter
            if sorted_files:
                filename = sorted_files[self.selected_idx]
                file_path = os.path.join(self.path, filename)
                if filename in self.dirs:
                    # Enter directory
                    self.app.switch_view(FileExplorer(self.app, file_path, back_view=self))
                else:
                    with self.metadata_lock:
                        media = self.metadata.get(filename)
                    target = (
                        media
                        if media
                        and getattr(media, "probed", False)
                        and not getattr(media, "probe_error", None)
                        else file_path
                    )
                    try:
                        self.app.switch_view(TrackEditor(self.app, target, back_view=self))
                    except Exception as exc:
                        with self.metadata_lock:
                            self.last_probe_error = str(exc)
