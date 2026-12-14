import curses
import os
import threading


from ..core.converter import MediaConverter
from ..core.donor import DonorAligner
from ..core.languages import LANGUAGE_MAP
from ..core.models import OutputMode
from ..core.preview import MediaPreview
from ..core.probe import MediaProbe
from .batch_progress import BatchProgressView
from .constants import (
    APP_TIMEOUT_MS,
    KEY_HELP,
    KEY_H_LOWER,
    KEY_H_UPPER,
    KEY_A_LOWER,
    KEY_A_UPPER,
    KEY_C_LOWER,
    KEY_C_UPPER,
    KEY_ENTER,
    KEY_ESC,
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
    KEY_CTRL_C,
)
from .formatters import format_duration, format_size
from .help import HelpView
from .progress import ProgressView


class TrackEditor:
    def __init__(self, app, file_path_or_media, back_view=None, batch_group=None):
        self.app = app
        if hasattr(file_path_or_media, "path"):  # It's a MediaFile
            self.media_file = MediaProbe.ensure_verified(file_path_or_media)
            self.file_path = self.media_file.path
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
        self._donor_list: list[tuple[str, float]] = []  # [(path, match_pct), ...]
        self._donor_sel = 0                     # cursor in donor list
        self._donor_scroll = 0
        self._donor_computing = False           # True while alignment is running
        self._donor_offset: float = 0.0         # computed offset seconds
        self._donor_confidence: float = 0.0
        self._donor_chosen_path: str = ""       # path of confirmed donor
        self._donor_track_list: list = []       # audio tracks from donor
        self._donor_track_sel: set[int] = set() # selected donor track indices
        self._donor_track_cursor = 0            # cursor in track picker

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

        self.output_name = local_out
        if os.path.exists(local_out):
            self.output_name = local_out
        elif os.path.exists(remote_out):
            self.output_name = remote_out
        elif os.path.exists(batch_local):
            self.output_name = batch_local
        elif os.path.exists(batch_remote):
            self.output_name = batch_remote

        # Protect media_file.tracks between _background_init thread and main UI thread
        self._tracks_lock = threading.RLock()
        self._user_modified = False

        # Check profile match for [A] hint (computed once on open)
        self._profile_candidates = self.app.config.matches(self.media_file)
        self._profile_applied = False  # True once [A] was used this file

        # Store initial state for change detection before starting background thread
        self.initial_state = self._snapshot_track_state()

        # These are slow on remote mounts, run them in a background thread
        self._init_done = False
        threading.Thread(target=self._background_init, daemon=True).start()

        # Show initial conditioning status if active
        if self.app.settings.convert_audio:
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

        # Merge parts and path_tokens
        all_tokens = set(parts + path_tokens)

        # Prioritize tokens that perform exact matches
        for token in all_tokens:
            if token in LANGUAGE_MAP:
                return LANGUAGE_MAP[token]
        return None

        return display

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
        """Runs slow init tasks (external track scan + existing output recognition) in background."""
        self._scan_external_tracks()
        if not self._user_modified:
            self._recognize_existing_output()

        # Sync the baseline state only if the user hasn't edited tracks yet
        with self._tracks_lock:
            if not self._user_modified:
                self.commit_changes()
        self._init_done = True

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
                                    self.media_file.tracks.append(t)
                                    if self._user_modified:
                                        self.initial_state.append(self._track_state_tuple(t))
                    except:
                        pass
        except:
            pass

    def _recognize_existing_output(self):
        if not os.path.exists(self.output_name):
            return

        try:
            existing_media = MediaProbe.probe_cached(self.output_name)
            # Match streams greedily by type and language
            # We assume order is preserved (source stream #1 comes before #2)
            matched_indices = []

            # Reset all tracks to disabled first if an existing file exists
            # so we only enable what's in it. EXCEPT VIDEO which is always enabled.
            for track in self.media_file.tracks:
                if track.codec_type != "video":
                    track.enabled = False

            # For each stream in existing output, find the best match in source
            source_tracks = list(self.media_file.tracks)

            for ex in existing_media.tracks:
                # 1. Deterministic match using custom metadata tag
                # Make tags lookup case-insensitive as MKV/ffmpeg may uppercase it
                lower_tags = {k.lower(): v for k, v in ex.tags.items()}
                if "trackremux_id" in lower_tags:
                    try:
                        src_idx = int(lower_tags["trackremux_id"])
                        matched_in_source = False
                        for src in source_tracks:
                            src_cmp_id = src.trackremux_id if src.trackremux_id is not None else src.index
                            if src_cmp_id == src_idx:
                                src.enabled = True
                                matched_indices.append(src.index)
                                matched_in_source = True
                                # Detect if this track was transcoded from DTS to AC3 to auto-enable the UI toggle
                                if (
                                    src.codec_type == "audio"
                                    and src.codec_name.lower() in MediaConverter.HD_CODECS
                                    and ex.codec_name.lower() == "ac3"
                                ):
                                    self.app.settings.convert_audio = True
                                break
                        
                        if not matched_in_source:
                            # This must be a donor track that was injected previously!
                            # Let's import it straight from the converted file.
                            new_donor = ex
                            new_donor.source_path = self.output_name
                            new_donor.offset_seconds = 0.0  # Already synced in the converted file
                            new_donor.trackremux_id = src_idx
                            new_donor.enabled = True
                            
                            # Insert it cleanly after the last track of the same type rather than at the bottom
                            with self._tracks_lock:
                                insert_idx = len(self.media_file.tracks)
                                for i, track in enumerate(reversed(self.media_file.tracks)):
                                    if track.codec_type == new_donor.codec_type:
                                        insert_idx = len(self.media_file.tracks) - i
                                        break
                                self.media_file.tracks.insert(insert_idx, new_donor)

                        continue  # Move to next output track
                    except ValueError:
                        pass

                # 2. Fallback heuristic match for older converted files without the tag
                for src in source_tracks:
                    if src.index in matched_indices:
                        continue

                    # Determine if codecs match (allowing for DTS->AC3 converted audio)
                    codec_match = src.codec_name == ex.codec_name
                    if not codec_match and src.codec_type == "audio" and ex.codec_type == "audio":
                        if (
                            src.codec_name.lower() in MediaConverter.HD_CODECS
                            and ex.codec_name.lower() == "ac3"
                        ):
                            codec_match = True

                    # Basic matching: type, language, codec
                    if (
                        src.codec_type == ex.codec_type
                        and src.language == ex.language
                        and codec_match
                    ):
                        # For audio, channel counts help disambiguate identical-language tracks
                        if src.codec_type == "audio" and src.channels and ex.channels:
                            if src.channels != ex.channels:
                                continue

                        src.enabled = True
                        matched_indices.append(src.index)

                        # Detect if this track was transcoded from DTS to AC3 to auto-enable the UI toggle
                        if (
                            src.codec_type == "audio"
                            and src.codec_name.lower() in MediaConverter.HD_CODECS
                            and ex.codec_name.lower() == "ac3"
                        ):
                            self.app.settings.convert_audio = True

                        break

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
        self.app.stdscr.addstr(0, 0, " " * width)  # Clear the line

        if self.batch_group:
            label = " BATCH EDITING: "
            fname = f"{self.batch_group.name} ({self.batch_group.count} files) "
        else:
            label = " Editing: "
            fname = f"{self.media_file.filename} "

        full_header_len = len(label) + len(fname)

        if full_header_len < width - 20:
            start_x = (width - full_header_len) // 2
            self.app.stdscr.addstr(0, start_x, label, curses.color_pair(1) | curses.A_BOLD)
            self.app.stdscr.addstr(0, start_x + len(label), fname, curses.A_DIM)

        self.app.stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        # File Info & Output Info
        base_name = os.path.splitext(self.media_file.filename)[0]
        mode = self.app.settings.output_mode
        if mode == OutputMode.LOCAL:
            output_name = f"converted_{base_name}.mkv"
        elif mode == OutputMode.REMOTE:
            output_name = f"converted_{base_name}.mkv"
        else:  # OVERWRITE
            output_name = self.media_file.filename
        existing_exists = os.path.exists(output_name)

        est_size_mb = MediaConverter.estimate_output_size(
            self.media_file, convert_audio=self.app.settings.convert_audio
        ) / 1024 / 1024
        mode_tag = f"[{mode.value.upper()}] "
        target_info = (
            f" Output: {mode_tag}{output_name} | Est. file size: {format_size(est_size_mb)}"
        )

        if existing_exists:
            actual_size_mb = os.path.getsize(output_name) / 1024 / 1024
            target_info += f" (Actual: {format_size(actual_size_mb)})"

        dur_str = format_duration(self.media_file.duration)
        size_str = format_size(self.media_file.size_bytes / 1024 / 1024)
        info = f" Duration: {dur_str} | Size: {size_str} "
        self.app.stdscr.addstr(1, 0, info.center(width), curses.color_pair(2))

        self.app.stdscr.addstr(
            2, 0, target_info.center(width), curses.color_pair(3) | curses.A_BOLD
        )

        # Queue Status Override
        queue_banner = None
        if hasattr(self.app, "queue_manager"):
            for t in self.app.queue_manager.get_tasks():
                if t.status in ("pending", "running") and t.media_file_dict.get('path') == self.media_file.path:
                    if t.status == "running" and hasattr(self.app, "queue_worker") and self.app.queue_worker.current_task and self.app.queue_worker.current_task.id == t.id:
                        pct = self.app.queue_worker.percent
                        queue_banner = f" ⚙ BACKGROUND PROCESSING: {pct}% "
                    else:
                        queue_banner = f" ⏳ BACKGROUND PENDING "
                    break

        # Status Message or Queue Banner
        if queue_banner:
            self.app.stdscr.addstr(3, 0, queue_banner.center(width), curses.color_pair(3) | curses.A_REVERSE | curses.A_BOLD)
            if self.status_message:
                self.app.stdscr.addstr(4, 0, self.status_message.center(width), curses.color_pair(3))
        elif self.status_message:
            self.app.stdscr.addstr(3, 0, self.status_message.center(width), curses.color_pair(3))

        # Tracks List
        list_height = height - TRACK_EDITOR_INFO_HEIGHT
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

            # Per-track size estimation
            track_size_str = ""
            if track.bit_rate:
                size_mb = (track.bit_rate * self.media_file.duration) / 8 / 1024 / 1024
                prefix_est = "~" if getattr(track, "bit_rate_is_estimated", False) else ""
                track_size_str = f"[{prefix_est}{format_size(size_mb, precision=1)}]"

            source_tag = ""
            if track.source_path:
                short_name = self._get_short_source_name(track.source_path)
                # Ensure there is a separator before the external source tag
                source_tag = f" | [EXT: {short_name} #{track.index}]"

            # Truncate source tag if too long?
            # Max width logic?
            # For now, let it be.

            display_info = track.display_info

            # Give visual feedback showing the actual target codec from the fallback chain
            if (
                self.app.settings.convert_audio
                and track.enabled
                and track.codec_type == "audio"
                and track.codec_name.lower() in MediaConverter.HD_CODECS
            ):
                chain = MediaConverter.get_audio_fallback_chain(track)
                target_label = chain[0]["label"] if chain else "AC3"
                # Append the target codec cleanly to the end of the track info
                display_info += f"  [→ {target_label}]"


            line = f"{prefix}{check} Stream #{idx}: {track.codec_type.upper():<10} {track_size_str:>11}{source_tag} | {display_info}"

            if idx == self.selected_idx:
                attr = curses.color_pair(5)
            elif track.codec_type == "video":
                attr = curses.color_pair(1)  # Highlight video tracks in Cyan
            elif not track.enabled:
                attr = curses.A_DIM  # Dim disabled tracks

            self.app.stdscr.addstr(i + TRACK_LIST_Y_OFFSET, 0, line[:width].ljust(width), attr)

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
            self.app.stdscr.addstr(
                height - 2, 0, hint.center(width)[: width - 1], curses.color_pair(2)
            )

        # Footer
        mouse_status = "APP" if self.app.mouse_enabled else "TERM"
        audio_tag = "DTS>AC3:On" if self.app.settings.convert_audio else "DTS>AC3:Off"
        quit_label = "Back" if self.back_view else "Quit"

        if width < 110:
            footer = (
                f" [SPC] Tgl | [ENT] Play | [L] Lang | [S+↑/↓] Move"
                f" | [C] {audio_tag} | [D] Donor | [S] Save | [P] Prof | [M] {mouse_status} | [Q] {quit_label} "
            )
        else:
            footer = (
                f" [SPACE] Toggle | [ENTER] Play | [L] Lang | [Shift+↑/↓] Reorder"
                f" | [C] {audio_tag} | [D] Donor | [?] Help | [S] Save | [P] Profile | [M] Mouse:{mouse_status} | [Q/ESC] {quit_label} "
            )

        self.app.stdscr.addstr(
            height - 1, 0, footer.center(width)[: width - 1], curses.color_pair(3)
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
            mw = 50
            mh = 7
            my = (height - mh) // 2
            mx = (width - mw) // 2
            for r in range(mh):
                self.app.stdscr.addstr(my + r, mx, " " * mw, curses.color_pair(3))

            msg = " UNSAVED CHANGES DETECTED "
            self.app.stdscr.addstr(
                my + 1, mx + (mw - len(msg)) // 2, msg, curses.color_pair(3) | curses.A_BOLD
            )

            opts = " [S]ave & Start   [Y] Save & Back   [N] Discard "
            self.app.stdscr.addstr(my + 4, mx + (mw - len(opts)) // 2, opts, curses.color_pair(5))

        # Active Background Tasks Quit Confirmation Overlay
        if self.confirming_quit:
            count = len(self._active_owned_tasks())
            msg1 = f" You have {count} active task(s) in the background queue. "
            msg2 = " Quitting will pause them. Resume next time? "
            msg3 = " [Y] Quit / [N] Cancel "
            mw = max(len(msg1), len(msg2), len(msg3)) + 4
            mh = 5
            my = height // 2 - mh // 2
            mx = width // 2 - mw // 2
            for r in range(mh):
                self.app.stdscr.addstr(my + r, mx, " " * mw, curses.color_pair(3))
            self.app.stdscr.addstr(my + 1, mx + (mw - len(msg1)) // 2, msg1, curses.color_pair(3) | curses.A_BOLD)
            self.app.stdscr.addstr(my + 2, mx + (mw - len(msg2)) // 2, msg2, curses.color_pair(3))
            self.app.stdscr.addstr(my + 3, mx + (mw - len(msg3)) // 2, msg3, curses.color_pair(3) | curses.A_BOLD)

        self.app.stdscr.refresh()

        # Subtitle Preview Overlay
        if self.previewing_subs and self.preview_lines:
            mw = min(80, width - 4)
            mh = min(30, height - 4)
            my = (height - mh) // 2
            mx = (width - mw) // 2

            # Draw box
            for r in range(mh):
                self.app.stdscr.addstr(my + r, mx, " " * mw, curses.color_pair(3))

            # Header
            title = " Subtitle Preview (First 2000 lines) "
            self.app.stdscr.addstr(
                my, mx + (mw - len(title)) // 2, title, curses.color_pair(3) | curses.A_BOLD
            )

            # Content
            content_h = mh - 2
            for i in range(content_h):
                line_idx = self.preview_scroll + i
                if line_idx < len(self.preview_lines):
                    line = self.preview_lines[line_idx]
                    # truncation
                    if len(line) > mw - 2:
                        line = line[: mw - 5] + "..."
                    self.app.stdscr.addstr(my + 1 + i, mx + 2, line, curses.color_pair(3))

            # Footer
            footer = " [UP/DOWN] Scroll | [ESC/ENTER] Close "
            self.app.stdscr.addstr(
                my + mh - 1, mx + (mw - len(footer)) // 2, footer, curses.color_pair(3)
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
                    mw, mh = 50, 7
                    y_box = (height - mh) // 2
                    x_box = (width - mw) // 2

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
                    # Build footer to find click zones
                    mouse_status = "APP" if self.app.mouse_enabled else "TERM"
                    audio_tag = "AC3:On" if self.app.settings.convert_audio else "AC3:Off"

                    if width < 110:
                        footer = (
                            f" [SPC] Tgl | [ENT] Play | [L] Lang | [S+↑/↓] Move"
                            f" | [C] {audio_tag} | [S] Start | [E] Enqueue | [P] Prof | [M] {mouse_status} | [Q] Back "
                        )
                    else:
                        footer = (
                            f" [SPACE] Toggle | [ENTER] Play | [L] Lang | [Shift+↑/↓] Reorder"
                            f" | [C] Audio:{audio_tag} | [S] Start | [E] Enqueue | [P] Profile | [M] Mouse:{mouse_status} | [Q/ESC] Back "
                        )

                    # Center the footer
                    footer_start = (width - len(footer)) // 2
                    rel_x = mx - footer_start

                    # Use dynamic position detection for all buttons
                    def find_button(text):
                        idx = footer.find(text)
                        if idx != -1:
                            return idx, idx + len(text)
                        return None, None

                    # Check for Shift+↑/↓ or S+↑/↓ reorder buttons
                    shift_arrows = footer.find("[Shift+↑/↓]")
                    arrow_up, arrow_down = 7, 9
                    if shift_arrows == -1:
                        shift_arrows = footer.find("[S+↑/↓]")
                        arrow_up, arrow_down = 3, 5

                    if shift_arrows != -1:
                        if shift_arrows + arrow_up <= rel_x <= shift_arrows + arrow_up + 1:
                            self.handle_input(curses.KEY_SR)  # Shift+Up
                            return
                        elif shift_arrows + arrow_down <= rel_x <= shift_arrows + arrow_down + 1:
                            self.handle_input(curses.KEY_SF)  # Shift+Down
                            return

                    # Check other buttons
                    buttons = [
                        ("[SPACE]", KEY_SPACE),
                        ("[SPC]", KEY_SPACE),
                        ("[ENTER]", KEY_ENTER),
                        ("[ENT]", KEY_ENTER),
                        ("[L]", KEY_L_LOWER),
                        ("[C]", KEY_C_LOWER),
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
            except:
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
            self.app.settings.convert_audio = not self.app.settings.convert_audio
            tag = "HD/Lossless Audio Conditioning (FLAC/THD/DTS → EAC3/AC3)" if self.app.settings.convert_audio else "Copy (no transcode)"
            self.status_message = f" Audio conditioning: {tag} "
        elif key in (KEY_P_LOWER, KEY_P_UPPER):
            MediaPreview.stop()
            self._profile_keep = ", ".join(self.app.config.keep_langs)
            self._profile_discard = ", ".join(self.app.config.discard_langs)
            self._profile_prefer_ac3 = self.app.config.prefer_ac3_over_hd
            self._profile_field = 0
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

        from ..core.queue import QueueManager
        import copy
        qm = self.app.queue_manager
        
        if self.batch_group:
            template_media = self.media_file
            added_count = 0
            for f in self.batch_group.files:
                if qm.has_pending_task(f.path):
                    continue
                f_clone = copy.deepcopy(f)
                
                template_by_type = {
                    "video": [t for t in template_media.tracks if t.codec_type == "video"],
                    "audio": [t for t in template_media.tracks if t.codec_type == "audio"],
                    "subtitle": [t for t in template_media.tracks if t.codec_type == "subtitle"],
                }
                target_by_type = {
                    "video": [t for t in f_clone.tracks if t.codec_type == "video"],
                    "audio": [t for t in f_clone.tracks if t.codec_type == "audio"],
                    "subtitle": [t for t in f_clone.tracks if t.codec_type == "subtitle"],
                }

                tmpl_logical_pos = {}
                for ctype, tracks in template_by_type.items():
                    for i, t in enumerate(tracks):
                        tmpl_logical_pos[id(t)] = (ctype, i)

                new_tracks = []
                for tmpl in template_media.tracks:
                    ctype, pos = tmpl_logical_pos[id(tmpl)]
                    target_typed_list = target_by_type.get(ctype, [])
                    if pos < len(target_typed_list):
                        t_track = target_typed_list[pos]
                        t_track.enabled = tmpl.enabled
                        t_track.language = tmpl.language
                        t_track.tags = dict(tmpl.tags)
                        new_tracks.append(t_track)

                if len(new_tracks) == len(f_clone.tracks):
                    f_clone.tracks = new_tracks
                else:
                    for i, t_track in enumerate(f_clone.tracks):
                        if i < len(template_media.tracks):
                            tmpl = template_media.tracks[i]
                            t_track.enabled = tmpl.enabled
                            t_track.language = tmpl.language
                            t_track.tags = dict(tmpl.tags)

                qm.add_task(f_clone, self.app.settings.output_mode, self.app.settings.convert_audio)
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
                qm.add_task(self.media_file, self.app.settings.output_mode, self.app.settings.convert_audio)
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
        source_dir = os.path.dirname(os.path.abspath(self.media_file.path))
        fs_writable = os.access(source_dir, os.W_OK)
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

        mw = max(56, max(len(ln) + 4 for ln in lines))
        mw = min(mw, width - 4)  # Don't exceed terminal width
        mh = len(lines) + 3
        my = (height - mh) // 2
        mx = (width - mw) // 2
        for r in range(mh):
            self.app.stdscr.addstr(my + r, mx, " " * mw, curses.color_pair(3))
        title = "─" * (mw - 2)
        title_text = " Save As "
        tp = (len(title) - len(title_text)) // 2
        title = title[:tp] + title_text + title[tp + len(title_text) :]
        self.app.stdscr.addstr(my, mx + 1, title[: mw - 2], curses.color_pair(3) | curses.A_BOLD)
        for i, ln in enumerate(lines):
            attr = curses.color_pair(3)
            if "⚠" in ln:
                attr = curses.color_pair(4)
            elif ln.strip().startswith("→"):
                attr = curses.A_DIM
            self.app.stdscr.addstr(my + 2 + i, mx, ln[:mw], attr)

    def _handle_output_dialog(self, key):
        """Handle keypresses inside the output mode dialog."""
        if key in (KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER, ord("c"), ord("C")):
            self.showing_output_dialog = False
        elif key in (KEY_O_LOWER, KEY_O_UPPER):
            # Check if source filesystem is writable
            source_dir = os.path.dirname(os.path.abspath(self.media_file.path))
            if not os.access(source_dir, os.W_OK):
                self.status_message = " ⚠ Cannot overwrite: source filesystem is read-only! "
                self.showing_output_dialog = False
                return

            # Check for existing outputs that might cause confusion
            source_dir = os.path.dirname(os.path.abspath(self.media_file.path))
            dir_name = os.path.basename(os.path.normpath(source_dir))
            base_name = os.path.splitext(self.media_file.filename)[0]

            # Single-file residuals
            local_dir = self.app.start_path if os.path.isdir(self.app.start_path) else os.getcwd()
            local_out = os.path.join(local_dir, "converted_" + self.media_file.filename)
            remote_out = os.path.join(source_dir, "converted_" + self.media_file.filename)
            # Batch directory residuals
            batch_local = os.path.join(os.getcwd(), f"converted_{dir_name}", f"{base_name}.mkv")
            batch_remote = os.path.join(
                os.path.dirname(os.path.normpath(source_dir)),
                f"converted_{dir_name}",
                f"{base_name}.mkv",
            )

            self.residual_file_to_delete = None
            if os.path.exists(local_out):
                self.residual_file_to_delete = local_out
            elif os.path.exists(remote_out):
                self.residual_file_to_delete = remote_out
            elif os.path.exists(batch_local):
                self.residual_file_to_delete = batch_local
            elif os.path.exists(batch_remote):
                self.residual_file_to_delete = batch_remote

            if self.residual_file_to_delete:
                self.showing_output_dialog = False
                self.showing_overwrite_warning = True
            else:
                self.app.settings.output_mode = OutputMode.OVERWRITE
                self.app.settings.output_mode_chosen = True
                self.showing_output_dialog = False
                self._start_conversion()
        elif key in (ord("r"), ord("R")):
            source_dir = os.path.dirname(os.path.abspath(self.media_file.path))
            if not os.access(source_dir, os.W_OK):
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
        mw = 74
        mh = 8
        my = (height - mh) // 2
        mx = (width - mw) // 2
        for r in range(mh):
            self.app.stdscr.addstr(my + r, mx, " " * mw, curses.color_pair(4))  # Red Background

        title = "─── Residual Output Found ───────────────────────────────────"
        self.app.stdscr.addstr(my, mx + 1, title, curses.color_pair(4) | curses.A_BOLD)

        filename = os.path.basename(self.residual_file_to_delete)
        # Using [O]rphan format to clarify it's an orphaned file
        lines = [
            f"  A residual output file exists from a previous save:",
            f"  > {filename}",
            "  Delete this residual file to prevent workspace confusion?",
            "",
            "  [Y] Yes, Delete it | [N] No, Keep it | [ESC] Cancel",
        ]

        for i, ln in enumerate(lines):
            self.app.stdscr.addstr(my + 2 + i, mx, ln[:mw], curses.color_pair(4) | curses.A_BOLD)

    def _handle_overwrite_warning_dialog(self, key):
        """Handle keypresses inside the overwrite residual warning dialog."""
        if key in (KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER, ord("c"), ord("C")):
            self.showing_overwrite_warning = False
            # Re-open the output dialog so they can pick something else
            self.showing_output_dialog = True
        elif key in (ord("y"), ord("Y"), KEY_ENTER):
            # Delete residual
            try:
                if os.path.exists(self.residual_file_to_delete):
                    os.remove(self.residual_file_to_delete)
            except Exception as e:
                pass  # Non-fatal if we can't delete it

            self.showing_overwrite_warning = False
            self.app.settings.output_mode = OutputMode.OVERWRITE
            self.app.settings.output_mode_chosen = True
            self._start_conversion()
        elif key in (ord("n"), ord("N")):
            # Don't delete, just continue with overwrite
            self.showing_overwrite_warning = False
            self.app.settings.output_mode = OutputMode.OVERWRITE
            self.app.settings.output_mode_chosen = True
            self._start_conversion()

    def _draw_profile_overlay(self, height, width):
        """Draw the profile save overlay."""
        mw = 58
        mh = 16
        my = (height - mh) // 2
        mx = (width - mw) // 2
        for r in range(mh):
            self.app.stdscr.addstr(my + r, mx, " " * mw, curses.color_pair(3))
        title = "─── Save Default Profile ──────────────────────────"
        self.app.stdscr.addstr(my, mx + 1, title[: mw - 2], curses.color_pair(3) | curses.A_BOLD)

        # Save confirmation message (right under title)
        if self._profile_save_msg:
            self.app.stdscr.addstr(
                my + 1, mx + 2, self._profile_save_msg[: mw - 4], curses.color_pair(5)
            )

        label_w = 24
        val_w = mw - label_w - 4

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
            is_active = self._profile_field == i
            attr = curses.color_pair(5) if is_active else curses.color_pair(3)
            row_y = my + 3 + i
            self.app.stdscr.addstr(row_y, mx, f"  {label:<{label_w}}"[:mw], attr)

            if is_active and i < 2 and self._profile_editing:
                # Editing mode: draw text field with cursor
                text = val
                cursor_pos = min(self._profile_cursor, len(text))
                before = text[:cursor_pos]
                after = text[cursor_pos:]
                val_x = mx + 2 + label_w
                self.app.stdscr.addstr(row_y, val_x, before[:val_w], attr)
                if cursor_pos < val_w:
                    cursor_ch = after[0] if after else " "
                    self.app.stdscr.addstr(
                        row_y, val_x + len(before), cursor_ch, attr | curses.A_REVERSE
                    )
                    if after[1:]:
                        self.app.stdscr.addstr(
                            row_y,
                            val_x + len(before) + 1,
                            after[1:][: val_w - cursor_pos - 1],
                            attr,
                        )
            else:
                self.app.stdscr.addstr(row_y, mx + 2 + label_w, val[:val_w], attr)

        # Contextual hint
        if self._profile_editing:
            ctx = "  [ENTER] Confirm | [ESC] Discard changes"
        elif self._profile_field in (0, 1):
            ctx = "  [ENTER] Edit (comma-separated, e.g. eng, fra)"
        else:
            ctx = "  [ENTER/SPACE] Toggle"
        self.app.stdscr.addstr(my + mh - 4, mx, ctx[:mw], curses.A_DIM)

        hint = "  [TAB/↑↓] Navigate | [ESC] Close"
        self.app.stdscr.addstr(my + mh - 2, mx, hint[:mw], curses.color_pair(3))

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

        # Simple input loop
        curses.echo()
        curses.curs_set(1)
        self.app.stdscr.timeout(-1)  # Blocking input
        curses.flushinp()  # Clear buffer of any previous keys

        prompt = " Enter 3-letter language code (e.g. eng, ukr): "
        self.app.stdscr.addstr(
            height - 2, 0, prompt.ljust(width), curses.color_pair(3) | curses.A_BOLD
        )
        self.app.stdscr.refresh()

        try:
            # Get string at cursor
            user_input = self.app.stdscr.getstr(height - 2, len(prompt), 3).decode("utf-8")
        except:
            user_input = ""

        curses.noecho()
        curses.curs_set(0)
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
                    except:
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

        # Visual feedback
        time_str = (
            f"{int(self.current_preview_time // 60):02d}:{int(self.current_preview_time % 60):02d}"
        )
        self.status_message = f" Extracting snippet for track #{track.index} at {time_str}... "
        self.draw()  # Force redraw to show status

        type_idx = 0
        for t in self.media_file.tracks:
            if t == track:
                break
            if t.source_path == track.source_path and t.codec_type == track.codec_type:
                type_idx += 1

        wav_path = MediaPreview.extract_snippet(
            track.source_path or self.file_path,
            "audio",
            type_idx,
            start_time=self.current_preview_time,
        )
        if wav_path:
            MediaPreview.play_snippet(wav_path)
            self.status_message = f" Playing Track #{track.index} at {time_str} ({PREVIEW_DURATION_SECONDS}s snippet) "
        else:
            self.status_message = " Extraction failed! "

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
        mw = min(width - 4, 80)
        list_visible = min(len(self._donor_list), height // 2)
        mh = list_visible + 6
        my = (height - mh) // 2
        mx = (width - mw) // 2

        for r in range(mh):
            self.app.stdscr.addstr(my + r, mx, " " * mw, curses.color_pair(3))

        title = "─── Donor File Picker (alternative release) "
        title += "─" * max(0, mw - len(title) - 2)
        self.app.stdscr.addstr(my, mx + 1, title[: mw - 2], curses.color_pair(3) | curses.A_BOLD)

        hint = "  [↑↓] Nav  [P] Prev  [A] Deep Analysis  [ENTER] Select  [ESC] Cancel"
        self.app.stdscr.addstr(my + 1, mx, hint[: mw], curses.A_DIM)

        if getattr(self, "_donor_bulk_computing", False):
            spin = ["|" , "/", "-", "\\"][int(__import__("time").time() * 4) % 4]
            done, total = self._donor_bulk_progress
            computing = f"  {spin} Analyzing donors {done}/{total}… (this may take a while)"
            self.app.stdscr.addstr(my + 2, mx, computing[: mw], curses.color_pair(5))
        elif self._donor_computing:
            spin = ["|" , "/", "-", "\\"][int(__import__("time").time() * 4) % 4]
            computing = f"  {spin} Computing sync offset… (this takes ~5s)"
            self.app.stdscr.addstr(my + 2, mx, computing[: mw], curses.color_pair(5))
        elif self._donor_confidence > 0:
            sign = "+" if self._donor_offset >= 0 else ""
            conf_pct = int(self._donor_confidence * 100)
            result = f"  ✓ Offset: {sign}{self._donor_offset:.2f}s  Confidence: {conf_pct}%"
            self.app.stdscr.addstr(my + 2, mx, result[: mw], curses.color_pair(5))
        else:
            self.app.stdscr.addstr(my + 2, mx, " " * mw, curses.color_pair(3))

        # Ensure scroll window
        if self._donor_sel < self._donor_scroll:
            self._donor_scroll = self._donor_sel
        elif self._donor_sel >= self._donor_scroll + list_visible:
            self._donor_scroll = self._donor_sel - list_visible + 1

        for i in range(list_visible):
            idx = i + self._donor_scroll
            if idx >= len(self._donor_list):
                break
            
            item = self._donor_list[idx]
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
            self.app.stdscr.addstr(my + 3 + i, mx, line[: mw], attr)

        footer = "  [ENTER] Confirm donor  [P] Preview  [Q/ESC] Cancel"
        self.app.stdscr.addstr(my + mh - 1, mx, footer[: mw], curses.A_DIM)

    def _handle_donor_overlay(self, key):
        """Key handler for Donor File Picker."""
        if key in (KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER):
            self.showing_donor_overlay = False
            return
        elif key == curses.KEY_UP and self._donor_sel > 0:
            self._donor_sel -= 1
        elif key == curses.KEY_DOWN and self._donor_sel < len(self._donor_list) - 1:
            self._donor_sel += 1
        elif key in (KEY_P_LOWER, KEY_P_UPPER):
            # Preview the first audio track of the donor file using existing infra
            if not self._donor_list:
                return
            donor_path = self._donor_list[self._donor_sel][0]
            self.status_message = f" Extracting donor preview… "
            self.draw()
            wav = MediaPreview.extract_snippet(donor_path, "audio", 0, start_time=0.0)
            if wav:
                MediaPreview.play_snippet(wav)
                self.status_message = f" Previewing: {os.path.basename(donor_path)} "
            else:
                self.status_message = " Preview extraction failed. "
                
        elif key in (KEY_A_LOWER, KEY_A_UPPER):
            if not self._donor_list or getattr(self, "_donor_bulk_computing", False) or self._donor_computing:
                return
            self._donor_bulk_computing = True
            total = len(self._donor_list)
            self._donor_bulk_progress = (0, total)
            
            def _run_bulk_analysis():
                try:
                    from ..core.probe import MediaProbe
                    from ..core.donor import DonorAligner
                    media_a = self.media_file
                    target_stream = media_a.tracks[self._donor_target_idx].index
                    
                    # Pre-extract the audio envelope for our target track once
                    env_a = DonorAligner._extract_envelope(media_a.path, target_stream)
                    
                    for i, item in enumerate(self._donor_list):
                        dpath, dpct, conf, off = self._donor_list[i]
                        if conf is not None:
                            self._donor_bulk_progress = (i + 1, total)
                            continue
                            
                        try:
                            media_b = MediaProbe.probe_cached(dpath)
                            o, c = DonorAligner.align_best_track(
                                media_a.path, target_stream, dpath, media_b.tracks, env_a=env_a
                            )
                            self._donor_list[i][2] = c
                            self._donor_list[i][3] = o
                        except Exception:
                            self._donor_list[i][2] = 0.0
                            
                        self._donor_bulk_progress = (i + 1, total)

                    # Sort by confidence descending, then by duration match descending
                    self._donor_list.sort(key=lambda x: (x[2] if x[2] is not None else -1.0, x[1]), reverse=True)
                    self._donor_sel = 0
                    self._donor_scroll = 0
                finally:
                    self._donor_bulk_computing = False

            import threading
            threading.Thread(target=_run_bulk_analysis, daemon=True).start()

        elif key == KEY_ENTER:
            if not self._donor_list:
                return
            item = self._donor_list[self._donor_sel]
            donor_path = item[0]
            dpct = item[1]
            cached_conf = item[2]
            cached_offset = item[3]
            
            self._donor_chosen_path = donor_path
            # Start alignment in background (or skip if cached)
            self._donor_computing = True
            
            if cached_conf is not None:
                self._donor_offset = cached_offset
                self._donor_confidence = cached_conf
            else:
                self._donor_offset = 0.0
                self._donor_confidence = 0.0

            def _run_alignment():
                try:
                    from ..core.probe import MediaProbe
                    from ..core.donor import DonorAligner
                    media_a = self.media_file
                    media_b = MediaProbe.probe_cached(donor_path)
                    
                    if cached_conf is None:
                        target_stream = media_a.tracks[self._donor_target_idx].index
                        off, conf = DonorAligner.align_best_track(
                            media_a.path, target_stream, donor_path, media_b.tracks
                        )
                        self._donor_offset = off
                        self._donor_confidence = conf
                        # Cache it on the fly
                        self._donor_list[self._donor_sel][2] = conf
                        self._donor_list[self._donor_sel][3] = off
                    
                    # Populate track picker
                    self._donor_track_list = [t for t in media_b.tracks if t.codec_type == "audio"]
                    self._donor_track_sel = set()
                    self._donor_track_cursor = 0
                finally:
                    self._donor_computing = False
                    self.showing_donor_overlay = False
                    self.showing_donor_track_picker = True

            import threading
            threading.Thread(target=_run_alignment, daemon=True).start()

    def _draw_donor_track_picker(self, height, width):
        """Second overlay: pick which tracks to import from the donor."""
        mw = min(width - 4, 82)
        list_visible = min(max(len(self._donor_track_list), 1), height // 2)
        mh = list_visible + 7
        my = (height - mh) // 2
        mx = (width - mw) // 2

        for r in range(mh):
            self.app.stdscr.addstr(my + r, mx, " " * mw, curses.color_pair(3))

        title = "─── Import Tracks from Donor "
        title += "─" * max(0, mw - len(title) - 2)
        self.app.stdscr.addstr(my, mx + 1, title[: mw - 2], curses.color_pair(3) | curses.A_BOLD)

        if self._donor_computing:
            spin = ["|", "/", "-", "\\"][int(__import__("time").time() * 4) % 4]
            self.app.stdscr.addstr(
                my + 1, mx, f"  {spin} Computing sync offset…"[:mw], curses.color_pair(5)
            )
        else:
            sign = "+" if self._donor_offset >= 0 else ""
            conf_pct = int(self._donor_confidence * 100)
            warn = " ⚠ Low confidence" if self._donor_confidence < 0.6 else ""
            sync_str = f"  Sync offset: {sign}{self._donor_offset:.2f}s  Confidence: {conf_pct}%{warn}"
            attr = curses.color_pair(4) if self._donor_confidence < 0.6 else curses.color_pair(5)
            self.app.stdscr.addstr(my + 1, mx, sync_str[:mw], attr)

        donor_name = os.path.basename(self._donor_chosen_path)
        self.app.stdscr.addstr(
            my + 2, mx, f"  Donor: {donor_name}"[:mw], curses.A_DIM
        )

        hint = "  [↑↓] Navigate  [SPACE] Toggle  [ENTER] Import selected  [Q/ESC] Cancel"
        self.app.stdscr.addstr(my + 3, mx, hint[:mw], curses.A_DIM)

        if not self._donor_track_list:
            self.app.stdscr.addstr(my + 4, mx, "  (No audio tracks in donor file)", curses.color_pair(3))
        else:
            for i, track in enumerate(self._donor_track_list):
                is_cursor = i == self._donor_track_cursor
                is_checked = i in self._donor_track_sel
                check = "[X]" if is_checked else "[ ]"
                prefix = "> " if is_cursor else "  "
                attr = curses.color_pair(5) if is_cursor else curses.color_pair(3)
                info = track.display_info
                line = f"{prefix}{check} Stream #{track.index}: {info}"
                self.app.stdscr.addstr(my + 4 + i, mx, line[:mw], attr)

        footer = "  [ENTER] Import selected  [Q/ESC] Cancel"
        self.app.stdscr.addstr(my + mh - 1, mx, footer[:mw], curses.A_DIM)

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
            # Toggle selection
            idx = self._donor_track_cursor
            if idx in self._donor_track_sel:
                self._donor_track_sel.discard(idx)
            else:
                self._donor_track_sel.add(idx)
        elif key == KEY_ENTER:
            if not self._donor_track_sel:
                self.status_message = " No tracks selected. Use SPACE to select. "
                return
            imported = 0
            for i in sorted(self._donor_track_sel):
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

