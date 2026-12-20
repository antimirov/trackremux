import curses
import os
import shlex
import threading
import time

from ..core.batch import BatchDetector
from ..core.converter import MediaConverter
from ..core.history import copy_to_clipboard, save_command
from ..core.models import OutputMode
from .constants import KEY_ESC, KEY_H_LOWER, KEY_H_UPPER, KEY_HELP, KEY_Q_LOWER, KEY_Q_UPPER
from .formatters import format_duration
from .help import HelpView
from .progress import atomic_finalize, resolve_batch_output_path, resolve_staging_path
from .ui_helpers import safe_addstr


class BatchProgressView:
    def __init__(
        self,
        app,
        batch_group,
        template_media,
        back_view,
        output_mode=OutputMode.LOCAL,
        convert_audio=False,
    ):
        self.app = app
        self.batch_group = batch_group
        self.template_media = template_media
        self.back_view = back_view
        self.output_mode = output_mode
        self.convert_audio = convert_audio
        self.logs = []
        self.logs_lock = threading.Lock()

        # Batch State
        self.files_to_process = list(batch_group.files)
        self.processed_filenames = []
        self.current_idx = 0
        self.results = []  # List of status strings/results
        self.failed_files = []

        # Current File State
        self.current_file = None
        self.process = None
        self.percent = 0
        self.frame_status = ""
        self.status = "Initializing Batch..."

        self.done = False
        self.cancelled = False
        self.success = False

        # Timing
        self.start_time = time.time()
        self.end_time = None

        self._copy_status = ""  # clipboard feedback message

        # Start conversion thread
        self.thread = threading.Thread(target=self._run_batch)
        self.thread.daemon = True
        self.thread.start()

    def _apply_template(self, target_file):
        """Apply template selection/order/languages cleanly via BatchDetector."""
        BatchDetector.apply_template(self.template_media, target_file)

    def _run_batch(self):
        try:
            for i, f in enumerate(self.files_to_process):
                if self.cancelled:
                    break

                self.current_idx = i
                self.current_file = f
                self.percent = 0
                self.frame_status = ""

                # Calculate total frames for progress bar
                self.total_frames = 0
                for track in f.tracks:
                    if track.codec_type == "video" and getattr(track, "nb_frames", None):
                        self.total_frames = max(self.total_frames, track.nb_frames or 0)

                fname = os.path.basename(f.filename)
                self.status = f"Processing {i+1}/{len(self.files_to_process)}: {fname}"

                # Run conversion with HD audio fallback & staging cleanup
                try:
                    # prepare output names — use batch directory layout
                    batch_source_dir = os.path.dirname(os.path.abspath(f.path))
                    output_path = resolve_batch_output_path(f, self.output_mode, batch_source_dir)
                    staging_output = resolve_staging_path(output_path)

                    # Apply config
                    self._apply_template(f)

                    def _on_process_started(proc):
                        self.process = proc

                    success, returncode, last_cmd, cancelled = MediaConverter.run_with_fallback(
                        f,
                        staging_output,
                        convert_audio=self.convert_audio,
                        is_cancelled=lambda: self.cancelled,
                        on_process_started=_on_process_started,
                        on_line=lambda ln, cf=f: self._update_status(ln, cf),
                    )

                    if cancelled:
                        break

                    if success:
                        if os.path.exists(staging_output):
                            try:
                                atomic_finalize(staging_output, output_path, self.output_mode)
                                save_command(last_cmd, f.path, output_path)
                                self.results.append(f"SUCCESS: {fname}")
                                self.processed_filenames.append(fname)
                            except Exception as e:
                                self.results.append(f"ERROR moving {fname}: {e}")
                                self.failed_files.append(f)
                        else:
                            self.results.append(f"ERROR: No output for {fname}")
                            self.failed_files.append(f)
                    else:
                        self.results.append(f"FAILED: {fname} (code {returncode})")
                        self.failed_files.append(f)

                except Exception as e:
                    self.results.append(f"EXCEPTION {fname}: {e}")
                    self.failed_files.append(f)

            self.end_time = time.time()
            self.done = True

            if self.cancelled:
                self.status = "Batch Cancelled."
                self.success = False
            else:
                failure_count = len(self.failed_files)
                if failure_count == 0:
                    self.status = "Batch Completed Successfully!"
                    self.success = True
                else:
                    self.status = f"Batch Completed with {failure_count} errors."
                    self.success = False

        except Exception as e:
            self.status = f"Critical Batch Error: {e}"
            self.done = True
            self.success = False

    def cancel(self):
        if self.process and self.process.poll() is None:
            try:
                self.process.terminate()
            except Exception:
                pass
        self.cancelled = True
        self.status = "Cancelling Batch..."

    def _update_status(self, line, current_file):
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
                            self.percent = min(99, int((current_frame / self.total_frames) * 100))
                    elif key in ("out_time_ms", "out_time_us"):
                        try:
                            # ffmpeg -progress uses microseconds for both keys
                            current_seconds = float(value) / 1_000_000.0
                            if current_file and current_file.duration > 0:
                                time_pct = int((current_seconds / current_file.duration) * 100)
                                if time_pct > self.percent:
                                    self.percent = min(99, time_pct)
                        except Exception:
                            pass
                    elif key == "progress" and value == "end":
                        self.percent = 99  # 100 is only set by process.wait() result

                    if self.percent == 100 and key != "progress":
                        self.percent = 99

        if line.startswith("frame="):
            self.frame_status = line
        elif not is_progress_internal:
            with self.logs_lock:
                for part in line.split("\r"):
                    part = part.strip()
                    if part and not part.startswith("frame="):
                        self.logs.append(part)
                if len(self.logs) > 200:
                    self.logs = self.logs[-200:]

    def draw(self):
        self.app.stdscr.erase()
        height, width = self.app.stdscr.getmaxyx()

        # Header
        self.app.stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        safe_addstr(self.app.stdscr, 0, 0, " " * width)
        safe_addstr(self.app.stdscr, 0, 1, "[Q/ESC] CANCEL BATCH", curses.color_pair(5))

        title = f" Batch Processing: {self.batch_group.name} "
        if width > len(title) + 20:
            safe_addstr(self.app.stdscr, 0, (width - len(title)) // 2, title)
        self.app.stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        # Main Status
        y = 2
        progress_str = f" File {self.current_idx + 1} of {len(self.files_to_process)} "
        safe_addstr(self.app.stdscr, y, 1, progress_str, curses.A_BOLD)

        if self.current_file:
            fname = os.path.basename(self.current_file.filename)
            max_fn = max(10, width - 15)
            if len(fname) > max_fn:
                fname = fname[: max_fn - 3] + "..."
            safe_addstr(
                self.app.stdscr, y + 1, 1, f" Current: {fname} ", curses.color_pair(2) | curses.A_BOLD
            )

        # Bar
        bar_width = max(5, min(60, width - 15))
        filled = int(bar_width * self.percent / 100)
        bar = "[" + "=" * filled + " " * (bar_width - filled) + "]"
        safe_addstr(
            self.app.stdscr, y + 3, 0, f" {bar} {self.percent}% ".center(width), curses.color_pair(3)
        )

        # ETA and Speed
        elapsed = time.time() - self.start_time
        if self.percent > 0 and not self.done and elapsed > 0:
            batch_percent = (self.current_idx + self.percent / 100.0) / max(1, len(self.files_to_process))
            if batch_percent > 0:
                total_est = elapsed / batch_percent
                remaining = max(0.0, total_est - elapsed)
                files_per_min = (self.current_idx + self.percent / 100.0) / (elapsed / 60.0)
                eta_str = f" Batch ETA: {format_duration(remaining)} | Speed: {files_per_min:.1f} files/min "
                safe_addstr(self.app.stdscr, y + 4, 0, eta_str.center(width), curses.color_pair(3))

        safe_addstr(self.app.stdscr, y + 5, 0, self.status.center(width), curses.color_pair(3))
        if self._copy_status:
            safe_addstr(self.app.stdscr, y + 6, 0, f" {self._copy_status} ".center(width), curses.color_pair(2))

        # History/Results
        res_y = y + 8
        max_res = height - res_y - 2
        if max_res > 0:
            safe_addstr(self.app.stdscr, res_y - 1, 1, " Completed: ", curses.A_UNDERLINE)
            visible_res = self.results[-max_res:]
            for i, res in enumerate(visible_res):
                safe_addstr(self.app.stdscr, res_y + i, 2, res[: max(1, width - 4)])

        # Footer
        if self.done:
            footer = " [ENTER] Return | [?] Help | [C] Copy "
        else:
            footer = " [Q/ESC] Cancel | [?] Help | [C] Copy "

        safe_addstr(
            self.app.stdscr,
            height - 1,
            0,
            footer.center(max(1, width - 1)),
            curses.color_pair(3),
        )
        self.app.stdscr.refresh()

    def handle_input(self, key):
        # [C] copy last command — available always
        if key in (ord("c"), ord("C")):
            target_file = self.current_file or self.template_media
            if target_file:
                last_cmd = MediaConverter.build_ffmpeg_command(
                    target_file,
                    "<output>",
                    convert_audio=self.convert_audio,
                )
                ok = copy_to_clipboard(shlex.join(str(p) for p in last_cmd))
                self._copy_status = "Copied!" if ok else "Copy failed"
            return

        if key in (KEY_HELP, KEY_H_LOWER, KEY_H_UPPER):
            self.app.switch_view(HelpView(self.app, "BatchProgressView", back_view=self))
            return

        if self.done:
            if key not in (curses.KEY_ENTER, 10, 13, KEY_ESC, KEY_Q_LOWER, KEY_Q_UPPER):
                return

            # Navigate back, skipping the intermediate Editor if possible
            target = self.back_view
            if hasattr(target, "back_view") and target.back_view:
                target = target.back_view

            # Find the explorer for the refresh call
            explorer = target
            if explorer.__class__.__name__ == "BatchSelectorView":
                explorer = explorer.explorer

            # Trigger refresh on explorer before switching
            if hasattr(explorer, "refresh_metadata") and self.processed_filenames:
                explorer.refresh_metadata(self.processed_filenames)

            self.app.switch_view(target)
            return

        if key in (KEY_Q_LOWER, KEY_Q_UPPER, KEY_ESC):
            self.cancel()
