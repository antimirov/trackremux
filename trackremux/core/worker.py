import collections
import errno
import logging
import os
import re
import threading
import time
from typing import Optional, Sequence

from ..tui.progress import (
    atomic_finalize,
    resolve_batch_output_path,
    resolve_output_path,
    resolve_staging_path,
)
from .converter import MediaConverter
from .history import save_command
from .models import OutputMode
from .queue import (
    QueuedTask,
    QueueManager,
    QueueSaveError,
    register_active_task,
    unregister_active_task,
)

logger = logging.getLogger(__name__)

_PROGRESS_PREFIXES = (
    "frame=",
    "fps=",
    "bitrate=",
    "total_size=",
    "out_time_us=",
    "out_time_ms=",
    "out_time=",
    "dup_frames=",
    "drop_frames=",
    "speed=",
    "progress=",
    "stream_",
    "size=",
    "time=",
)
_BANNER_PREFIXES = ("ffmpeg version", "built with", "configuration:", "lib")
_OUT_SUMMARY_RE = re.compile(r"^\[out#\d+")
_ERROR_KEYWORDS = (
    "error",
    "input/output",
    "no space",
    "permission denied",
    "read-only",
    "corrupt",
    "invalid data",
    "broken pipe",
    "stale",
    "timed out",
    "connection",
    "host is down",
    "cannot open",
    "unable to",
    "could not",
    "failed",
)
_PERMANENT_ERROR_KEYWORDS = (
    "no space left",
    "permission denied",
    "read-only file system",
)
_TRANSIENT_IO_KEYWORDS = (
    "input/output error",
    "resource temporarily unavailable",
    "timed out",
    "stale file handle",
    "stale nfs",
    "host is down",
    "broken pipe",
    "connection reset",
    "network is down",
    "network unreachable",
)
_TRANSIENT_ERRNOS = frozenset(
    err
    for err in (
        errno.EIO,
        errno.ETIMEDOUT,
        errno.ESTALE,
        getattr(errno, "EHOSTDOWN", None),
        errno.ECONNRESET,
        errno.ENETDOWN,
        errno.ENETUNREACH,
    )
    if err is not None
)

MAX_IO_RETRIES = 2
IO_RETRY_BASE_DELAY_SECONDS = 3.0


def _extract_ffmpeg_error(lines: Sequence[str]) -> Optional[str]:
    """Pick the most informative ffmpeg error line, ignoring muxer summaries."""
    candidates: list[str] = []
    for raw in lines:
        ln = raw.strip()
        if not ln:
            continue
        if ln.lower() == "conversion failed!":
            continue
        if _OUT_SUMMARY_RE.match(ln) or "muxing overhead:" in ln.lower():
            continue
        candidates.append(ln)

    if not candidates:
        return None
    for ln in reversed(candidates):
        lower = ln.lower()
        if any(kw in lower for kw in _ERROR_KEYWORDS):
            return ln[:197] + "..." if len(ln) > 200 else ln
    last = candidates[-1]
    return last[:197] + "..." if len(last) > 200 else last


def _is_transient_io_error(returncode: int, error_detail: Optional[str]) -> bool:
    """Return True for retryable SMB/network I/O failures (e.g. exit 251 / EIO)."""
    lower = (error_detail or "").lower()
    if any(kw in lower for kw in _PERMANENT_ERROR_KEYWORDS):
        return False
    if returncode in (251, -5):
        return True
    return any(kw in lower for kw in _TRANSIENT_IO_KEYWORDS)


class QueueWorker:
    """Background worker that processes pending tasks in the queue."""
    def __init__(self, queue_manager: QueueManager):
        self.qm = queue_manager
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.current_task: Optional[QueuedTask] = None
        self.current_process = None
        self.on_task_completed = None  # Callback for successful completion

        # Real-time progress state
        self.percent = 0
        self.status_line = ""
        self.total_frames = 0
        self._finalizing = threading.Event()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self.qm.clean_stale_tasks()
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        p = self.current_process
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

            # Wait up to 1.5 seconds for it to exit gracefully
            start_time = time.time()
            while p.poll() is None and (time.time() - start_time) < 1.5:
                time.sleep(0.05)

            # If it's still running, send SIGKILL forcefully
            if p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
                try:
                    p.wait(timeout=0.5)
                except Exception:
                    pass

        if self._thread and self._thread.is_alive():
            join_timeout = 30.0 if self._finalizing.is_set() else 3.0
            self._thread.join(timeout=join_timeout)

        # The worker may have started ffmpeg after our first terminate
        # attempt (or been stuck elsewhere past the join timeout). Never
        # leave a live ffmpeg behind as an orphan.
        p = self.current_process
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
            try:
                p.wait(timeout=1.0)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run_loop(self):
        while not self._stop_event.is_set():
            try:
                task = self.qm.get_next_pending()
                if not task:
                    self._stop_event.wait(1.0)
                    continue

                self._process_task(task)
            except QueueSaveError as e:
                # Queue state could not be persisted (claim or completion).
                # Do not spin and do not silently die: back off and retry;
                # a task left 'running' under our pid is not re-claimed by
                # this process, so a finalized output is not re-run.
                logger.error(f"Queue save failed in worker loop: {e}")
                self.status_line = f"Queue save failed: {e}"
                self._stop_event.wait(5.0)
            except Exception as e:
                logger.error(f"Unexpected worker loop error: {e}")
                self._stop_event.wait(1.0)

    def _process_task(self, task: QueuedTask):
        self.current_task = task
        self.percent = 0
        self.status_line = "Starting..."
        register_active_task(task.id)
        if task.status != "running":
            self.qm.update_task_status(task.id, "running")

        completed_callback = None
        try:
            media_file = task.get_media_file()
            output_mode = task.get_output_mode()

            # Reconstruct total frames for progress
            self.total_frames = 0
            for track in media_file.tracks:
                if track.codec_type == "video" and track.nb_frames:
                    self.total_frames = max(self.total_frames, track.nb_frames)

            if task.output_path:
                output_path = os.path.abspath(task.output_path)
                out_dir = os.path.dirname(output_path)
                if out_dir:
                    os.makedirs(out_dir, exist_ok=True)
            elif task.batch_dir:
                if output_mode == OutputMode.LOCAL and task.local_cwd:
                    dir_name = os.path.basename(os.path.normpath(task.batch_dir))
                    base_name = os.path.splitext(media_file.filename)[0]
                    out_dir = os.path.join(task.local_cwd, f"converted_{dir_name}")
                    os.makedirs(out_dir, exist_ok=True)
                    output_path = os.path.join(out_dir, f"{base_name}.mkv")
                else:
                    output_path = resolve_batch_output_path(
                        media_file, output_mode, task.batch_dir
                    )
            elif output_mode == OutputMode.LOCAL and task.local_cwd:
                base_name = os.path.splitext(media_file.filename)[0]
                output_path = os.path.join(task.local_cwd, f"converted_{base_name}.mkv")
            else:
                output_path = resolve_output_path(media_file, output_mode)
            estimated_size_mb = (
                MediaConverter.estimate_output_size(media_file, task.convert_audio) / 1024 / 1024
            )
            error_lines: collections.deque[str] = collections.deque(maxlen=40)

            def _on_attempt_start(_overrides, _cmd, label):
                error_lines.clear()
                self.percent = 0
                self.status_line = f"Encoding: {label}..." if task.convert_audio else "Remuxing..."

            def _on_process_started(proc):
                self.current_process = proc
                self.qm.set_task_ffmpeg_pid(task.id, proc.pid)
                if self._stop_event.is_set():
                    # stop() ran before this process existed, so its
                    # terminate missed us; do not run on as an orphan.
                    try:
                        proc.terminate()
                    except Exception:
                        pass

            def _on_output_line(ln: str):
                stripped = ln.strip()
                self._update_progress(stripped, media_file.duration, estimated_size_mb)
                if (
                    stripped
                    and not stripped.startswith(_PROGRESS_PREFIXES)
                    and not stripped.startswith(_BANNER_PREFIXES)
                ):
                    error_lines.append(stripped)

            max_attempts = MAX_IO_RETRIES + 1
            for attempt in range(1, max_attempts + 1):
                error_lines.clear()
                self.current_process = None
                try:
                    staging_output = resolve_staging_path(output_path)
                    success, returncode, last_cmd, cancelled = MediaConverter.run_with_fallback(
                        media_file,
                        staging_output,
                        convert_audio=task.convert_audio,
                        is_cancelled=self._stop_event.is_set,
                        on_attempt_start=_on_attempt_start,
                        on_process_started=_on_process_started,
                        on_line=_on_output_line,
                    )
                except OSError as io_err:
                    is_retryable_os = io_err.errno in _TRANSIENT_ERRNOS
                    if is_retryable_os and attempt < max_attempts and not self._stop_event.is_set():
                        delay = IO_RETRY_BASE_DELAY_SECONDS * attempt
                        self.status_line = (
                            f"Transient I/O error ({io_err}); "
                            f"retrying ({attempt}/{MAX_IO_RETRIES}) in {int(delay)}s..."
                        )
                        logger.warning(
                            "Task %s hit transient OSError on attempt %d/%d (%s); retrying in %.1fs",
                            task.id,
                            attempt,
                            max_attempts,
                            io_err,
                            delay,
                        )
                        if self._stop_event.wait(delay):
                            self.qm.update_task_status(task.id, "pending")
                            return
                        continue
                    raise

                if cancelled:
                    self.qm.update_task_status(task.id, "pending")
                    return

                if success:
                    self._finalizing.set()
                    try:
                        atomic_finalize(staging_output, output_path, output_mode)
                    finally:
                        self._finalizing.clear()
                    save_command(last_cmd, media_file.path, output_path)
                    task.status = "completed"
                    self.qm.update_task_status(task.id, "completed")
                    completed_callback = self.on_task_completed
                    break

                detail = _extract_ffmpeg_error(list(error_lines))
                if (
                    attempt < max_attempts
                    and _is_transient_io_error(returncode, detail)
                    and not self._stop_event.is_set()
                ):
                    delay = IO_RETRY_BASE_DELAY_SECONDS * attempt
                    self.status_line = (
                        f"Transient I/O error (rc={returncode}); "
                        f"retrying ({attempt}/{MAX_IO_RETRIES}) in {int(delay)}s..."
                    )
                    logger.warning(
                        "Task %s failed with transient error (rc=%s, %s) on attempt %d/%d; retrying in %.1fs",
                        task.id,
                        returncode,
                        detail,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    if self._stop_event.wait(delay):
                        self.qm.update_task_status(task.id, "pending")
                        return
                    continue

                task.status = "failed"
                attempt_note = f" (after {attempt} attempts)" if attempt > 1 else ""
                err_msg = f"Process exited with code {returncode}{attempt_note}"
                if detail:
                    err_msg = f"{err_msg}: {detail}"
                self.qm.update_task_status(task.id, "failed", err_msg)
                break

        except KeyboardInterrupt:
            task.status = "pending"
            try:
                self.qm.update_task_status(task.id, "pending")
            except QueueSaveError as save_err:
                logger.error(f"Failed to reset interrupted task {task.id} to pending: {save_err}")
            raise
        except QueueSaveError as save_err:
            # A status change (possibly 'completed' after the output was
            # already finalized) could not be persisted. Never fall through
            # to marking the task failed, and never pretend it completed:
            # propagate so the caller/loop surfaces it. On disk the task
            # stays 'running' under our pid, so this process will not
            # re-claim and re-run it over the finalized output.
            logger.error(f"Queue save failed for task {task.id}: {save_err}")
            self.status_line = f"Queue save failed: {save_err}"
            raise
        except Exception as e:
            logger.error(f"Task {task.id} failed: {e}")
            task.status = "failed"
            try:
                self.qm.update_task_status(task.id, "failed", str(e))
            except QueueSaveError as save_err:
                logger.error(f"Failed to persist failure of task {task.id}: {save_err}")
        finally:
            unregister_active_task(task.id)
            self.current_task = None
            self.current_process = None

        if completed_callback is not None:
            try:
                completed_callback(task)
            except Exception as cb_err:
                logger.error(f"on_task_completed callback failed for {task.id}: {cb_err}")

    def _update_progress(self, line: str, duration: float, estimated_size_mb: float = 0.0):
        if not line:
            return

        if "=" in line:
            parts = line.split("=", 1)
            if len(parts) == 2:
                key, value = [p.strip() for p in parts]
                if key == "frame" and value.isdigit() and self.total_frames > 0:
                    self.percent = min(98, int((int(value) / self.total_frames) * 100))
                elif key in ("out_time_ms", "out_time_us") and duration > 0:
                    try:
                        current_seconds = float(value) / 1_000_000.0
                        if current_seconds >= 0:
                            time_pct = int((current_seconds / duration) * 100)
                            if time_pct > self.percent:
                                self.percent = min(99, time_pct)
                    except Exception:
                        pass
                elif key == "total_size" and value.isdigit() and estimated_size_mb > 0:
                    actual_size_mb = int(value) / 1024 / 1024
                    size_pct = int((actual_size_mb / estimated_size_mb) * 100)
                    if size_pct > self.percent:
                        self.percent = min(99, size_pct)
                elif key == "progress" and value == "end":
                    self.percent = 100
        elif line.startswith("frame="):
            self.status_line = line
            if duration > 0 and "time=" in line:
                try:
                    time_str = line.split("time=")[1].split()[0]
                    if time_str != "N/A":
                        h, m, s = time_str.split(":")
                        current_seconds = float(h) * 3600 + float(m) * 60 + float(s)
                        time_pct = int((current_seconds / duration) * 100)
                        if time_pct > self.percent:
                            self.percent = min(99, time_pct)
                except Exception:
                    pass
