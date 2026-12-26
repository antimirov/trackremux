import curses
import errno
import os
import shlex
import shutil
import threading
import time
from uuid import uuid4

from ..core.converter import MediaConverter
from ..core.history import copy_to_clipboard, save_command
from ..core.models import OutputMode
from .constants import KEY_ESC, KEY_H_LOWER, KEY_H_UPPER, KEY_HELP, KEY_Q_LOWER, KEY_Q_UPPER
from .formatters import format_duration, format_size
from .help import HelpView
from .ui_helpers import safe_addstr

# Hidden directory names used for staging and trash
STAGING_DIR = ".trackremux_staging"
TRASH_DIR = ".trackremux_trash"


def resolve_output_path(media_file, output_mode: OutputMode) -> str:
    """
    Determine the final destination path for the converted file,
    based on the chosen output mode.

    LOCAL     → <cwd>/converted_<name>.mkv
    REMOTE    → <source_dir>/converted_<name>.mkv
    OVERWRITE → <source_dir>/<original_name>  (same path, same name)
    """
    base_name = os.path.splitext(media_file.filename)[0]
    source_dir = os.path.dirname(os.path.abspath(media_file.path))

    if output_mode == OutputMode.LOCAL:
        return os.path.join(os.getcwd(), f"converted_{base_name}.mkv")
    elif output_mode == OutputMode.REMOTE:
        return os.path.join(source_dir, f"converted_{base_name}.mkv")
    elif output_mode == OutputMode.OVERWRITE:
        return str(media_file.path)  # Will be replaced atomically
    return os.path.join(os.getcwd(), f"converted_{base_name}.mkv")


def resolve_batch_output_path(
    media_file,
    output_mode: OutputMode,
    batch_source_dir: str,
    create_dir: bool = True,
) -> str:
    """
    Determine the output path for a file in a batch conversion.

    Instead of prefixing each file with converted_, batch operations create
    a converted_<dir_name>/ directory and keep original filenames inside.

    LOCAL     → <cwd>/converted_<dir_name>/<original_name>.mkv
    REMOTE    → <source_parent>/converted_<dir_name>/<original_name>.mkv
    OVERWRITE → <source_dir>/<original_name>  (same path, same name)
    """
    if output_mode == OutputMode.OVERWRITE:
        return str(media_file.path)

    abs_batch_dir = os.path.abspath(batch_source_dir)
    dir_name = os.path.basename(abs_batch_dir) or "root"
    base_name = os.path.splitext(media_file.filename)[0]
    out_filename = f"{base_name}.mkv"

    if output_mode == OutputMode.LOCAL:
        out_dir = os.path.join(os.getcwd(), f"converted_{dir_name}")
    else:  # REMOTE
        parent_dir = os.path.dirname(abs_batch_dir)
        out_dir = os.path.join(parent_dir, f"converted_{dir_name}")

    if create_dir:
        os.makedirs(out_dir, exist_ok=True)
    return os.path.join(out_dir, out_filename)


def resolve_staging_path(output_path: str) -> str:
    """Return a unique path inside the hidden staging dir next to the output file."""
    output_dir = os.path.dirname(os.path.abspath(output_path))
    staging_dir = os.path.join(output_dir, STAGING_DIR)
    os.makedirs(staging_dir, exist_ok=True)
    unique_suffix = f".{os.getpid()}.{uuid4().hex[:8]}"
    base_name = os.path.basename(output_path)
    stem, ext = os.path.splitext(base_name)
    return os.path.join(staging_dir, f"{stem}{unique_suffix}{ext}")


def atomic_finalize(staging_path: str, final_path: str, output_mode: OutputMode) -> None:
    """
    Move the staged file to its final destination atomically.

    OVERWRITE mode: move original to .trackremux_trash/, then rename staged.
    Other modes: simply rename staged → final.

    On EXDEV (cross-volume), copies into a temp file in the destination directory
    and atomically replaces final_path, avoiding partial overwrites.
    """
    if os.path.isdir(final_path):
        raise IsADirectoryError(f"Output path is a directory: {final_path}")
    if os.path.realpath(staging_path) == os.path.realpath(final_path):
        raise ValueError(f"Staging path and final path are identical: {final_path}")

    retryable_errnos = {
        errno.EINVAL,
        errno.EBUSY,
        errno.EIO,
        errno.EAGAIN,
        getattr(errno, "ESTALE", -1),
        getattr(errno, "ETIMEDOUT", -1),
    }

    def _fsync_dir(dir_path: str) -> None:
        if not hasattr(os, "O_RDONLY"):
            return
        try:
            fd = os.open(dir_path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    def robust_move(src: str, dst: str) -> None:
        """Try to move src to dst with retries for busy/transient I/O errors."""
        max_tries = 5
        dst_dir = os.path.dirname(os.path.abspath(dst))
        for i in range(max_tries):
            try:
                os.replace(src, dst)
                _fsync_dir(dst_dir)
                return
            except OSError as e:
                if e.errno in retryable_errnos and i < max_tries - 1:
                    time.sleep(0.5 * (i + 1))
                    continue
                if e.errno == errno.EXDEV:
                    tmp_dst = os.path.join(
                        dst_dir, f".{os.path.basename(dst)}.{os.getpid()}.{uuid4().hex[:8]}.part"
                    )
                    replaced = False
                    try:
                        shutil.copy2(src, tmp_dst)
                        try:
                            with open(tmp_dst, "rb") as tf:
                                os.fsync(tf.fileno())
                        except OSError:
                            pass
                        os.replace(tmp_dst, dst)
                        _fsync_dir(dst_dir)
                        replaced = True
                        try:
                            os.remove(src)
                        except OSError:
                            pass
                        return
                    finally:
                        if not replaced and os.path.lexists(tmp_dst):
                            try:
                                os.remove(tmp_dst)
                            except OSError:
                                pass
                raise

    trash_path = None
    if output_mode == OutputMode.OVERWRITE and os.path.lexists(final_path):
        # Move original to trash temporarily with unique name (same volume → instant rename)
        trash_dir = os.path.join(os.path.dirname(final_path), TRASH_DIR)
        os.makedirs(trash_dir, exist_ok=True)
        unique_suffix = f".{os.getpid()}.{uuid4().hex[:8]}.bak"
        trash_path = os.path.join(trash_dir, os.path.basename(final_path) + unique_suffix)
        robust_move(final_path, trash_path)

    try:
        robust_move(staging_path, final_path)
    except Exception as orig_err:
        # Roll back original from trash if final move fails so user never loses source file
        if trash_path and os.path.lexists(trash_path):
            if os.path.lexists(final_path):
                try:
                    os.remove(final_path)
                except OSError:
                    pass
            if not os.path.lexists(final_path):
                try:
                    robust_move(trash_path, final_path)
                except Exception as rb_err:
                    raise RuntimeError(
                        f"Finalization failed ({orig_err}) and rollback failed ({rb_err}); "
                        f"original file preserved at {trash_path}"
                    ) from orig_err
        raise

    # Auto-delete trash — the swap succeeded so the original is no longer needed
    if trash_path and os.path.lexists(trash_path):
        try:
            os.remove(trash_path)
        except OSError:
            pass
    # Remove trash dir if now empty
    if trash_path:
        trash_dir = os.path.dirname(trash_path)
        try:
            if os.path.isdir(trash_dir) and not os.listdir(trash_dir):
                os.rmdir(trash_dir)
        except OSError:
            pass

    # Clean up empty staging directory
    staging_dir = os.path.dirname(staging_path)
    try:
        if os.path.isdir(staging_dir) and not os.listdir(staging_dir):
            os.rmdir(staging_dir)
    except OSError:
        pass


class ProgressView:
    def __init__(
        self,
        app,
        media_file,
        back_view,
        output_mode: OutputMode = OutputMode.LOCAL,
        convert_audio: bool = False,
    ):
        self.app = app
        self.media_file = media_file
        self.back_view = back_view
        self.output_mode = output_mode
        self.convert_audio = convert_audio
        self.logs: list[str] = []
        self.logs_lock = threading.Lock()
        self.done = False
        self.cancelled = False
        self.success = False
        self.percent = 0
        self.status = "Starting conversion..."
        self.frame_status = ""
        self.process = None
        self._current_seconds = 0.0  # tracks out_time for ETA
        self._copy_status = ""  # clipboard feedback
        self.codec_attempts: list[str] = []  # list of str like ["TrueHD 7.1 → OK"] for display
        self.current_codec_label = ""  # what we're trying right now

        # Timing
        self.start_time = time.time()
        self.end_time = None

        # Resolve paths
        self.output_path = resolve_output_path(media_file, output_mode)
        self.staging_path = resolve_staging_path(self.output_path)
        self.output_name = os.path.basename(self.output_path)

        # Build per-audio fallback chains if convert_audio
        # dts_tracks map: audio_output_index -> (track, fallback_chain)
        self._dts_fallback_chains: dict = {}  # a_idx -> [chain entries]
        if convert_audio:
            a_out_idx = 0
            for t in media_file.tracks:
                if not t.enabled:
                    continue
                if t.codec_type == "audio":
                    if t.codec_name.lower() in MediaConverter.HD_CODECS:
                        chain = MediaConverter.get_audio_fallback_chain(t)
                        self._dts_fallback_chains[a_out_idx] = chain
                    a_out_idx += 1

        # Initial codec overrides: use first entry (preferred) from each chain
        self._codec_overrides = {
            idx: chain[0] for idx, chain in self._dts_fallback_chains.items()
        } if self._dts_fallback_chains else None

        self.ffmpeg_cmd = MediaConverter.build_ffmpeg_command(
            media_file, self.staging_path, convert_audio=convert_audio,
            codec_overrides=self._codec_overrides
        )
        self.estimated_size_mb = MediaConverter.estimate_output_size(media_file, convert_audio) / 1024 / 1024
        self.actual_size_mb = 0.0

        # Get total frames for progress tracking
        self.total_frames = 0
        for t in self.media_file.tracks:
            if t.codec_type == "video" and not t.is_attached_pic and t.nb_frames:
                self.total_frames = max(self.total_frames, t.nb_frames)

        # Save command to history log
        save_command(self.ffmpeg_cmd, self.media_file.path, self.output_path)

        # Compute initial label for the UI header
        if self._codec_overrides:
            labels = [v["label"] for v in self._codec_overrides.values()]
            self.current_codec_label = " + ".join(dict.fromkeys(labels))  # deduplicate

        # Start conversion in a separate thread
        self.thread = threading.Thread(target=self._run_conversion)
        self.thread.daemon = True
        self.thread.start()

    def _run_conversion(self):
        try:
            def _on_attempt_start(codec_overrides, cmd, label):
                self.ffmpeg_cmd = cmd
                if codec_overrides:
                    self.current_codec_label = label
                    self.status = f"Encoding: {self.current_codec_label}..."
                self.percent = 0
                self._current_seconds = 0.0
                self.frame_status = ""
                self.actual_size_mb = 0.0

            def _on_process_started(proc):
                self.process = proc

            def _on_attempt_succeeded(label):
                attempt_label = self.current_codec_label or label
                self.codec_attempts.append(f"{attempt_label} ✔")

            def _on_attempt_failed(label, code, next_label):
                failed_label = self.current_codec_label or label
                self.codec_attempts.append(f"{failed_label} ✘ (code {code})")
                if next_label:
                    with self.logs_lock:
                        self.logs.append(
                            f">>> {failed_label} failed (code {code}). Retrying with {next_label}..."
                        )
                else:
                    self.codec_attempts.append("All fallbacks exhausted.")

            success, _returncode, last_cmd, cancelled = MediaConverter.run_with_fallback(
                self.media_file,
                self.staging_path,
                convert_audio=self.convert_audio,
                is_cancelled=lambda: self.cancelled,
                on_attempt_start=_on_attempt_start,
                on_process_started=_on_process_started,
                on_line=self._update_status,
                on_attempt_failed=_on_attempt_failed,
                on_attempt_succeeded=_on_attempt_succeeded,
            )

            self.ffmpeg_cmd = last_cmd or self.ffmpeg_cmd
            self.end_time = time.time()

            if cancelled:
                self.success = False
                return

            self.success = success
            self.percent = 100

            if self.success:
                if os.path.exists(self.staging_path):
                    final_size_mb = os.path.getsize(self.staging_path) / 1024 / 1024
                    try:
                        atomic_finalize(self.staging_path, self.output_path, self.output_mode)
                        codec_summary = " → ".join(self.codec_attempts)
                        self.status = f"Done! {format_size(final_size_mb)} — {codec_summary}"
                        save_command(self.ffmpeg_cmd, self.media_file.path, self.output_path)
                    except Exception as e:
                        self.success = False
                        self.status = f"Error finalizing file: {e}"
                else:
                    self.status = "Success! (File moved/renamed)"
            else:
                codec_summary = " → ".join(self.codec_attempts)
                self.status = f"Failed. {codec_summary}"

        except Exception as e:
            self.success = False
            self.end_time = time.time()
            self.status = f"Error: {e}"
        finally:
            if self.cancelled:
                self.end_time = self.end_time or time.time()
                if os.path.exists(self.staging_path):
                    try:
                        os.remove(self.staging_path)
                    except Exception:
                        pass
                self.status = "Conversion cancelled."
            self.done = True

    def cancel(self):
        self.cancelled = True
        if self.process and self.process.poll() is None:
            try:
                self.process.terminate()
            except Exception:
                pass
            self.status = "Cancelling..."
        else:
            self.status = "Cancelled."

    def _update_status(self, line):
        line = line.strip()
        if not line:
            return

        is_progress_internal = False
        if "=" in line:
            parts = line.split("=", 1)
            if len(parts) == 2:
                key, value = [p.strip() for p in parts]

                progress_keys = (
                    "frame",
                    "fps",
                    "bitrate",
                    "total_size",
                    "out_time_ms",
                    "out_time_us",
                    "out_time",
                    "dup_frames",
                    "drop_frames",
                    "speed",
                    "progress",
                )

                if key in progress_keys or key.startswith("stream_"):
                    is_progress_internal = True
                    if key == "frame" and value.isdigit():
                        current_frame = int(value)
                        if self.total_frames > 0:
                            frame_pct = int((current_frame / self.total_frames) * 100)
                            if frame_pct > self.percent:
                                self.percent = min(98, frame_pct)  # cap at 98, time-based takes priority
                            # Derive current media time from frame for ETA.
                            # out_time_us (below) will overwrite this with higher precision when available.
                            if self.media_file.duration > 0:
                                self._current_seconds = (current_frame / self.total_frames) * self.media_file.duration
                    elif key in ("out_time_ms", "out_time_us"):
                        try:
                            # ffmpeg -progress outputs time in MICROSECONDS for both
                            # out_time_ms and out_time_us (the _ms name is misleading)
                            current_seconds = float(value) / 1_000_000.0
                            self._current_seconds = max(0.0, current_seconds)
                            if self.media_file.duration > 0:
                                time_pct = int((current_seconds / self.media_file.duration) * 100)
                                # Use time-based progress, clip to 99 until process finishes
                                self.percent = min(99, max(self.percent, time_pct))
                        except Exception:
                            pass
                    elif key == "total_size" and value.isdigit():
                        self.actual_size_mb = int(value) / 1024 / 1024
                        if self.estimated_size_mb > 0:
                            size_pct = int((self.actual_size_mb / self.estimated_size_mb) * 100)
                            if size_pct > self.percent:
                                self.percent = min(99, size_pct)
                            if self.media_file.duration > 0:
                                est_sec = (self.actual_size_mb / self.estimated_size_mb) * self.media_file.duration
                                self._current_seconds = max(self._current_seconds, est_sec)
                    elif key == "progress" and value == "end":
                        self.percent = 99  # signal end; 100 is set in _run_conversion after process.wait()

        if line.startswith("frame="):
            self.frame_status = line
            if self.media_file.duration > 0 and "time=" in line:
                try:
                    time_str = line.split("time=")[1].split()[0]
                    if time_str != "N/A":
                        h, m, s = time_str.split(":")
                        current_seconds = float(h) * 3600 + float(m) * 60 + float(s)
                        time_pct = int((current_seconds / self.media_file.duration) * 100)
                        if time_pct > self.percent:
                            self.percent = min(99, time_pct)
                            self._current_seconds = max(self._current_seconds, current_seconds)
                except Exception:
                    pass
        elif not is_progress_internal:
            with self.logs_lock:
                for part in line.split("\r"):
                    part = part.strip()
                    if part:
                        self.logs.append(part)
                if len(self.logs) > 500:
                    self.logs = self.logs[-500:]

    def draw(self):
        self.app.stdscr.erase()
        height, width = self.app.stdscr.getmaxyx()

        # Header bar
        self.app.stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        safe_addstr(self.app.stdscr, 0, 0, " " * width)
        safe_addstr(self.app.stdscr, 0, 1, "[Q/ESC] CANCEL", curses.color_pair(5))
        if width > 10:
            safe_addstr(self.app.stdscr, 0, width - 4, "[X]", curses.color_pair(5))
        label = " Converting: "
        fname = f"{self.media_file.filename} "
        full_header_len = len(label) + len(fname)
        if full_header_len < width - 20:
            start_x = (width - full_header_len) // 2
            safe_addstr(self.app.stdscr, 0, start_x, label, curses.color_pair(1) | curses.A_BOLD)
            safe_addstr(self.app.stdscr, 0, start_x + len(label), fname, curses.A_DIM)
        self.app.stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        # Output target info row
        mode_label = self.output_mode.value.upper()
        if self.convert_audio and self.current_codec_label:
            audio_label = f" | Audio: {self.current_codec_label}"
        elif self.convert_audio:
            _codec, _bitrate = "AC3", "640k"
            for _i, _arg in enumerate(self.ffmpeg_cmd):
                if _arg.startswith("-c:a:"):
                    _codec = self.ffmpeg_cmd[_i + 1].upper() if _i + 1 < len(self.ffmpeg_cmd) else _codec
                elif _arg.startswith("-b:a:"):
                    _bitrate = self.ffmpeg_cmd[_i + 1] if _i + 1 < len(self.ffmpeg_cmd) else _bitrate
                    break
            audio_label = f" | Audio: {_codec} {_bitrate}"
        else:
            audio_label = ""
        target_info = f" [{mode_label}] → {self.output_name}{audio_label} "
        safe_addstr(self.app.stdscr, 1, 0, target_info.center(width), curses.A_BOLD)

        # Codec attempt history (only when there were multiple attempts / fallbacks)
        row = 2
        if self.codec_attempts:
            attempts_str = " | ".join(self.codec_attempts)
            safe_addstr(self.app.stdscr, row, 0, f" {attempts_str} ".center(width), curses.A_DIM)
            row += 1

        # Spacer
        row += 1

        # Size info
        size_info = f" Est. {format_size(self.estimated_size_mb)}  →  Current: {format_size(self.actual_size_mb)} "
        safe_addstr(self.app.stdscr, row, 0, size_info.center(width), curses.color_pair(2))
        row += 1

        # ETA (only while running)
        elapsed = time.time() - self.start_time
        if self.done and self.end_time:
            elapsed = self.end_time - self.start_time
        if self.percent > 0 and not self.done:
            cur_sec = self._current_seconds
            dur = self.media_file.duration
            if cur_sec > 0 and elapsed > 0 and dur > 0:
                media_speed = cur_sec / elapsed
                remaining_media = max(0.0, dur - cur_sec)
                if media_speed > 0:
                    remaining_real = remaining_media / media_speed
                    eta_str = f" ETA: {format_duration(remaining_real)} | Speed: {media_speed:.2f}x "
                    safe_addstr(self.app.stdscr, row, 0, eta_str.center(width), curses.color_pair(3))
        row += 1

        # Status line
        status_color = (
            curses.color_pair(2) if self.success
            else (curses.color_pair(4) if self.done and not self.success else curses.color_pair(3))
        )
        safe_addstr(self.app.stdscr, row, 0, self.status.center(width), status_color)
        row += 2

        # Progress bar
        bar_width = max(5, min(70, width - 10))
        filled = int(bar_width * self.percent / 100)
        bar = "[" + "█" * filled + " " * (bar_width - filled) + "]"
        safe_addstr(self.app.stdscr, row, 0, f" {bar} {self.percent:3d}% ".center(width), curses.color_pair(3))
        row += 2

        # Elapsed time
        time_status = f" Elapsed: {format_duration(elapsed)} "
        attr = curses.color_pair(2) | curses.A_BOLD if self.done else curses.A_DIM
        safe_addstr(self.app.stdscr, row, 0, time_status.center(width), attr)
        row += 1

        # [C] hint (replaces full command dump) + copy feedback
        copy_hint = " [C] Copy ffmpeg command to clipboard "
        if self._copy_status:
            copy_hint = f" {copy_hint.strip()}  —  {self._copy_status} "
        safe_addstr(
            self.app.stdscr,
            row,
            0,
            copy_hint.center(width),
            curses.color_pair(2) if self._copy_status else curses.A_DIM,
        )
        row += 2

        # On failure: show last error lines from the ffmpeg log
        if self.done and not self.success:
            safe_addstr(self.app.stdscr, row, 1, " FFmpeg errors: ", curses.color_pair(4) | curses.A_BOLD)
            row += 1
            with self.logs_lock:
                error_lines = [
                    line_txt
                    for line_txt in self.logs
                    if any(kw in line_txt.lower() for kw in ("error", "invalid", "failed", "no such", "unable"))
                ][-8:] or self.logs[-8:]
            for log_line in error_lines:
                if row < height - 2:
                    safe_addstr(self.app.stdscr, row, 2, log_line[: max(1, width - 4)], curses.color_pair(4) | curses.A_DIM)
                    row += 1

        # Footer
        if self.done:
            footer = " [ENTER] Return | [?] Help | [C] Copy "
        else:
            footer = " [Q/ESC] Cancel | [?] Help | [C] Copy "
        safe_addstr(self.app.stdscr, height - 1, 0, footer.center(max(1, width - 1)), curses.color_pair(3))
        self.app.stdscr.refresh()

    def handle_input(self, key):
        # [C] copy command — available always
        if key in (ord("c"), ord("C")):
            cmd_str = shlex.join(str(p) for p in self.ffmpeg_cmd)
            ok = copy_to_clipboard(cmd_str)
            self._copy_status = "Copied!" if ok else "Copy failed (no clipboard tool)"
            return

        if key in (KEY_HELP, KEY_H_LOWER, KEY_H_UPPER):
            self.app.switch_view(HelpView(self.app, "ProgressView", back_view=self))
            return

        if self.done:
            if key not in (curses.KEY_ENTER, 10, 13, KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER):
                return
            # Pass success status back to TrackEditor
            self.back_view.status_message = self.status

            # If successful, trigger a metadata refresh on the explorer so the browser stays in sync
            if self.success and hasattr(self.back_view, "back_view"):
                explorer = self.back_view.back_view
                if hasattr(explorer, "refresh_metadata"):
                    explorer.refresh_metadata([self.media_file.filename])

            self.app.switch_view(self.back_view)
            return

        # Handle cancellation if not done
        if key in (KEY_Q_LOWER, KEY_Q_UPPER, KEY_ESC):
            self.cancel()
        elif key == curses.KEY_MOUSE and self.app.mouse_enabled:
            try:
                _, mx, my, _, _ = curses.getmouse()
                height, width = self.app.stdscr.getmaxyx()
                if my == 0:  # Click in the header row
                    if (1 <= mx <= 10) or (mx >= width - 4 and mx < width):
                        self.cancel()
            except Exception:
                pass
