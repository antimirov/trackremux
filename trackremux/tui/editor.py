import copy
import curses
import os
import re
import threading
from typing import Optional

from ..core.batch import BatchDetector
from ..core.converter import MediaConverter
from ..core.donor import DonorAligner
from ..core.languages import LANGUAGE_MAP
from ..core.models import OutputMode
from ..core.preview import MediaPreview
from ..core.probe import MediaProbe
from .constants import (
    APP_TIMEOUT_MS,
    KEY_A_LOWER,
    KEY_A_UPPER,
    KEY_C_LOWER,
    KEY_C_UPPER,
    KEY_CTRL_C,
    KEY_ENTER,
    KEY_ESC,
    KEY_H_LOWER,
    KEY_H_UPPER,
    KEY_HELP,
    KEY_L_LOWER,
    KEY_L_UPPER,
    KEY_M_LOWER,
    KEY_M_UPPER,
    KEY_O_LOWER,
    KEY_O_UPPER,
    KEY_P_LOWER,
    KEY_P_UPPER,
    KEY_Q_LOWER,
    KEY_Q_UPPER,
    KEY_S_LOWER,
    KEY_S_UPPER,
    KEY_SPACE,
    KEY_V_LOWER,
    KEY_V_UPPER,
    PREVIEW_DURATION_SECONDS,
    SEEK_STEP_SECONDS,
    TRACK_EDITOR_INFO_HEIGHT,
    TRACK_LIST_Y_OFFSET,
)
from .formatters import format_duration, format_size
from .help import HelpView
from .progress import resolve_output_path
from .ui_helpers import clamp_modal, safe_addstr

_EXTERNAL_TRACK_DIR_TOKENS = {
    "sub",
    "subs",
    "subtitle",
    "subtitles",
    "audio",
    "sound",
    "track",
    "tracks",
    "dub",
    "dubs",
    "forced",
    "sdh",
    "commentary",
    "eng",
    "english",
    "rus",
    "russian",
    "ukr",
    "ukrainian",
    "jpn",
    "japanese",
    "fre",
    "fra",
    "french",
    "ger",
    "deu",
    "german",
    "spa",
    "spanish",
    "ita",
    "italian",
    "por",
    "portuguese",
    "pol",
    "polish",
    "kor",
    "korean",
    "chi",
    "zho",
    "chinese",
}


class TrackEditor:
    def __init__(self, app, file_path_or_media, back_view=None, batch_group=None):
        self.app = app
        self._needs_verify = False
        if hasattr(file_path_or_media, "path"):  # It's a MediaFile
            # Deep-copy so editor edits and external track scans never mutate explorer/scanner caches
            self.media_file = copy.deepcopy(file_path_or_media)
            self.file_path = self.media_file.path
            self._needs_verify = True
        else:
            self.file_path = file_path_or_media
            self.media_file = MediaProbe.probe_cached(file_path_or_media, verify_hash=True)
        self.back_view = back_view
        self.batch_group = batch_group
        self.selected_idx = 0
        self.scroll_idx = 0
        self.status_message = ""
        self.confirming_exit = False
        self.confirming_quit = False
        self.current_preview_time = 0.0
        self.previewing_subs = False
        self.preview_lines = []
        self.preview_scroll = 0

        # UI state flags for v0.7.0 overlays
        self.showing_output_dialog = False  # Output mode selection [O/M/L]
        self.showing_overwrite_warning = False  # Collision prompt
        self.showing_profile_overlay = False  # [P] Save profile overlay
        # Editable fields for profile overlay
        self._profile_keep = ", ".join(self.app.config.keep_langs)
        self._profile_discard = ", ".join(self.app.config.discard_langs)
        self._profile_prefer_ac3 = self.app.config.prefer_ac3_over_hd
        self._profile_discard_commentaries = self.app.config.discard_commentaries
        self._profile_discard_descriptions = self.app.config.discard_descriptions
        self._profile_discard_sdh = self.app.config.discard_sdh
        self._profile_field = 0  # 0=keep, 1=discard, 2=ac3, 3=comm, 4=desc, 5=sdh
        self._profile_cursor = len(self._profile_keep)
        self._profile_editing = False  # True when actively editing a text field
        self._profile_edit_backup = ""  # Backup for ESC discard
        self._profile_save_msg = ""  # Shown inside the overlay after saving
        # Donor overlay state
        self.showing_donor_overlay = False     # Donor Picker list
        self.showing_donor_track_picker = False  # Second overlay: pick tracks from donor
        self._donor_list: list[list] = []  # [[path, match_pct, confidence, offset], ...]
        self._donor_sel = 0                     # cursor in donor list
        self._donor_scroll = 0
        self._donor_computing = False           # True while alignment is running
        self._donor_offset: float = 0.0         # computed offset seconds
        self._donor_confidence: float = 0.0
        self._donor_chosen_path: str = ""       # path of confirmed donor
        self._donor_track_list: list = []  # audio tracks from donor
        self._donor_track_sel: set[int] = set()  # selected donor track indices
        self._donor_track_cursor = 0  # cursor in track picker
        self._donor_lock = threading.Lock()
        self._donor_gen = 0

        base_name = os.path.splitext(self.media_file.filename)[0]
        source_dir = os.path.dirname(os.path.abspath(self.file_path))
        dir_name = os.path.basename(os.path.normpath(source_dir))

        # Single-file output paths
        local_out = os.path.join(os.getcwd(), f"converted_{base_name}.mkv")
        remote_out = os.path.join(source_dir, f"converted_{base_name}.mkv")
        # Batch output paths
        batch_local = os.path.join(os.getcwd(), f"converted_{dir_name}", f"{base_name}.mkv")
        batch_remote = os.path.join(
            os.path.dirname(os.path.normpath(source_dir)),
            f"converted_{dir_name}",
            f"{base_name}.mkv",
        )

        self._source_dir = source_dir
        self._output_candidates = (local_out, remote_out, batch_local, batch_remote)
        self.output_name = local_out
        self._detected_existing_output: Optional[str] = None
        self._fs_writable: Optional[bool] = None

        # Protect media_file.tracks between _background_init thread and main UI thread
        self._tracks_lock = threading.RLock()
        self._user_modified = False
        self._preview_gen = 0
        self._output_status_gen = 0
        self._cached_output_mode = None
        self._cached_output_size_mb: Optional[float] = None
        self.convert_audio = self.app.settings.convert_audio

        # Check profile match for [A] hint (computed once on open)
        self._profile_candidates = self.app.config.matches(self.media_file)
        self._profile_applied = False  # True once [A] was used this file

        # Store initial state for change detection before starting background thread
        self.initial_state = self._snapshot_track_state()

        # These are slow on remote mounts, run them in a background thread
        self._init_done = False
        threading.Thread(target=self._background_init, daemon=True).start()

        # Show config parse warning or initial conditioning status if active
        if getattr(self.app.config, "load_error", None):
            self.status_message = " ⚠ config.toml parse error — using defaults "
        elif self.convert_audio:
            self.status_message = " HD Audio Conditioning (THD/DTS → EAC3/AC3) "

    def _guess_language(self, path):
        """Attempts to guess language from filename parts or directory names."""
        # Normalize path separators
        path = path.lower().replace("\\", "/")

        # Split into components (dirs + filename)
        # We process the whole path from the scan root down
        parts = path.replace("-", ".").replace("_", ".").split(".")

        # Also split by slash to get directory names as separate tokens
        # e.g. "Subs/Ukr/file.srt" -> "Subs", "Ukr", "file", "srt"
        path_tokens = []
        for p in path.split("/"):
            path_tokens.extend(p.replace("-", ".").replace("_", ".").split("."))

        # Merge parts and path_tokens
        all_tokens = set(parts + path_tokens)

        # Prioritize tokens that perform exact matches
        for token in all_tokens:
            if token in LANGUAGE_MAP:
                return LANGUAGE_MAP[token]
        return None

    def _get_short_source_name(self, external_path):
        """
        Returns a shortened display name for the external file.
        Uses longest common prefix to strip redundant info.
        """
        if not external_path:
            return ""

        fname = os.path.basename(external_path)
        base = os.path.splitext(self.media_file.filename)[0]

        # Use common prefix
        # Case insensitive check
        s1 = fname.lower()
        s2 = base.lower()

        # Manually find length of common prefix
        length = 0
        min_len = min(len(s1), len(s2))
        while length < min_len and s1[length] == s2[length]:
            length += 1

        if length > 5:  # Only strip if significant overlap
            shortened = fname[length:]
            # If starts with separator, strip it
            if shortened and shortened[0] in (".", "_", "-"):
                shortened = shortened[1:]

            # If result is empty or just extension, keep it descriptive?
            # e.g. "Movie.srt" -> "srt". Prefer "srt" or ".srt"
            if not shortened:
                shortened = os.path.splitext(fname)[1]

            return shortened

        # Fallback to standard truncation if no common prefix
        max_len = 30
        if len(fname) > max_len:
            return fname[: max_len - 3] + "..."
        return fname

    def _background_init(self):
        """Runs slow init tasks (verify hash, writability, output lookup, external scan) off the UI thread."""
        try:
            self._fs_writable = os.access(self._source_dir, os.W_OK)
        except OSError:
            self._fs_writable = None

        if self._needs_verify:
            try:
                verified = MediaProbe.ensure_verified(self.media_file)
                if verified is not self.media_file:
                    with self._tracks_lock:
                        if not self._user_modified:
                            self.media_file = verified
                            self._profile_candidates = self.app.config.matches(self.media_file)
                            self.initial_state = self._snapshot_track_state()
            except Exception as exc:
                self.status_message = f" ⚠ Verification failed: {exc} "

        existing_output = None
        for cand in self._output_candidates:
            try:
                if os.path.exists(cand):
                    existing_output = cand
                    break
            except OSError:
                continue
        self._detected_existing_output = existing_output
        if existing_output is not None:
            self.output_name = existing_output

        self._scan_external_tracks()
        if existing_output is not None and not self._user_modified:
            self._recognize_existing_output()
        self._refresh_output_status(
            mode=self.app.settings.output_mode,
            gen=self._output_status_gen,
        )

        # Sync the baseline state only if the user hasn't edited tracks yet
        with self._tracks_lock:
            if not self._user_modified:
                self.commit_changes()
        self._init_done = True

    def _schedule_output_status_refresh(self, mode):
        """Kick off an async output size refresh so draw() never blocks on remote mounts."""
        self._cached_output_mode = mode
        self._cached_output_size_mb = None
        self._output_status_gen += 1
        gen = self._output_status_gen
        threading.Thread(
            target=self._refresh_output_status,
            kwargs={"mode": mode, "gen": gen},
            daemon=True,
        ).start()

    def _refresh_output_status(self, mode=None, gen=None):
        """Cache target output size for the active OutputMode off the draw hot path."""
        if mode is None:
            mode = self.app.settings.output_mode
        resolved = resolve_output_path(self.media_file, mode)
        size_mb = None
        try:
            if mode != OutputMode.OVERWRITE and os.path.exists(resolved):
                size_mb = os.path.getsize(resolved) / 1024 / 1024
        except OSError:
            size_mb = None
        if gen is not None and gen != self._output_status_gen:
            return
        self._cached_output_mode = mode
        self._cached_output_size_mb = size_mb

    @staticmethod
    def _is_relevant_external_dir(dir_name: str, base_lower: str) -> bool:
        """Return True for subfolders that may hold external tracks for this media file."""
        if dir_name.startswith(".") or dir_name.startswith("converted_"):
            return False
        d_lower = dir_name.lower()
        if d_lower.startswith(base_lower) or (len(d_lower) >= 3 and base_lower.startswith(d_lower)):
            return True
        tokens = [tok for tok in re.split(r"[._\-\s()\[\]]+", d_lower) if tok]
        return any(tok in _EXTERNAL_TRACK_DIR_TOKENS for tok in tokens)

    def _scan_external_tracks(self):
        """Scans the directory RECURSIVELY for sibling audio and subtitle files and adds them."""
        # Common external extensions
        audio_exts = (".ac3", ".mka", ".dts", ".eac3", ".wav", ".flac", ".mp3", ".aac")
        sub_exts = (".srt", ".ass", ".sub", ".txt", ".vtt")

        directory = os.path.dirname(self.file_path)
        base_name = os.path.splitext(self.media_file.filename)[0]

        try:
            # Walk top-down
            # Limit depth? Walk is depth-first but we can limit logic.
            # Standard os.walk visits everything.
            # We assume user opens a movie folder which contains the structure.
            # Safety: limit complexity by counting.

            scanned_files = []

            # Use os.walk with depth limit logic manually
            root_depth = directory.rstrip(os.sep).count(os.sep)

            for root, dirs, files in os.walk(directory):
                # Calculate current depth
                current_depth = root.rstrip(os.sep).count(os.sep)
                if current_depth - root_depth > 2:  # Limit to 2 levels deep
                    dirs[:] = []  # Stop descending
                    continue
                if current_depth == root_depth:
                    base_lower = base_name.lower()
                    dirs[:] = [
                        d for d in dirs if self._is_relevant_external_dir(d, base_lower)
                    ]
                else:
                    dirs[:] = [
                        d
                        for d in dirs
                        if not d.startswith(".") and not d.startswith("converted_")
                    ]

                for f in files:
                    full = os.path.join(root, f)
                    if full == self.file_path:
                        continue
                    if f.startswith("converted_") or f.startswith("temp_"):
                        continue

                    scanned_files.append(full)

            # Sort files to ensure stable order
            for full in sorted(scanned_files):
                f = os.path.basename(full)
                is_audio = f.lower().endswith(audio_exts)
                is_sub = f.lower().endswith(sub_exts)

                if is_audio or is_sub:
                    base = base_name.lower()
                    fname_lower = f.lower()

                    # Mutual Prefix Matching:
                    # 1. Ext starts with Main (Standard: Movie.en.srt matches Movie.mkv)
                    # 2. Main starts with Ext (Tagged: Movie[EtHD].mkv matches Movie.srt)

                    matched = False

                    # Case 1: Ext starts with Main
                    if fname_lower.startswith(base):
                        rest = fname_lower[len(base) :]
                        if not rest or rest[0] in (".", "_", "-", " ", "[", "("):
                            matched = True

                    # Case 2: Main starts with Ext (only if Ext is reasonably long to avoid "The.srt" matching "The Matrix.mkv")
                    # We must compare stems, not full filename with extension
                    stem_lower = os.path.splitext(f)[0].lower()

                    if not matched and base.startswith(stem_lower):
                        # Ensure Ext is not too short (e.g. at least 3 chars)
                        if len(stem_lower) >= 3:
                            rest = base[len(stem_lower) :]
                            if not rest or rest[0] in (".", "_", "-", " ", "[", "("):
                                matched = True

                    if not matched:
                        continue

                    try:
                        # Probe it
                        ext_media = MediaProbe.probe_cached(full)

                        # Determine language from RELATIVE path (to include folder names)
                        rel_path = os.path.relpath(full, directory)
                        guessed_lang = self._guess_language(rel_path)

                        # Add its tracks
                        for t in ext_media.tracks:
                            # Only add relevant tracks (audio from aduio files, subs from sub files)
                            if (is_audio and t.codec_type == "audio") or (
                                is_sub and t.codec_type == "subtitle"
                            ):
                                t.source_path = full
                                t.enabled = False  # Default to disabled for external tracks

                                # Apply guessed language if track doesn't have one or if we want to override?
                                # Usually external files don't have metadata lang, so filename is king.
                                if guessed_lang:
                                    t.language = guessed_lang

                                with self._tracks_lock:
                                    dup = any(
                                        existing.source_path == t.source_path
                                        and existing.index == t.index
                                        for existing in self.media_file.tracks
                                    )
                                    if not dup:
                                        self.media_file.tracks.append(t)
                                        if self._user_modified:
                                            self.initial_state.append(self._track_state_tuple(t))
                    except Exception:
                        pass
        except Exception:
            pass

    def _recognize_existing_output(self):
        if not os.path.exists(self.output_name):
            return

        try:
            existing_media = MediaProbe.probe_cached(self.output_name)
            # Compute desired enabled states and donor additions locally before applying atomically
            with self._tracks_lock:
                if self._user_modified:
                    return
                source_tracks = list(self.media_file.tracks)

            matched_indices = []
            enabled_ids: set[int] = {id(t) for t in source_tracks if t.codec_type == "video"}
            new_donors: list = []
            want_convert_audio = False

            for ex in existing_media.tracks:
                if self._user_modified:
                    return
                # 1. Deterministic match using custom metadata tag
                lower_tags = {k.lower(): v for k, v in ex.tags.items()}
                if "trackremux_id" in lower_tags:
                    try:
                        src_idx = int(lower_tags["trackremux_id"])
                        matched_in_source = False
                        for src in source_tracks:
                            src_cmp_id = (
                                src.trackremux_id if src.trackremux_id is not None else src.index
                            )
                            if src_cmp_id == src_idx:
                                enabled_ids.add(id(src))
                                matched_indices.append(src.index)
                                matched_in_source = True
                                if (
                                    src.codec_type == "audio"
                                    and src.codec_name.lower() in MediaConverter.HD_CODECS
                                    and ex.codec_name.lower() in ("ac3", "eac3")
                                ):
                                    want_convert_audio = True
                                break

                        if not matched_in_source:
                            new_donor = ex
                            new_donor.source_path = self.output_name
                            new_donor.offset_seconds = 0.0
                            new_donor.trackremux_id = src_idx
                            new_donor.enabled = True
                            new_donors.append(new_donor)

                        continue
                    except ValueError:
                        pass

                # 2. Fallback heuristic match for older converted files without the tag
                for src in source_tracks:
                    if src.index in matched_indices:
                        continue

                    codec_match = src.codec_name == ex.codec_name
                    if not codec_match and src.codec_type == "audio" and ex.codec_type == "audio":
                        if (
                            src.codec_name.lower() in MediaConverter.HD_CODECS
                            and ex.codec_name.lower() in ("ac3", "eac3")
                        ):
                            codec_match = True

                    if (
                        src.codec_type == ex.codec_type
                        and src.language == ex.language
                        and codec_match
                    ):
                        if src.codec_type == "audio" and src.channels and ex.channels:
                            if src.channels != ex.channels:
                                continue

                        enabled_ids.add(id(src))
                        matched_indices.append(src.index)

                        if (
                            src.codec_type == "audio"
                            and src.codec_name.lower() in MediaConverter.HD_CODECS
                            and ex.codec_name.lower() in ("ac3", "eac3")
                        ):
                            want_convert_audio = True

                        break

            with self._tracks_lock:
                if self._user_modified:
                    return
                for track in self.media_file.tracks:
                    if track.codec_type != "video":
                        track.enabled = id(track) in enabled_ids
                for new_donor in new_donors:
                    insert_idx = len(self.media_file.tracks)
                    for i, track in enumerate(reversed(self.media_file.tracks)):
                        if track.codec_type == new_donor.codec_type:
                            insert_idx = len(self.media_file.tracks) - i
                            break
                    self.media_file.tracks.insert(insert_idx, new_donor)
                if want_convert_audio:
                    self.convert_audio = True

            size_str = format_size(os.path.getsize(self.output_name) / 1024 / 1024)
            self.status_message = f" Found existing output ({size_str}). Auto-restored selection. "
        except Exception as e:
            self.status_message = f" Error probing existing output: {e} "

    @staticmethod
    def _track_state_tuple(track):
        return (
            id(track),
            track.enabled,
            track.language,
            track.offset_seconds,
            track.source_path,
            track.trackremux_id,
        )

    def _snapshot_track_state(self):
        with self._tracks_lock:
            return [self._track_state_tuple(t) for t in self.media_file.tracks]

    def _restore_initial_state(self):
        with self._tracks_lock:
            track_map = {id(t): t for t in self.media_file.tracks}
            restored_tracks = []
            for tid, enabled, language, offset_seconds, _src, _tr_id in self.initial_state:
                t = track_map.get(tid)
                if t is not None:
                    t.enabled = enabled
                    t.language = language
                    t.offset_seconds = offset_seconds
                    restored_tracks.append(t)
            self.media_file.tracks = restored_tracks

    def _has_changes(self):
        return self._snapshot_track_state() != self.initial_state

    def commit_changes(self):
        """Syncs the initial state with the current state and clears confirmation flags."""
        self.initial_state = self._snapshot_track_state()
        self._user_modified = False
        self.confirming_exit = False

    def _active_owned_tasks(self):
        """Return active queue tasks owned by this process."""
        if not hasattr(self.app, "queue_manager"):
            return []
        my_pid = os.getpid()
        return [
            t
            for t in self.app.queue_manager.get_tasks()
            if t.status in ("pending", "running") and t.owner_pid == my_pid
        ]

    def _exit_or_confirm_quit(self):
        """Return to back_view, or prompt before quitting if background tasks are active."""
        if self.back_view:
            self.app.switch_view(self.back_view)
            return
        if self._active_owned_tasks():
            self.confirming_quit = True
            return
        self.app.switch_view(None)

    def draw(self):
        self.app.stdscr.erase()
        height, width = self.app.stdscr.getmaxyx()

        # Header
        self.app.stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        safe_addstr(self.app.stdscr, 0, 0, " " * width)

        if self.batch_group:
            label = " BATCH EDITING: "
            fname = f"{self.batch_group.name} ({self.batch_group.count} files) "
        else:
            label = " Editing: "
            fname = f"{self.media_file.filename} "

        full_header_len = len(label) + len(fname)

        if full_header_len < width - 20:
            start_x = (width - full_header_len) // 2
            safe_addstr(self.app.stdscr, 0, start_x, label, curses.color_pair(1) | curses.A_BOLD)
            safe_addstr(self.app.stdscr, 0, start_x + len(label), fname, curses.A_DIM)

        self.app.stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        # File Info & Output Info
        base_name = os.path.splitext(self.media_file.filename)[0]
        mode = self.app.settings.output_mode
        if self._cached_output_mode != mode:
            self._schedule_output_status_refresh(mode)

        if mode in (OutputMode.LOCAL, OutputMode.REMOTE):
            output_name = f"converted_{base_name}.mkv"
        else:  # OVERWRITE
            output_name = self.media_file.filename

        est_size_mb = MediaConverter.estimate_output_size(
            self.media_file, convert_audio=self.convert_audio
        ) / 1024 / 1024
        mode_tag = f"[{mode.value.upper()}] "
        target_info = (
            f" Output: {mode_tag}{output_name} | Est. file size: {format_size(est_size_mb)}"
        )

        if self._cached_output_size_mb is not None:
            target_info += f" (Actual: {format_size(self._cached_output_size_mb)})"

        dur_str = format_duration(self.media_file.duration)
        size_str = format_size(self.media_file.size_bytes / 1024 / 1024)
        info = f" Duration: {dur_str} | Size: {size_str} "
        safe_addstr(self.app.stdscr, 1, 0, info.center(width), curses.color_pair(2))

        safe_addstr(
            self.app.stdscr, 2, 0, target_info.center(width), curses.color_pair(3) | curses.A_BOLD
        )

        # Queue Status Override
        queue_banner = None
        if hasattr(self.app, "queue_manager"):
            for t in self.app.queue_manager.get_tasks():
                if t.status in ("pending", "running") and t.media_file_dict.get('path') == self.media_file.path:
                    worker = getattr(self.app, "queue_worker", None)
                    active_task = worker.current_task if worker is not None else None
                    if t.status == "running" and worker is not None and active_task is not None and active_task.id == t.id:
                        pct = worker.percent
                        queue_banner = f" ⚙ BACKGROUND PROCESSING: {pct}% "
                    else:
                        queue_banner = " ⏳ BACKGROUND PENDING "
                    break

        # Status Message or Queue Banner
        if queue_banner:
            safe_addstr(self.app.stdscr, 3, 0, queue_banner.center(width), curses.color_pair(3) | curses.A_REVERSE | curses.A_BOLD)
            if self.status_message:
                safe_addstr(self.app.stdscr, 4, 0, self.status_message.center(width), curses.color_pair(3))
        elif self.status_message:
            safe_addstr(self.app.stdscr, 3, 0, self.status_message.center(width), curses.color_pair(3))

        # Tracks List
        list_height = max(1, height - TRACK_EDITOR_INFO_HEIGHT)
        with self._tracks_lock:
            tracks = list(self.media_file.tracks)

        if self.selected_idx >= len(tracks):
            self.selected_idx = max(0, len(tracks) - 1)

        if self.selected_idx < self.scroll_idx:
            self.scroll_idx = self.selected_idx
        elif self.selected_idx >= self.scroll_idx + list_height:
            self.scroll_idx = self.selected_idx - list_height + 1

        visible_tracks = tracks[self.scroll_idx : self.scroll_idx + list_height]

        for i, track in enumerate(visible_tracks):
            idx = i + self.scroll_idx
            attr = curses.A_NORMAL

            check = "[X]" if track.enabled else "[ ]"
            prefix = "> " if idx == self.selected_idx else "  "

            track_size_str = ""
            if track.bit_rate:
                size_mb = (track.bit_rate * self.media_file.duration) / 8 / 1024 / 1024
                prefix_est = "~" if getattr(track, "bit_rate_is_estimated", False) else ""
                track_size_str = f"[{prefix_est}{format_size(size_mb, precision=1)}]"

            source_tag = ""
            if track.source_path:
                short_name = self._get_short_source_name(track.source_path)
                source_tag = f" | [EXT: {short_name} #{track.index}]"

            display_info = track.display_info

            if (
                self.convert_audio
                and track.enabled
                and track.codec_type == "audio"
                and track.codec_name.lower() in MediaConverter.HD_CODECS
            ):
                chain = MediaConverter.get_audio_fallback_chain(track)
                target_label = chain[0]["label"] if chain else "AC3"
                display_info += f"  [→ {target_label}]"

            line = f"{prefix}{check} Stream #{idx}: {track.codec_type.upper():<10} {track_size_str:>11}{source_tag} | {display_info}"

            if idx == self.selected_idx:
                attr = curses.color_pair(5)
            elif track.codec_type == "video":
                attr = curses.color_pair(1)
            elif not track.enabled:
                attr = curses.A_DIM

            safe_addstr(self.app.stdscr, i + TRACK_LIST_Y_OFFSET, 0, line[:width].ljust(width), attr)

        # Profile hint row (row height-2)
        if (
            self._profile_candidates
            and not self._profile_applied
            and not self.app.settings.profile_hint_dismissed
        ):
            parts = []
            if self.app.config.keep_langs:
                parts.append("keep: " + ", ".join(self.app.config.keep_langs))
            if self.app.config.discard_langs:
                parts.append("drop: " + ", ".join(self.app.config.discard_langs))
            hint = f" [A] Apply profile ({' | '.join(parts)}) "
            safe_addstr(
                self.app.stdscr, height - 2, 0, hint.center(width), curses.color_pair(2)
            )

        # Footer
        footer = self._build_footer(width)
        safe_addstr(
            self.app.stdscr, height - 1, 0, footer.center(max(1, width - 1)), curses.color_pair(3)
        )

        # Output Mode Dialog Overlay
        if self.showing_output_dialog:
            self._draw_output_dialog(height, width)

        # Overwrite Warning Dialog Overlay
        if self.showing_overwrite_warning:
            self._draw_overwrite_warning_dialog(height, width)

        # Profile Save Overlay
        if self.showing_profile_overlay:
            self._draw_profile_overlay(height, width)

        # Donor Overlay
        if self.showing_donor_overlay:
            self._draw_donor_overlay(height, width)

        # Donor Track Picker Overlay
        if self.showing_donor_track_picker:
            self._draw_donor_track_picker(height, width)

        # Confirmation Overlay
        if self.confirming_exit:
            mw, mh, my, mx = clamp_modal(height, width, 50, 7)
            for r in range(mh):
                safe_addstr(self.app.stdscr, my + r, mx, " " * mw, curses.color_pair(3))

            msg = " UNSAVED CHANGES DETECTED "
            safe_addstr(
                self.app.stdscr, my + 1, mx + max(0, (mw - len(msg)) // 2), msg[:mw], curses.color_pair(3) | curses.A_BOLD
            )

            opts = " [S]ave & Start   [Y] Save & Back   [N] Discard "
            safe_addstr(self.app.stdscr, my + min(4, mh - 1), mx + max(0, (mw - len(opts)) // 2), opts[:mw], curses.color_pair(5))

        # Active Background Tasks Quit Confirmation Overlay
        if self.confirming_quit:
            count = len(self._active_owned_tasks())
            msg1 = f" You have {count} active task(s) in the background queue. "
            msg2 = " Quitting will pause them. Resume next time? "
            msg3 = " [Y] Quit / [N] Cancel "
            mw, mh, my, mx = clamp_modal(height, width, max(len(msg1), len(msg2), len(msg3)) + 4, 5)
            for r in range(mh):
                safe_addstr(self.app.stdscr, my + r, mx, " " * mw, curses.color_pair(3))
            safe_addstr(self.app.stdscr, my + 1, mx + max(0, (mw - len(msg1)) // 2), msg1[:mw], curses.color_pair(3) | curses.A_BOLD)
            safe_addstr(self.app.stdscr, my + 2, mx + max(0, (mw - len(msg2)) // 2), msg2[:mw], curses.color_pair(3))
            safe_addstr(self.app.stdscr, my + 3, mx + max(0, (mw - len(msg3)) // 2), msg3[:mw], curses.color_pair(3) | curses.A_BOLD)

        # Subtitle Preview Overlay
        if self.previewing_subs and self.preview_lines:
            mw, mh, my, mx = clamp_modal(height, width, 80, 30)

            for r in range(mh):
                safe_addstr(self.app.stdscr, my + r, mx, " " * mw, curses.color_pair(3))

            title = " Subtitle Preview (First 2000 lines) "
            safe_addstr(
                self.app.stdscr, my, mx + max(0, (mw - len(title)) // 2), title[:mw], curses.color_pair(3) | curses.A_BOLD
            )

            content_h = max(1, mh - 2)
            for i in range(content_h):
                line_idx = self.preview_scroll + i
                if line_idx < len(self.preview_lines):
                    line = self.preview_lines[line_idx]
                    if len(line) > mw - 2:
                        line = line[: max(1, mw - 5)] + "..."
                    safe_addstr(self.app.stdscr, my + 1 + i, mx + 2, line[: max(1, mw - 2)], curses.color_pair(3))

            footer = " [UP/DOWN] Scroll | [ESC/ENTER] Close "
            safe_addstr(
                self.app.stdscr, my + mh - 1, mx + max(0, (mw - len(footer)) // 2), footer[:mw], curses.color_pair(3)
            )

        self.app.stdscr.refresh()

    def _build_footer(self, width):
        """Single source of truth for TrackEditor footer text and mouse hitboxes."""
        mouse_status = "APP" if self.app.mouse_enabled else "TERM"
        audio_tag = "DTS>AC3:On" if self.convert_audio else "DTS>AC3:Off"
        quit_label = "Back" if self.back_view else "Quit"

        if width < 110:
            return (
                f" [SPC] Tgl | [ENT] Play | [L] Lang | [S+↑/↓] Move"
                f" | [C] {audio_tag} | [D] Donor | [S] Save | [P] Prof | [M] {mouse_status} | [Q] {quit_label} "
            )
        return (
            f" [SPACE] Toggle | [ENTER] Play | [L] Lang | [Shift+↑/↓] Reorder"
            f" | [C] {audio_tag} | [D] Donor | [?] Help | [S] Save | [P] Profile | [M] Mouse:{mouse_status} | [Q/ESC] {quit_label} "
        )

    def handle_input(self, key):
        height, width = self.app.stdscr.getmaxyx()

        # Subtitle Preview Handling
        if self.previewing_subs:
            if key in (KEY_ESC, KEY_ENTER, ord("q"), ord("Q")):
                self.previewing_subs = False
                self.preview_lines = []
            elif key == curses.KEY_UP:
                if self.preview_scroll > 0:
                    self.preview_scroll -= 1
            elif key == curses.KEY_DOWN:
                if self.preview_scroll < len(self.preview_lines) - 1:
                    self.preview_scroll += 1
            elif key == curses.KEY_PPAGE:
                self.preview_scroll = max(0, self.preview_scroll - 10)
            elif key == curses.KEY_NPAGE:
                self.preview_scroll = max(
                    0, min(len(self.preview_lines) - 1, self.preview_scroll + 10)
                )
            return

        # Overlay dispatch: output mode dialog
        if self.showing_output_dialog:
            self._handle_output_dialog(key)
            return

        # Overlay dispatch: overwrite warning dialog
        if self.showing_overwrite_warning:
            self._handle_overwrite_warning_dialog(key)
            return

        # Overlay dispatch: profile save overlay
        if self.showing_profile_overlay:
            self._handle_profile_overlay(key)
            return

        # Overlay dispatch: donor track picker (inner)
        if self.showing_donor_track_picker:
            self._handle_donor_track_picker(key)
            return

        # Overlay dispatch: donor file picker (outer)
        if self.showing_donor_overlay:
            self._handle_donor_overlay(key)
            return

        if self.confirming_quit:
            if key in (ord("y"), ord("Y"), KEY_ENTER):
                MediaPreview.stop()
                self.confirming_quit = False
                self.app.switch_view(None)
            elif key in (ord("n"), ord("N"), KEY_Q_LOWER, KEY_Q_UPPER, KEY_ESC, KEY_CTRL_C):
                self.confirming_quit = False
            return

        if self.confirming_exit:
            if key in (ord("s"), ord("S")):
                # Start conversion — show output mode dialog if not yet chosen
                MediaPreview.stop()
                self.confirming_exit = False
                self._on_save_pressed()
            elif key in (ord("y"), ord("Y"), KEY_ENTER):
                # Just save and go back
                MediaPreview.stop()
                self.commit_changes()
                self._exit_or_confirm_quit()
            elif key in (ord("n"), ord("N")):
                # Restore initial state and go back
                MediaPreview.stop()
                self._restore_initial_state()
                self.confirming_exit = False
                self._exit_or_confirm_quit()
            elif key in (ord("c"), ord("C"), KEY_ESC):
                self.confirming_exit = False

            # Handle mouse in confirmation dialog
            if key == curses.KEY_MOUSE and self.app.mouse_enabled:
                try:
                    _, mx, my, _, _ = curses.getmouse()
                    mw, mh, y_box, x_box = clamp_modal(height, width, 50, 7)

                    dialog_opts = " [S]ave & Start   [Y] Save & Back   [N] Discard "
                    if my == y_box + 4:  # Options row
                        opt_start = x_box + (mw - len(dialog_opts)) // 2
                        rel_x = mx - opt_start

                        if 1 <= rel_x <= 15:  # [S]ave & Start
                            MediaPreview.stop()
                            self.confirming_exit = False
                            self._on_save_pressed()
                        elif 18 <= rel_x <= 32:  # [Y] Save & Back
                            self.status_message = " Saving selection... "
                            MediaPreview.stop()
                            self.commit_changes()
                            self._exit_or_confirm_quit()
                        elif 35 <= rel_x <= 45:  # [N] Discard
                            self.status_message = " Discarding changes... "
                            MediaPreview.stop()
                            self._restore_initial_state()
                            self.confirming_exit = False
                            self._exit_or_confirm_quit()
                except Exception:
                    pass
            return

        if key in (KEY_Q_LOWER, KEY_Q_UPPER, KEY_ESC, KEY_CTRL_C):
            if self._has_changes():
                self.confirming_exit = True
            else:
                MediaPreview.stop()
                self._exit_or_confirm_quit()
        elif key in (KEY_M_LOWER, KEY_M_UPPER):
            self.app.toggle_mouse()
        elif key == curses.KEY_MOUSE:
            if not self.app.mouse_enabled:
                return
            try:
                _, mx, my, _, _ = curses.getmouse()

                row_in_list = my - TRACK_LIST_Y_OFFSET
                list_height = height - TRACK_EDITOR_INFO_HEIGHT
                if 0 <= row_in_list < list_height:
                    target_idx = self.scroll_idx + row_in_list
                    if target_idx < len(self.media_file.tracks):
                        # Detect click on [X] or [ ] checkbox
                        # Line format: "> [X] Stream..." (2 chars prefix + 3 chars check)
                        # columns are 2, 3, 4 (0-indexed)
                        if 2 <= mx <= 4:
                            with self._tracks_lock:
                                track = self.media_file.tracks[target_idx]
                                if track.codec_type != "video":
                                    track.enabled = not track.enabled
                                    self._user_modified = True
                                else:
                                    self.status_message = " Video tracks cannot be disabled. "
                        else:
                            self.selected_idx = target_idx

                # Footer buttons (row is height - 1)
                if my == height - 1:
                    footer = self._build_footer(width)
                    footer_start = max(0, (width - len(footer)) // 2)
                    rel_x = mx - footer_start

                    def find_button(text):
                        idx = footer.find(text)
                        if idx != -1:
                            return idx, idx + len(text)
                        return None, None

                    shift_arrows = footer.find("[Shift+↑/↓]")
                    arrow_up, arrow_down = 7, 9
                    if shift_arrows == -1:
                        shift_arrows = footer.find("[S+↑/↓]")
                        arrow_up, arrow_down = 3, 5

                    if shift_arrows != -1:
                        if shift_arrows + arrow_up <= rel_x <= shift_arrows + arrow_up + 1:
                            self.handle_input(curses.KEY_SR)
                            return
                        elif shift_arrows + arrow_down <= rel_x <= shift_arrows + arrow_down + 1:
                            self.handle_input(curses.KEY_SF)
                            return

                    buttons = [
                        ("[SPACE]", KEY_SPACE),
                        ("[SPC]", KEY_SPACE),
                        ("[ENTER]", KEY_ENTER),
                        ("[ENT]", KEY_ENTER),
                        ("[L]", KEY_L_LOWER),
                        ("[C]", KEY_C_LOWER),
                        ("[D]", ord("d")),
                        ("[S]", KEY_S_LOWER),
                        ("[P]", KEY_P_LOWER),
                        ("[?]", KEY_HELP),
                        ("[M]", KEY_M_LOWER),
                        ("[Q/ESC]", KEY_Q_LOWER),
                        ("[Q]", KEY_Q_LOWER),
                    ]

                    for button_text, key_code in buttons:
                        start, end = find_button(button_text)
                        if start is not None and start <= rel_x <= end:
                            self.handle_input(key_code)
                            return
            except Exception:
                pass
        elif key == curses.KEY_UP:
            MediaPreview.stop()
            self.status_message = ""
            if self.selected_idx > 0:
                self.selected_idx -= 1
        elif key == curses.KEY_DOWN:
            MediaPreview.stop()
            self.status_message = ""
            if self.selected_idx < len(self.media_file.tracks) - 1:
                self.selected_idx += 1
        elif key == curses.KEY_PPAGE:  # Page Up
            self.selected_idx = max(0, self.selected_idx - (height - TRACK_EDITOR_INFO_HEIGHT))
        elif key == curses.KEY_NPAGE:  # Page Down
            if self.media_file.tracks:
                self.selected_idx = min(
                    len(self.media_file.tracks) - 1,
                    self.selected_idx + (height - TRACK_EDITOR_INFO_HEIGHT),
                )
        elif key in (KEY_HELP, KEY_H_LOWER, KEY_H_UPPER):
            self.app.switch_view(HelpView(self.app, "TrackEditor", back_view=self))
        elif key == curses.KEY_HOME:
            self.selected_idx = 0
        elif key == curses.KEY_END:
            if self.media_file.tracks:
                self.selected_idx = len(self.media_file.tracks) - 1
        elif key == KEY_SPACE:  # Space
            with self._tracks_lock:
                if not self.media_file.tracks or self.selected_idx >= len(self.media_file.tracks):
                    return
                track = self.media_file.tracks[self.selected_idx]
                if track.codec_type != "video":
                    track.enabled = not track.enabled
                    self._user_modified = True
                else:
                    self.status_message = " Video tracks cannot be disabled. "
        elif key == KEY_ENTER:  # Enter
            if not self.media_file.tracks:
                return
            self.current_preview_time = 0.0  # Reset seek on new track play
            self._play_current_track()
        elif key == curses.KEY_LEFT:
            if self.current_preview_time - SEEK_STEP_SECONDS >= 0:
                self.current_preview_time -= SEEK_STEP_SECONDS
            else:
                self.current_preview_time = 0
            self._play_current_track()
        elif key == curses.KEY_RIGHT:
            if self.current_preview_time + SEEK_STEP_SECONDS < self.media_file.duration:
                self.current_preview_time += SEEK_STEP_SECONDS
            self._play_current_track()
        elif key in (KEY_S_LOWER, KEY_S_UPPER):
            MediaPreview.stop()
            self._on_save_pressed()
        elif key in (KEY_C_LOWER, KEY_C_UPPER):
            self.convert_audio = not self.convert_audio
            self.app.settings.convert_audio = self.convert_audio
            tag = "HD/Lossless Audio Conditioning (FLAC/THD/DTS → EAC3/AC3)" if self.convert_audio else "Copy (no transcode)"
            self.status_message = f" Audio conditioning: {tag} "
        elif key in (KEY_P_LOWER, KEY_P_UPPER):
            MediaPreview.stop()
            self._profile_keep = ", ".join(self.app.config.keep_langs)
            self._profile_discard = ", ".join(self.app.config.discard_langs)
            self._profile_prefer_ac3 = self.app.config.prefer_ac3_over_hd
            self._profile_discard_commentaries = self.app.config.discard_commentaries
            self._profile_discard_descriptions = self.app.config.discard_descriptions
            self._profile_discard_sdh = self.app.config.discard_sdh
            self._profile_field = 0
            self._profile_editing = False
            self._profile_save_msg = ""
            self.showing_profile_overlay = True
        elif key in (KEY_O_LOWER, KEY_O_UPPER):
            MediaPreview.stop()
            # Shortcut: jump straight to output dialog
            self.showing_output_dialog = True
        elif key in (KEY_L_LOWER, KEY_L_UPPER):
            MediaPreview.stop()
            self._edit_language()
        elif key == curses.KEY_SR:  # Shift+Up - Move Up
            with self._tracks_lock:
                if self.selected_idx > 0 and self.selected_idx < len(self.media_file.tracks):
                    tracks = self.media_file.tracks
                    tracks[self.selected_idx], tracks[self.selected_idx - 1] = (
                        tracks[self.selected_idx - 1],
                        tracks[self.selected_idx],
                    )
                    self.selected_idx -= 1
                    self._user_modified = True
        elif key == curses.KEY_SF:  # Shift+Down - Move Down
            with self._tracks_lock:
                tracks = self.media_file.tracks
                if 0 <= self.selected_idx < len(tracks) - 1:
                    tracks[self.selected_idx], tracks[self.selected_idx + 1] = (
                        tracks[self.selected_idx + 1],
                        tracks[self.selected_idx],
                    )
                    self.selected_idx += 1
                    self._user_modified = True
        # [A] Apply profile hint
        elif key in (ord("a"), ord("A")):
            if (
                self._profile_candidates
                and not self._profile_applied
                and not self.app.settings.profile_hint_dismissed
            ):
                with self._tracks_lock:
                    self.app.config.apply_to(self.media_file)
                    self._user_modified = True
                self._profile_applied = True
                self._profile_candidates = []
                self.status_message = " Profile applied. "
            else:
                self.status_message = " No profile to apply. "
        # [V] Queue view
        elif key in (KEY_V_LOWER, KEY_V_UPPER):
            MediaPreview.stop()
            from .queue_view import QueueView
            self.app.switch_view(QueueView(self.app, back_view=self))
        # [D] Donor picker
        elif key in (ord("d"), ord("D")):
            MediaPreview.stop()
            with self._tracks_lock:
                if not self.media_file.tracks or self.selected_idx >= len(self.media_file.tracks):
                    self.status_message = " No tracks available. "
                    return
                track = self.media_file.tracks[self.selected_idx]
            if track.codec_type != "audio":
                self.status_message = " Select an audio track to use Donor import. "
            else:
                self._open_donor_overlay()

    def _on_save_pressed(self):
        """Called when [S] is pressed. Shows output mode dialog once per session."""
        if not self.app.settings.output_mode_chosen:
            self.showing_output_dialog = True
        else:
            self._start_conversion()

    def _start_conversion(self):
        """Commits changes, queues the task, and auto-starts the background worker."""
        self.commit_changes()

        import copy
        qm = self.app.queue_manager

        if self.batch_group:
            template_media = self.media_file
            batch_dir = os.path.dirname(os.path.abspath(self.batch_group.files[0].path))
            local_cwd = os.getcwd() if self.app.settings.output_mode == OutputMode.LOCAL else None
            added_count = 0
            for f in self.batch_group.files:
                if qm.has_pending_task(f.path):
                    continue
                f_clone = copy.deepcopy(f)
                BatchDetector.apply_template(template_media, f_clone)
                qm.add_task(
                    f_clone,
                    self.app.settings.output_mode,
                    self.convert_audio,
                    batch_dir=batch_dir,
                    local_cwd=local_cwd,
                )
                added_count += 1

            if added_count == 0:
                self.status_message = " Error: All files in this batch are already in the queue! "
                return

            self.status_message = f" Queued {added_count} items! Processing in background. "
        else:
            if qm.has_pending_task(self.media_file.path):
                self.status_message = " Error: This file is already in the queue! "
                return
            else:
                local_cwd = (
                    os.getcwd() if self.app.settings.output_mode == OutputMode.LOCAL else None
                )
                qm.add_task(
                    self.media_file,
                    self.app.settings.output_mode,
                    self.convert_audio,
                    local_cwd=local_cwd,
                )
                self.status_message = " Added to Queue! Processing in background. "

        # Auto-start worker if it's not running
        if hasattr(self.app, "queue_worker") and not self.app.queue_worker.is_running():
            self.app.queue_worker.start()

        if self.back_view:
            # Clear state and drop back to explorer
            self.app.switch_view(self.back_view)
        else:
            # Single-file mode: open QueueView instead of exiting the app
            from .queue_view import QueueView
            self.app.switch_view(QueueView(self.app, back_view=self))

    def _draw_output_dialog(self, height, width):
        """Draw the output-mode selection overlay with contextual output preview."""
        source_dir = self._source_dir
        fs_writable = self._fs_writable is not False
        base_name = os.path.splitext(self.media_file.filename)[0]
        dir_name = os.path.basename(os.path.normpath(source_dir))
        is_batch = self.batch_group is not None

        # Compute preview paths per mode
        if is_batch:
            local_preview = f"./converted_{dir_name}/"
            remote_preview = (
                f"…/{os.path.basename(os.path.dirname(source_dir))}/converted_{dir_name}/"
            )
            file_count = f" ({self.batch_group.count} files)"
        else:
            local_preview = f"./converted_{base_name}.mkv"
            remote_preview = f"…/{dir_name}/converted_{base_name}.mkv"
            file_count = ""

        overwrite_preview = f"…/{dir_name}/{self.media_file.filename}"

        lines = [
            "  [O] Overwrite ─ modify in-place",
            f"      → {overwrite_preview}",
        ]
        if not fs_writable:
            lines.append("      ⚠ Source filesystem is read-only!")
        lines += [
            "",
            f"  New converted_* will be created{file_count}:",
            "  [L] Local  ─ save to CWD",
            f"      → {local_preview}",
            "  [R] Remote ─ save next to source",
            f"      → {remote_preview}",
        ]
        if not fs_writable:
            lines.append("      ⚠ Source filesystem is read-only!")
        lines += [
            "",
            "  [ESC] Cancel",
        ]

        desired_w = max(56, max(len(ln) + 4 for ln in lines))
        mw, mh, my, mx = clamp_modal(height, width, desired_w, len(lines) + 3)
        for r in range(mh):
            safe_addstr(self.app.stdscr, my + r, mx, " " * mw, curses.color_pair(3))
        title = "─" * max(2, mw - 2)
        title_text = " Save As "
        tp = max(0, (len(title) - len(title_text)) // 2)
        title = title[:tp] + title_text + title[tp + len(title_text) :]
        safe_addstr(self.app.stdscr, my, mx + 1, title[: max(1, mw - 2)], curses.color_pair(3) | curses.A_BOLD)
        for i, ln in enumerate(lines):
            if i + 2 >= mh:
                break
            attr = curses.color_pair(3)
            if "⚠" in ln:
                attr = curses.color_pair(4)
            elif ln.strip().startswith("→"):
                attr = curses.A_DIM
            safe_addstr(self.app.stdscr, my + 2 + i, mx, ln[:mw], attr)

    def _handle_output_dialog(self, key):
        """Handle keypresses inside the output mode dialog."""
        if key in (KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER, ord("c"), ord("C")):
            self.showing_output_dialog = False
        elif key in (KEY_O_LOWER, KEY_O_UPPER):
            # Use background-cached writability and existing-output checks so Save As never blocks on SMB
            if self._fs_writable is False:
                self.status_message = " ⚠ Cannot overwrite: source filesystem is read-only! "
                self.showing_output_dialog = False
                return

            if self.batch_group is not None:
                all_queued = all(
                    self.app.queue_manager.has_pending_task(f.path) for f in self.batch_group.files
                )
            else:
                all_queued = self.app.queue_manager.has_pending_task(self.media_file.path)
            if all_queued:
                self.status_message = " Error: This file is already in the queue! "
                self.showing_output_dialog = False
                return

            self.residual_file_to_delete = self._detected_existing_output

            if self.residual_file_to_delete:
                self.showing_output_dialog = False
                self.showing_overwrite_warning = True
            else:
                self.app.settings.output_mode = OutputMode.OVERWRITE
                self.app.settings.output_mode_chosen = True
                self.showing_output_dialog = False
                self._start_conversion()
        elif key in (ord("r"), ord("R")):
            if self._fs_writable is False:
                self.status_message = " ⚠ Cannot save remotely: source filesystem is read-only! "
                self.showing_output_dialog = False
                return
            self.app.settings.output_mode = OutputMode.REMOTE
            self.app.settings.output_mode_chosen = True
            self.showing_output_dialog = False
            self._start_conversion()
        elif key in (KEY_L_LOWER, KEY_L_UPPER):
            self.app.settings.output_mode = OutputMode.LOCAL
            self.app.settings.output_mode_chosen = True
            self.showing_output_dialog = False
            self._start_conversion()

    def _draw_overwrite_warning_dialog(self, height, width):
        """Draw the warning dialog when choosing OVERWRITE while residual files exist."""
        mw, mh, my, mx = clamp_modal(height, width, 74, 8)
        for r in range(mh):
            safe_addstr(self.app.stdscr, my + r, mx, " " * mw, curses.color_pair(4))

        title = "─── Residual Output Found " + "─" * max(0, mw - 28)
        safe_addstr(self.app.stdscr, my, mx + 1, title[: max(1, mw - 2)], curses.color_pair(4) | curses.A_BOLD)

        residual_path = self.residual_file_to_delete or ""
        filename = os.path.basename(residual_path)
        lines = [
            "  A residual output file exists from a previous save:",
            f"  > {filename}",
            "  Delete this residual file to prevent workspace confusion?",
            "",
            "  [Y] Yes, Delete it | [N] No, Keep it | [ESC] Cancel",
        ]

        for i, ln in enumerate(lines):
            if i + 2 >= mh:
                break
            safe_addstr(self.app.stdscr, my + 2 + i, mx, ln[:mw], curses.color_pair(4) | curses.A_BOLD)

    def _handle_overwrite_warning_dialog(self, key):
        """Handle keypresses inside the overwrite residual warning dialog."""
        if key in (KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER, ord("c"), ord("C")):
            self.showing_overwrite_warning = False
            # Re-open the output dialog so they can pick something else
            self.showing_output_dialog = True
        elif key in (ord("y"), ord("Y"), KEY_ENTER):
            residual_path = self.residual_file_to_delete
            self.showing_overwrite_warning = False
            self.app.settings.output_mode = OutputMode.OVERWRITE
            self.app.settings.output_mode_chosen = True
            self._start_conversion()
            # Only delete residual after confirming overwrite job was actually queued
            if (
                residual_path
                and os.path.exists(residual_path)
                and self.app.queue_manager.has_pending_task(self.media_file.path)
            ):
                try:
                    os.remove(residual_path)
                except OSError:
                    pass
        elif key in (ord("n"), ord("N")):
            # Don't delete, just continue with overwrite
            self.showing_overwrite_warning = False
            self.app.settings.output_mode = OutputMode.OVERWRITE
            self.app.settings.output_mode_chosen = True
            self._start_conversion()

    def _draw_profile_overlay(self, height, width):
        """Draw the profile save overlay."""
        mw, mh, my, mx = clamp_modal(height, width, 58, 16)
        for r in range(mh):
            safe_addstr(self.app.stdscr, my + r, mx, " " * mw, curses.color_pair(3))
        title = "─── Save Default Profile " + "─" * max(0, mw - 27)
        safe_addstr(self.app.stdscr, my, mx + 1, title[: max(1, mw - 2)], curses.color_pair(3) | curses.A_BOLD)

        if self._profile_save_msg:
            safe_addstr(
                self.app.stdscr, my + 1, mx + 2, self._profile_save_msg[: max(1, mw - 4)], curses.color_pair(5)
            )

        label_w = min(24, max(12, mw - 12))
        val_w = max(4, mw - label_w - 4)

        ac3_val = "[yes]" if self._profile_prefer_ac3 else "[no] "
        comm_val = "[yes]" if self._profile_discard_commentaries else "[no] "
        desc_val = "[yes]" if self._profile_discard_descriptions else "[no] "
        sdh_val = "[yes]" if self._profile_discard_sdh else "[no] "
        fields = [
            ("Keep languages:", self._profile_keep),
            ("Discard languages:", self._profile_discard),
            ("Prefer AC3 over HD Aud:", ac3_val),
            ("Discard Commentaries:", comm_val),
            ("Discard Descriptions:", desc_val),
            ("Discard SDH Subs:", sdh_val),
        ]
        for i, (label, val) in enumerate(fields):
            row_y = my + 3 + i
            if row_y >= my + mh - 2:
                break
            is_active = self._profile_field == i
            attr = curses.color_pair(5) if is_active else curses.color_pair(3)
            safe_addstr(self.app.stdscr, row_y, mx, f"  {label:<{label_w}}"[:mw], attr)

            if is_active and i < 2 and self._profile_editing:
                text = val
                cursor_pos = min(self._profile_cursor, len(text))
                before = text[:cursor_pos]
                after = text[cursor_pos:]
                val_x = mx + 2 + label_w
                safe_addstr(self.app.stdscr, row_y, val_x, before[:val_w], attr)
                if cursor_pos < val_w:
                    cursor_ch = after[0] if after else " "
                    safe_addstr(
                        self.app.stdscr, row_y, val_x + len(before), cursor_ch, attr | curses.A_REVERSE
                    )
                    if after[1:]:
                        safe_addstr(
                            self.app.stdscr,
                            row_y,
                            val_x + len(before) + 1,
                            after[1:][: max(0, val_w - cursor_pos - 1)],
                            attr,
                        )
            else:
                safe_addstr(self.app.stdscr, row_y, mx + 2 + label_w, val[:val_w], attr)

        if self._profile_editing:
            ctx = "  [ENTER] Confirm | [ESC] Discard changes"
        elif self._profile_field in (0, 1):
            ctx = "  [ENTER] Edit (comma-separated, e.g. eng, fra)"
        else:
            ctx = "  [ENTER/SPACE] Toggle"
        if mh > 5:
            safe_addstr(self.app.stdscr, my + mh - 4, mx, ctx[:mw], curses.A_DIM)

        hint = "  [TAB/↑↓] Navigate | [ESC] Close"
        safe_addstr(self.app.stdscr, my + mh - 2, mx, hint[:mw], curses.color_pair(3))

    def _profile_get_text(self):
        """Return the current text field value for the active profile field."""
        return self._profile_keep if self._profile_field == 0 else self._profile_discard

    def _profile_set_text(self, val):
        """Set the current text field value for the active profile field."""
        if self._profile_field == 0:
            self._profile_keep = val
        else:
            self._profile_discard = val

    def _profile_save(self):
        """Save the current profile state to config."""
        self.app.config.keep_langs = [s.strip() for s in self._profile_keep.split(",") if s.strip()]
        self.app.config.discard_langs = [
            s.strip() for s in self._profile_discard.split(",") if s.strip()
        ]
        self.app.config.prefer_ac3_over_hd = self._profile_prefer_ac3
        self.app.config.discard_commentaries = self._profile_discard_commentaries
        self.app.config.discard_descriptions = self._profile_discard_descriptions
        self.app.config.discard_sdh = self._profile_discard_sdh
        self.app.config.save()
        from ..core.config import CONFIG_PATH

        display_path = CONFIG_PATH.replace(os.path.expanduser("~"), "~")
        self._profile_save_msg = f"✓ Saved to {display_path}"

    def _handle_profile_overlay(self, key):
        """Handle keypresses inside the profile overlay (NC/MC style)."""
        if self._profile_editing:
            # Currently editing a text field
            if key == KEY_ESC:
                # Discard changes to this field
                self._profile_set_text(self._profile_edit_backup)
                self._profile_editing = False
                self._profile_save_msg = ""
            elif key == KEY_ENTER:
                # Confirm edit and auto-save
                self._profile_editing = False
                self._profile_save()
            else:
                # Text editing keys
                text = self._profile_get_text()
                pos = min(self._profile_cursor, len(text))

                if key == curses.KEY_LEFT:
                    self._profile_cursor = max(0, pos - 1)
                elif key == curses.KEY_RIGHT:
                    self._profile_cursor = min(len(text), pos + 1)
                elif key == curses.KEY_HOME:
                    self._profile_cursor = 0
                elif key == curses.KEY_END:
                    self._profile_cursor = len(text)
                elif key in (curses.KEY_BACKSPACE, 127, 8):
                    if pos > 0:
                        self._profile_set_text(text[: pos - 1] + text[pos:])
                        self._profile_cursor = pos - 1
                elif key == curses.KEY_DC:
                    if pos < len(text):
                        self._profile_set_text(text[:pos] + text[pos + 1 :])
                elif 32 <= key <= 126:
                    ch = chr(key)
                    self._profile_set_text(text[:pos] + ch + text[pos:])
                    self._profile_cursor = pos + 1
            return

        # Not editing — navigation mode
        if key in (KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER, KEY_CTRL_C):
            self.showing_profile_overlay = False
        elif key in (curses.KEY_UP, curses.KEY_BTAB):
            self._profile_field = (self._profile_field - 1) % 6
        elif key in (curses.KEY_DOWN, ord("\t")):
            self._profile_field = (self._profile_field + 1) % 6
        elif key == KEY_ENTER:
            if self._profile_field == 2:
                # AC3 toggle
                self._profile_prefer_ac3 = not self._profile_prefer_ac3
                self._profile_save()
            elif self._profile_field == 3:
                # Commentary toggle
                self._profile_discard_commentaries = not self._profile_discard_commentaries
                self._profile_save()
            elif self._profile_field == 4:
                # Description toggle
                self._profile_discard_descriptions = not self._profile_discard_descriptions
                self._profile_save()
            elif self._profile_field == 5:
                # SDH toggle
                self._profile_discard_sdh = not self._profile_discard_sdh
                self._profile_save()
            else:
                # Text field: enter editing mode
                self._profile_editing = True
                self._profile_edit_backup = self._profile_get_text()
                self._profile_cursor = len(self._profile_get_text())
                self._profile_save_msg = ""
        elif self._profile_field >= 2 and key in (KEY_SPACE,):
            if self._profile_field == 2:
                self._profile_prefer_ac3 = not self._profile_prefer_ac3
            elif self._profile_field == 3:
                self._profile_discard_commentaries = not self._profile_discard_commentaries
            elif self._profile_field == 4:
                self._profile_discard_descriptions = not self._profile_discard_descriptions
            elif self._profile_field == 5:
                self._profile_discard_sdh = not self._profile_discard_sdh
            self._profile_save()

    def _edit_language(self):
        """Opens a simple prompt to edit the language of the selected track."""
        with self._tracks_lock:
            if not self.media_file.tracks or self.selected_idx >= len(self.media_file.tracks):
                self.status_message = " No tracks available. "
                return
            track = self.media_file.tracks[self.selected_idx]
        if track.codec_type == "video":
            self.status_message = " Cannot edit language for video tracks. "
            return

        height, width = self.app.stdscr.getmaxyx()
        user_input = ""
        try:
            curses.echo()
            curses.curs_set(1)
            self.app.stdscr.timeout(-1)  # Blocking input
            curses.flushinp()  # Clear buffer of any previous keys

            prompt = " Enter 3-letter language code (e.g. eng, ukr): "
            if height >= 2 and width > len(prompt) + 3:
                safe_addstr(
                    self.app.stdscr,
                    height - 2,
                    0,
                    prompt.ljust(width),
                    curses.color_pair(3) | curses.A_BOLD,
                )
                self.app.stdscr.refresh()
                user_input = self.app.stdscr.getstr(height - 2, len(prompt), 3).decode("utf-8")
            else:
                self.status_message = " Terminal too small to edit language. "
                return
        except Exception:
            user_input = ""
        finally:
            try:
                curses.noecho()
            except curses.error:
                pass
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            self.app.stdscr.timeout(APP_TIMEOUT_MS)  # Restore application timeout

        if user_input and len(user_input.strip()) == 3:
            track.language = user_input.strip().lower()
            self._user_modified = True
            self.status_message = f" Language set to '{track.language}' for track #{track.index} "
        else:
            self.status_message = " Invalid language code or cancelled. "

    def _show_subtitle_preview(self, path):
        """Reads the first few lines of a subtitle file and enables preview mode."""
        try:
            self.preview_lines = []
            with open(path, "rb") as f:
                # Read binary to check for null bytes
                content = f.read(4096)
                if b"\0" in content:
                    self.status_message = " Cannot preview binary file. "
                    return

                # Decode
                text = ""
                try:
                    text = content.decode("utf-8")
                except UnicodeDecodeError:
                    try:
                        text = content.decode("latin-1")
                    except Exception:
                        pass

                if not text:
                    self.status_message = " Empty or unreadable file. "
                    return

                self.preview_lines = text.splitlines()[:2000]  # Limit to 2000 lines
                self.previewing_subs = True
                self.preview_scroll = 0
                self.status_message = f" Previewing {os.path.basename(path)} "

        except Exception as e:
            self.status_message = f" Error reading file: {e} "

    def _start_async_preview(self, file_path: str, type_idx: int, start_time: float, label: str):
        """Extract audio snippet in a background thread so the TUI never freezes."""
        self._preview_gen += 1
        gen = self._preview_gen
        MediaPreview.stop()
        self.status_message = f" ⏳ Extracting {label}... "

        def _worker():
            wav_path = MediaPreview.extract_snippet(
                file_path,
                "audio",
                type_idx,
                start_time=start_time,
            )
            if gen != self._preview_gen:
                if wav_path and os.path.exists(wav_path):
                    try:
                        os.remove(wav_path)
                    except OSError:
                        pass
                return
            if wav_path:
                MediaPreview.play_snippet(wav_path)
                self.status_message = f" Playing {label} ({PREVIEW_DURATION_SECONDS}s snippet) "
            else:
                self.status_message = " Preview extraction failed! "

        threading.Thread(target=_worker, daemon=True).start()

    def _play_current_track(self):
        with self._tracks_lock:
            if not self.media_file.tracks or self.selected_idx >= len(self.media_file.tracks):
                return
            track = self.media_file.tracks[self.selected_idx]

        # New: Subtitle Preview
        if track.codec_type == "subtitle":
            if track.source_path:
                self._show_subtitle_preview(track.source_path)
            else:
                self.status_message = " Preview not supported for internal subtitles yet. "
            return

        if track.codec_type != "audio":
            return

        time_str = (
            f"{int(self.current_preview_time // 60):02d}:{int(self.current_preview_time % 60):02d}"
        )

        # Compute stream ordinal in original index order so Shift+UP/DOWN reordering never mis-maps preview
        type_idx = 0
        with self._tracks_lock:
            same_source_sorted = sorted(
                (
                    t
                    for t in self.media_file.tracks
                    if t.source_path == track.source_path and t.codec_type == track.codec_type
                ),
                key=lambda tr: tr.index,
            )
            for i, t in enumerate(same_source_sorted):
                if t is track:
                    type_idx = i
                    break

        self._start_async_preview(
            track.source_path or self.file_path,
            type_idx,
            self.current_preview_time,
            f"Track #{track.index} at {time_str}",
        )

    # ------------------------------------------------------------------
    # Donor overlay
    # ------------------------------------------------------------------

    def _open_donor_overlay(self):
        """Open the Donor Picker overlay, powered by the DonorCache on the app."""
        cache = getattr(self.app, "donor_cache", None)
        if cache is None:
            self.status_message = " Donor cache not available. "
            return

        donors = cache.get_donors(self.file_path, self.media_file.duration)
        if not donors:
            self.status_message = " No matching donor files found in this directory. "
            return

        self._donor_target_idx = self.selected_idx
        # List of [path, len_pct, sync_confidence, sync_offset]
        self._donor_list = [[d[0], d[1], None, 0.0] for d in donors]
        self._donor_sel = 0
        self._donor_scroll = 0
        self._donor_computing = False
        self._donor_bulk_computing = False
        self._donor_bulk_progress = (0, 0)
        self._donor_offset = 0.0
        self._donor_confidence = 0.0
        self.showing_donor_overlay = True

    def _draw_donor_overlay(self, height, width):
        """Donor File Picker overlay."""
        list_visible = max(1, min(len(self._donor_list), max(1, height // 2)))
        mw, mh, my, mx = clamp_modal(height, width, 80, list_visible + 6)
        list_visible = max(1, mh - 6)

        for r in range(mh):
            safe_addstr(self.app.stdscr, my + r, mx, " " * mw, curses.color_pair(3))

        title = "─── Donor File Picker (alternative release) "
        title += "─" * max(0, mw - len(title) - 2)
        safe_addstr(self.app.stdscr, my, mx + 1, title[: max(1, mw - 2)], curses.color_pair(3) | curses.A_BOLD)

        hint = "  [↑↓] Nav  [P] Prev  [A] Deep Analysis  [ENTER] Select  [ESC] Cancel"
        safe_addstr(self.app.stdscr, my + 1, mx, hint[:mw], curses.A_DIM)

        if getattr(self, "_donor_bulk_computing", False):
            spin = ["|", "/", "-", "\\"][int(__import__("time").time() * 4) % 4]
            done, total = self._donor_bulk_progress
            computing = f"  {spin} Analyzing donors {done}/{total}… (this may take a while)"
            safe_addstr(self.app.stdscr, my + 2, mx, computing[:mw], curses.color_pair(5))
        elif self._donor_computing:
            spin = ["|", "/", "-", "\\"][int(__import__("time").time() * 4) % 4]
            computing = f"  {spin} Computing sync offset… (this takes ~5s)"
            safe_addstr(self.app.stdscr, my + 2, mx, computing[:mw], curses.color_pair(5))
        elif self._donor_confidence > 0:
            sign = "+" if self._donor_offset >= 0 else ""
            conf_pct = int(self._donor_confidence * 100)
            result = f"  ✓ Offset: {sign}{self._donor_offset:.2f}s  Confidence: {conf_pct}%"
            safe_addstr(self.app.stdscr, my + 2, mx, result[:mw], curses.color_pair(5))
        else:
            safe_addstr(self.app.stdscr, my + 2, mx, " " * mw, curses.color_pair(3))

        # Ensure scroll window
        if self._donor_sel < self._donor_scroll:
            self._donor_scroll = self._donor_sel
        elif self._donor_sel >= self._donor_scroll + list_visible:
            self._donor_scroll = self._donor_sel - list_visible + 1

        with self._donor_lock:
            donor_snapshot = [list(item) for item in self._donor_list]

        for i in range(list_visible):
            idx = i + self._donor_scroll
            if idx >= len(donor_snapshot) or 3 + i >= mh - 1:
                break

            item = donor_snapshot[idx]
            dpath, dpct = item[0], item[1]
            conf = item[2] if len(item) > 2 else None

            fname = os.path.basename(dpath)
            is_sel = idx == self._donor_sel
            attr = curses.color_pair(5) if is_sel else curses.color_pair(3)
            prefix = "> " if is_sel else "  "

            length_tag = f"[Len: {dpct:.1f}%]"
            if conf is None:
                sync_tag = "[Sync:   ? ]"
            else:
                sync_tag = f"[Sync: {int(conf*100):>3}%]"

            line = f"{prefix}{length_tag} {sync_tag}  {fname}"
            safe_addstr(self.app.stdscr, my + 3 + i, mx, line[:mw], attr)

        footer = "  [ENTER] Confirm donor  [P] Preview  [Q/ESC] Cancel"
        safe_addstr(self.app.stdscr, my + mh - 1, mx, footer[:mw], curses.A_DIM)

    def _cancel_donor_work(self):
        """Invalidate any in-flight donor alignment threads and terminate active ffmpeg."""
        with self._donor_lock:
            self._donor_gen += 1
        self._donor_computing = False
        self._donor_bulk_computing = False
        DonorAligner.cancel_active()

    def _handle_donor_overlay(self, key):
        """Key handler for Donor File Picker."""
        if key in (KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER):
            self._cancel_donor_work()
            self.showing_donor_overlay = False
            return
        if self._donor_computing or getattr(self, "_donor_bulk_computing", False):
            return
        elif key == curses.KEY_UP and self._donor_sel > 0:
            self._donor_sel -= 1
        elif key == curses.KEY_DOWN and self._donor_sel < len(self._donor_list) - 1:
            self._donor_sel += 1
        elif key in (KEY_P_LOWER, KEY_P_UPPER):
            if not self._donor_list:
                return
            donor_path = self._donor_list[self._donor_sel][0]
            self._start_async_preview(donor_path, 0, 0.0, os.path.basename(donor_path))

        elif key in (KEY_A_LOWER, KEY_A_UPPER):
            if not self._donor_list:
                return
            with self._tracks_lock:
                if not (0 <= self._donor_target_idx < len(self.media_file.tracks)):
                    self.status_message = " Target track no longer available. "
                    return
                target_stream = self.media_file.tracks[self._donor_target_idx].index
            with self._donor_lock:
                self._donor_gen += 1
                gen = self._donor_gen
                items_snapshot = list(self._donor_list)
            self._donor_bulk_computing = True
            total = len(items_snapshot)
            self._donor_bulk_progress = (0, total)

            def _run_bulk_analysis():
                try:
                    media_a = self.media_file
                    env_a = DonorAligner._extract_envelope(media_a.path, target_stream)

                    for i, item in enumerate(items_snapshot):
                        if gen != self._donor_gen:
                            return
                        dpath, _dpct, conf, _off = item
                        if conf is not None:
                            self._donor_bulk_progress = (i + 1, total)
                            continue

                        try:
                            media_b = MediaProbe.probe_cached(dpath)
                            o, c = DonorAligner.align_best_track(
                                media_a.path, target_stream, dpath, media_b.tracks, env_a=env_a
                            )
                            if gen != self._donor_gen:
                                return
                            with self._donor_lock:
                                item[2] = c
                                item[3] = o
                        except Exception:
                            if gen != self._donor_gen:
                                return
                            with self._donor_lock:
                                item[2] = 0.0

                        self._donor_bulk_progress = (i + 1, total)

                    if gen == self._donor_gen:
                        with self._donor_lock:
                            self._donor_list.sort(
                                key=lambda x: (x[2] if x[2] is not None else -1.0, x[1]),
                                reverse=True,
                            )
                        self._donor_sel = 0
                        self._donor_scroll = 0
                finally:
                    if gen == self._donor_gen:
                        self._donor_bulk_computing = False

            threading.Thread(target=_run_bulk_analysis, daemon=True).start()

        elif key == KEY_ENTER:
            if not self._donor_list:
                return
            with self._donor_lock:
                if not (0 <= self._donor_sel < len(self._donor_list)):
                    return
                item = self._donor_list[self._donor_sel]
                donor_path = item[0]
                cached_conf = item[2]
                cached_offset = item[3]
                self._donor_gen += 1
                gen = self._donor_gen
            with self._tracks_lock:
                if not (0 <= self._donor_target_idx < len(self.media_file.tracks)):
                    self.status_message = " Target track no longer available. "
                    return
                target_stream = self.media_file.tracks[self._donor_target_idx].index

            self._donor_chosen_path = donor_path
            self._donor_track_list = []
            self._donor_track_sel = set()
            self._donor_track_cursor = 0
            self._donor_computing = True
            self._donor_offset = cached_offset if cached_conf is not None else 0.0
            self._donor_confidence = cached_conf if cached_conf is not None else 0.0

            def _run_alignment():
                ok = False
                try:
                    media_a = self.media_file
                    media_b = MediaProbe.probe_cached(donor_path)
                    if gen != self._donor_gen:
                        return

                    if cached_conf is None:
                        off, conf = DonorAligner.align_best_track(
                            media_a.path, target_stream, donor_path, media_b.tracks
                        )
                        if gen != self._donor_gen:
                            return
                        self._donor_offset = off
                        self._donor_confidence = conf
                        # Write back onto the captured item, never live cursor _donor_sel
                        with self._donor_lock:
                            item[2] = conf
                            item[3] = off

                    self._donor_track_list = [t for t in media_b.tracks if t.codec_type == "audio"]
                    self._donor_track_sel = set()
                    self._donor_track_cursor = 0
                    ok = True
                except Exception as exc:
                    if gen == self._donor_gen:
                        self.status_message = f" Donor probe/align failed: {exc} "
                finally:
                    if gen == self._donor_gen:
                        self._donor_computing = False
                        if ok and self.showing_donor_overlay:
                            self.showing_donor_overlay = False
                            self.showing_donor_track_picker = True

            threading.Thread(target=_run_alignment, daemon=True).start()

    def _draw_donor_track_picker(self, height, width):
        """Second overlay: pick which tracks to import from the donor."""
        list_visible = max(1, min(max(len(self._donor_track_list), 1), max(1, height // 2)))
        mw, mh, my, mx = clamp_modal(height, width, 82, list_visible + 7)

        for r in range(mh):
            safe_addstr(self.app.stdscr, my + r, mx, " " * mw, curses.color_pair(3))

        title = "─── Import Tracks from Donor "
        title += "─" * max(0, mw - len(title) - 2)
        safe_addstr(self.app.stdscr, my, mx + 1, title[: max(1, mw - 2)], curses.color_pair(3) | curses.A_BOLD)

        if self._donor_computing:
            spin = ["|", "/", "-", "\\"][int(__import__("time").time() * 4) % 4]
            safe_addstr(
                self.app.stdscr, my + 1, mx, f"  {spin} Computing sync offset…"[:mw], curses.color_pair(5)
            )
        else:
            sign = "+" if self._donor_offset >= 0 else ""
            conf_pct = int(self._donor_confidence * 100)
            warn = " ⚠ Low confidence" if self._donor_confidence < 0.6 else ""
            sync_str = f"  Sync offset: {sign}{self._donor_offset:.2f}s  Confidence: {conf_pct}%{warn}"
            attr = curses.color_pair(4) if self._donor_confidence < 0.6 else curses.color_pair(5)
            safe_addstr(self.app.stdscr, my + 1, mx, sync_str[:mw], attr)

        donor_name = os.path.basename(self._donor_chosen_path)
        safe_addstr(
            self.app.stdscr, my + 2, mx, f"  Donor: {donor_name}"[:mw], curses.A_DIM
        )

        hint = "  [↑↓] Navigate  [SPACE] Toggle  [ENTER] Import selected  [Q/ESC] Cancel"
        safe_addstr(self.app.stdscr, my + 3, mx, hint[:mw], curses.A_DIM)

        if not self._donor_track_list:
            safe_addstr(self.app.stdscr, my + 4, mx, "  (No audio tracks in donor file)"[:mw], curses.color_pair(3))
        else:
            for i, track in enumerate(self._donor_track_list):
                if 4 + i >= mh - 1:
                    break
                is_cursor = i == self._donor_track_cursor
                is_checked = i in self._donor_track_sel
                check = "[X]" if is_checked else "[ ]"
                prefix = "> " if is_cursor else "  "
                attr = curses.color_pair(5) if is_cursor else curses.color_pair(3)
                info = track.display_info
                line = f"{prefix}{check} Stream #{track.index}: {info}"
                safe_addstr(self.app.stdscr, my + 4 + i, mx, line[:mw], attr)

        footer = "  [ENTER] Import selected  [Q/ESC] Cancel"
        safe_addstr(self.app.stdscr, my + mh - 1, mx, footer[:mw], curses.A_DIM)

    def _handle_donor_track_picker(self, key):
        """Key handler for Donor Track Picker."""
        if self._donor_computing:
            return  # Wait for alignment to finish

        if key in (KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER):
            self.showing_donor_track_picker = False
            return
        elif key == curses.KEY_UP and self._donor_track_cursor > 0:
            self._donor_track_cursor -= 1
        elif key == curses.KEY_DOWN and self._donor_track_cursor < len(self._donor_track_list) - 1:
            self._donor_track_cursor += 1
        elif key == KEY_SPACE:
            # Toggle selection (guard against empty donor track list)
            idx = self._donor_track_cursor
            if not self._donor_track_list or not (0 <= idx < len(self._donor_track_list)):
                return
            if idx in self._donor_track_sel:
                self._donor_track_sel.discard(idx)
            else:
                self._donor_track_sel.add(idx)
        elif key == KEY_ENTER:
            valid_sel = [
                i for i in sorted(self._donor_track_sel) if 0 <= i < len(self._donor_track_list)
            ]
            if not valid_sel:
                self.status_message = " No tracks selected. Use SPACE to select. "
                return
            imported = 0
            for i in valid_sel:
                src_track = self._donor_track_list[i]
                src_track.source_path = self._donor_chosen_path
                src_track.offset_seconds = self._donor_offset
                src_track.enabled = True
                # Give a fresh ID for the output metadata so it doesn't clash with existing tracks
                # but keep the original src_track.index intact for accurate FFmpeg mapping
                existing_max = max((t.trackremux_id if t.trackremux_id is not None else t.index for t in self.media_file.tracks), default=-1)
                src_track.trackremux_id = existing_max + 1 + imported
                with self._tracks_lock:
                    self.media_file.tracks.append(src_track)
                    self._user_modified = True
                imported += 1

            sign = "+" if self._donor_offset >= 0 else ""
            self.status_message = (
                f" Imported {imported} track(s) from donor "
                f"(offset {sign}{self._donor_offset:.2f}s applied). Press [S] to save. "
            )
            self.showing_donor_track_picker = False
