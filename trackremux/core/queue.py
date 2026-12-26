import dataclasses
import json
import logging
import os
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import uuid4

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from .models import MediaFile, OutputMode, Track

logger = logging.getLogger(__name__)

_TRACK_FIELDS = {f.name for f in dataclasses.fields(Track)}
_MEDIA_FIELDS = {f.name for f in dataclasses.fields(MediaFile)} - {"tracks"}
_ACTIVE_TASK_LOCK = threading.Lock()
_ACTIVE_TASK_IDS: set[str] = set()


def register_active_task(task_id: str) -> None:
    """Mark a task ID as actively running inside this process."""
    with _ACTIVE_TASK_LOCK:
        _ACTIVE_TASK_IDS.add(task_id)


def unregister_active_task(task_id: str) -> None:
    """Clear a task ID once its in-process execution has finished."""
    with _ACTIVE_TASK_LOCK:
        _ACTIVE_TASK_IDS.discard(task_id)


def is_task_active_in_process(task_id: str) -> bool:
    """Return True if task_id is actively executing in this process."""
    with _ACTIVE_TASK_LOCK:
        return task_id in _ACTIVE_TASK_IDS


@dataclass
class QueuedTask:
    """Represents a single remux operation in the queue."""
    id: str
    media_file_dict: Dict[str, Any]
    output_mode: str
    convert_audio: bool
    status: str = "pending"  # pending, running, completed, failed
    added_at: str = field(default_factory=lambda: datetime.now().isoformat())
    owner_pid: Optional[int] = None
    ffmpeg_pid: Optional[int] = None
    error_message: Optional[str] = None
    output_path: Optional[str] = None
    batch_dir: Optional[str] = None
    local_cwd: Optional[str] = None

    @classmethod
    def create(
        cls,
        media_file: MediaFile,
        output_mode: OutputMode,
        convert_audio: bool,
        *,
        output_path: Optional[str] = None,
        batch_dir: Optional[str] = None,
        local_cwd: Optional[str] = None,
    ) -> "QueuedTask":
        return cls(
            id=str(uuid4()),
            media_file_dict=asdict(media_file),
            output_mode=output_mode.value,
            convert_audio=convert_audio,
            output_path=output_path,
            batch_dir=batch_dir,
            local_cwd=local_cwd,
        )

    def get_media_file(self) -> MediaFile:
        """Reconstruct the MediaFile object from the dictionary."""
        tracks = [
            Track(**{k: v for k, v in td.items() if k in _TRACK_FIELDS})
            for td in self.media_file_dict.get("tracks", [])
        ]
        kwargs = {k: v for k, v in self.media_file_dict.items() if k in _MEDIA_FIELDS}
        kwargs["tracks"] = tracks
        return MediaFile(**kwargs)

    def get_output_mode(self) -> OutputMode:
        return OutputMode(self.output_mode)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "QueuedTask":
        known = {f.name for f in dataclasses.fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)


class QueueManager:
    """Manages the persistent task queue on disk."""
    def __init__(self, queue_file_path: Optional[str] = None):
        self.lock = threading.RLock()
        with self.lock:
            if not queue_file_path:
                config_dir = os.path.expanduser("~/.config/trackremux")
                os.makedirs(config_dir, exist_ok=True)
                self.queue_file_path = os.path.join(config_dir, "queue.json")
            else:
                parent = os.path.dirname(os.path.abspath(queue_file_path))
                if parent:
                    os.makedirs(parent, exist_ok=True)
                self.queue_file_path = queue_file_path

            self._lock_file_path = self.queue_file_path + ".lock"
            self._last_mtime_ns: Optional[int] = None
            self._last_size: Optional[int] = None
            self._last_ino: Optional[int] = None
            self._load_failed = False
            self._tasks: List[QueuedTask] = []
            self.load()
            self.clean_stale_tasks()

    @contextmanager
    def _interprocess_lock(self):
        """Serialize queue.json read-modify-write across multiple trackremux processes."""
        if fcntl is None:
            yield
            return
        lock_fh = open(self._lock_file_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fh.close()

    def _load_unlocked(self):
        if not os.path.exists(self.queue_file_path):
            self._tasks = []
            self._last_mtime_ns = None
            self._last_size = None
            self._last_ino = None
            self._load_failed = False
            return
        try:
            st = os.stat(self.queue_file_path)
            with open(self.queue_file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                raise ValueError("queue.json root must be a JSON list")
            self._tasks = [QueuedTask.from_dict(t) for t in data]
            self._last_mtime_ns = st.st_mtime_ns
            self._last_size = st.st_size
            self._last_ino = st.st_ino
            self._load_failed = False
        except Exception as e:
            logger.error(f"Failed to load queue file: {e}")
            backup_path = f"{self.queue_file_path}.corrupt.{int(time.time())}.{os.getpid()}"
            try:
                os.replace(self.queue_file_path, backup_path)
                logger.warning(f"Moved corrupt queue file to {backup_path}")
                self._tasks = []
                self._last_mtime_ns = None
                self._last_size = None
                self._last_ino = None
                self._load_failed = False
            except OSError as rename_err:
                logger.error(
                    f"Could not back up corrupt queue file ({rename_err}); refusing overwrites"
                )
                self._tasks = []
                self._load_failed = True

    def _save_unlocked(self):
        if self._load_failed:
            logger.error("Refusing to overwrite unreadable queue file %s", self.queue_file_path)
            return
        temp_path = None
        try:
            parent = os.path.dirname(os.path.abspath(self.queue_file_path))
            os.makedirs(parent, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent,
                prefix=".queue_",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                temp_path = tmp.name
                json.dump([t.to_dict() for t in self._tasks], tmp, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(temp_path, self.queue_file_path)
            temp_path = None
            try:
                st = os.stat(self.queue_file_path)
                self._last_mtime_ns = st.st_mtime_ns
                self._last_size = st.st_size
                self._last_ino = st.st_ino
            except OSError:
                pass
        except Exception as e:
            logger.error(f"Failed to save queue file: {e}")
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def load(self):
        """Load the queue from disk."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()

    def reload_if_changed(self) -> bool:
        """Reload queue.json only when its inode, size, or mtime_ns changed on disk."""
        with self.lock:
            try:
                st = os.stat(self.queue_file_path)
                if (
                    st.st_ino == self._last_ino
                    and st.st_mtime_ns == self._last_mtime_ns
                    and st.st_size == self._last_size
                ):
                    return False
            except OSError:
                if not self._tasks and self._last_mtime_ns is None:
                    return False
        self.load()
        return True

    def save(self):
        """Save the current queue to disk atomically."""
        with self.lock, self._interprocess_lock():
            self._save_unlocked()

    def add_task(
        self,
        media_file: MediaFile,
        output_mode: OutputMode,
        convert_audio: bool,
        *,
        output_path: Optional[str] = None,
        batch_dir: Optional[str] = None,
        local_cwd: Optional[str] = None,
    ) -> QueuedTask:
        """Add a new task to the queue."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            task = QueuedTask.create(
                media_file,
                output_mode,
                convert_audio,
                output_path=output_path,
                batch_dir=batch_dir,
                local_cwd=local_cwd,
            )
            task.owner_pid = os.getpid()
            self._tasks.append(task)
            self._save_unlocked()
            return task

    def get_tasks(self, status: Optional[str] = None) -> List[QueuedTask]:
        """Get tasks, optionally filtered by status."""
        with self.lock:
            if status:
                return [t for t in self._tasks if t.status == status]
            return list(self._tasks)

    def has_pending_task(self, path: str) -> bool:
        """Check if a file is already in the queue (pending or running)."""
        target = os.path.realpath(path)
        with self.lock:
            for t in self._tasks:
                task_path = t.media_file_dict.get("path")
                if (
                    isinstance(task_path, str)
                    and task_path
                    and os.path.realpath(task_path) == target
                    and t.status in ("pending", "running")
                ):
                    return True
            return False

    def get_next_pending(self) -> Optional[QueuedTask]:
        """Atomically claim and return the next pending or abandoned task as 'running'."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            my_pid = os.getpid()
            alive_cache: dict[int, bool] = {}

            def _owner_alive(pid: int) -> bool:
                if pid not in alive_cache:
                    alive_cache[pid] = self._is_owner_alive(pid)
                return alive_cache[pid]

            for t in self._tasks:
                if t.status in ("pending", "running"):
                    if (
                        t.status == "running"
                        and not is_task_active_in_process(t.id)
                        and t.owner_pid is not None
                        and not _owner_alive(t.owner_pid)
                    ):
                        if t.ffmpeg_pid is not None:
                            self._terminate_ffmpeg_pid(t.ffmpeg_pid, t.id)

                        t.status = "running"
                        t.owner_pid = my_pid
                        t.ffmpeg_pid = None
                        self._save_unlocked()
                        return t

                    if t.status == "pending":
                        if (
                            t.owner_pid is None
                            or t.owner_pid == my_pid
                            or not _owner_alive(t.owner_pid)
                        ):
                            t.status = "running"
                            t.owner_pid = my_pid
                            t.ffmpeg_pid = None
                            self._save_unlocked()
                            return t
            return None

    def _is_pid_running(self, pid: int) -> bool:
        """Check if a positive process ID is currently alive."""
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def _get_process_command(self, pid: int) -> Optional[str]:
        """Return the command line for a positive PID, or None if unavailable."""
        if not isinstance(pid, int) or pid <= 0:
            return None
        try:
            output = subprocess.check_output(
                ["ps", "-p", str(pid), "-o", "command="],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
            )
            return output.strip().lower()
        except Exception:
            return None

    def _is_ffmpeg_pid(self, pid: int) -> bool:
        """Return True only when pid > 0 is an active ffmpeg executable process."""
        if not self._is_pid_running(pid):
            return False
        cmd = self._get_process_command(pid)
        if not cmd:
            return False
        first_token = cmd.split()[0]
        exe_name = os.path.basename(first_token)
        return exe_name in ("ffmpeg", "ffmpeg.exe")

    def _terminate_ffmpeg_pid(self, pid: int, task_id: str) -> None:
        """Safely terminate an orphaned ffmpeg process (never unrelated PIDs)."""
        if not self._is_ffmpeg_pid(pid):
            return
        try:
            logger.info(f"Terminating orphaned ffmpeg process {pid} for task {task_id}")
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and self._is_ffmpeg_pid(pid):
            time.sleep(0.05)
        if self._is_ffmpeg_pid(pid):
            try:
                logger.info(f"Force-killing orphaned ffmpeg process {pid} for task {task_id}")
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def _is_owner_alive(self, pid: int) -> bool:
        """Check if the owner process is still alive and is a trackremux process."""
        if not isinstance(pid, int) or pid <= 0:
            return False
        if pid == os.getpid():
            return True
        if not self._is_pid_running(pid):
            return False
        cmd = self._get_process_command(pid)
        if cmd is None:
            return False
        return "trackremux" in cmd

    def clean_stale_tasks(self):
        """Reset any tasks marked as running that belong to dead or non-trackremux processes,
        or that belong to our own PID without an active in-process worker."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            my_pid = os.getpid()
            alive_cache: dict[int, bool] = {}

            def _owner_alive(pid: int) -> bool:
                if pid not in alive_cache:
                    alive_cache[pid] = self._is_owner_alive(pid)
                return alive_cache[pid]

            changed = False
            for t in self._tasks:
                if t.status == "running" and not is_task_active_in_process(t.id):
                    if t.owner_pid is None or t.owner_pid == my_pid or not _owner_alive(t.owner_pid):
                        if t.ffmpeg_pid is not None:
                            self._terminate_ffmpeg_pid(t.ffmpeg_pid, t.id)
                        logger.info(f"Resetting stale running task {t.id} to pending")
                        t.status = "pending"
                        t.owner_pid = None
                        t.ffmpeg_pid = None
                        changed = True
            if changed:
                self._save_unlocked()

    def set_task_ffmpeg_pid(self, task_id: str, ffmpeg_pid: Optional[int]) -> None:
        """Persist the active ffmpeg PID for a running task safely under locks."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            for t in self._tasks:
                if t.id == task_id and t.status == "running":
                    t.ffmpeg_pid = ffmpeg_pid
                    self._save_unlocked()
                    return

    def retry_failed_tasks(self) -> int:
        """Atomically re-queue all failed tasks as pending and clear their errors."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            requeued = 0
            for t in self._tasks:
                if t.status == "failed":
                    t.status = "pending"
                    t.error_message = None
                    t.ffmpeg_pid = None
                    t.owner_pid = None
                    requeued += 1
            if requeued:
                self._save_unlocked()
            return requeued

    def update_task_status(self, task_id: str, status: str, error_message: Optional[str] = None):
        """Update a task's status and optionally its error message."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            for t in self._tasks:
                if t.id == task_id:
                    t.status = status
                    if error_message is not None:
                        t.error_message = error_message
                    if status in ("completed", "failed"):
                        t.ffmpeg_pid = None
                        t.owner_pid = None
                    elif status == "pending":
                        t.ffmpeg_pid = None
                    self._save_unlocked()
                    return

    def move_task(self, task_id: str, action: str, *, allow_prefix: bool = False) -> bool:
        """Reorder a pending task ('up', 'down', 'top', or 'bottom') relative to other pending tasks.

        Non-pending tasks remain anchored at their existing list indices.
        """
        if action not in ("up", "down", "top", "bottom"):
            raise ValueError(f"Invalid move action '{action}': expected up, down, top, or bottom.")
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            matches = [i for i, t in enumerate(self._tasks) if t.id == task_id]
            if not matches and allow_prefix and task_id:
                matches = [i for i, t in enumerate(self._tasks) if t.id.startswith(task_id)]
            if len(matches) != 1:
                return False
            task_idx = matches[0]
            if self._tasks[task_idx].status != "pending":
                return False

            pending_indices = [i for i, t in enumerate(self._tasks) if t.status == "pending"]
            pos = pending_indices.index(task_idx)

            if action == "up":
                if pos == 0:
                    return False
                a, b = pending_indices[pos], pending_indices[pos - 1]
                self._tasks[a], self._tasks[b] = self._tasks[b], self._tasks[a]
            elif action == "down":
                if pos == len(pending_indices) - 1:
                    return False
                a, b = pending_indices[pos], pending_indices[pos + 1]
                self._tasks[a], self._tasks[b] = self._tasks[b], self._tasks[a]
            elif action == "top":
                if pos == 0:
                    return False
                pending_tasks = [self._tasks[i] for i in pending_indices]
                moved = pending_tasks.pop(pos)
                pending_tasks.insert(0, moved)
                for idx_slot, moved_task in zip(pending_indices, pending_tasks, strict=True):
                    self._tasks[idx_slot] = moved_task
            elif action == "bottom":
                if pos == len(pending_indices) - 1:
                    return False
                pending_tasks = [self._tasks[i] for i in pending_indices]
                moved = pending_tasks.pop(pos)
                pending_tasks.append(moved)
                for idx_slot, moved_task in zip(pending_indices, pending_tasks, strict=True):
                    self._tasks[idx_slot] = moved_task

            self._save_unlocked()
            return True

    def remove_task(self, task_id: str, *, allow_prefix: bool = False) -> bool:
        """Remove a non-running task by full ID (or unique prefix). Returns True if removed."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            matches = [t for t in self._tasks if t.id == task_id]
            if not matches and allow_prefix and task_id:
                matches = [t for t in self._tasks if t.id.startswith(task_id)]
            if len(matches) != 1:
                return False
            target = matches[0]
            if target.status == "running":
                return False
            self._tasks = [t for t in self._tasks if t.id != target.id]
            self._save_unlocked()
            return True

    def clear_completed(self):
        """Remove all completed and failed tasks."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            self._tasks = [t for t in self._tasks if t.status in ("pending", "running")]
            self._save_unlocked()
