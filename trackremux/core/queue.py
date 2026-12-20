import dataclasses
import json
import logging
import os
import shlex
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
_TASK_STATUSES = ("pending", "running", "completed", "failed")
_SAVE_ATTEMPTS = 3


class QueueSaveError(OSError):
    """Raised when queue state could not be persisted to disk.

    Callers must not treat the operation as done: an unpersisted claim can
    double-process a file and an unpersisted completion can re-run (and
    overwrite) an already-finalized output.
    """


def _remove_temp_file(path: Optional[str]) -> None:
    """Best-effort removal of a leftover temp file (None-safe)."""
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _command_tokens(cmd: str) -> List[str]:
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


def _token_basename(token: str) -> str:
    return os.path.basename(token.strip("'\"").rstrip(","))


def _is_trackremux_command(cmd: str) -> bool:
    """True only for an actual trackremux invocation, not a substring match.

    Accepts the console script (``trackremux ...``), ``python -m trackremux``
    and ``python /path/to/trackremux.py`` / ``.../trackremux/__main__.py``.
    Rejects e.g. ``vim trackremux-notes.txt`` or a script that merely lives
    under a directory whose name contains "trackremux".
    """
    tokens = _command_tokens(cmd)
    for i, token in enumerate(tokens):
        cleaned = token.strip("'\"")
        base = _token_basename(token)
        # Only an executable position counts: first token, or right after an
        # interpreter/launcher (`python .../trackremux`, `uv run trackremux`,
        # `env X=1 trackremux`). `grep trackremux file` must not match.
        prev = _token_basename(tokens[i - 1]) if i > 0 else ""
        executable_position = (
            i == 0
            or prev.startswith("python")
            or prev in ("-m", "run", "env", "exec", "nohup", "sudo")
            or "=" in prev
        )
        if not executable_position:
            continue
        if base in ("trackremux", "trackremux.py", "trackremux.exe"):
            return True
        # `python -m trackremux[.cli]`: bare module name, no path, no file ext.
        if prev == "-m" and "/" not in cleaned and (
            cleaned == "trackremux"
            or (
                cleaned.startswith("trackremux.")
                and not cleaned.endswith((".txt", ".md", ".json", ".log", ".mkv", ".srt"))
            )
        ):
            return True
        parts = cleaned.split("/")
        if len(parts) >= 2 and parts[-2] == "trackremux" and parts[-1] == "__main__.py":
            return True
    return False


def _is_ffmpeg_command(cmd: str) -> bool:
    """True only when the executable itself is ffmpeg (first token)."""
    tokens = _command_tokens(cmd)
    if not tokens:
        return False
    return _token_basename(tokens[0]) in ("ffmpeg", "ffmpeg.exe")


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
        """Build a task from persisted JSON, rejecting malformed entries.

        Raises ValueError with the reason so the loader can quarantine just
        this entry instead of discarding the whole queue. Unknown fields are
        still ignored for forward compatibility.
        """
        if not isinstance(data, dict):
            raise ValueError(f"queue entry must be an object, got {type(data).__name__}")
        known = {f.name for f in dataclasses.fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known}

        task_id = filtered.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("queue entry has no valid 'id'")
        media = filtered.get("media_file_dict")
        if not isinstance(media, dict):
            raise ValueError(f"task {task_id}: 'media_file_dict' must be an object")
        if not isinstance(media.get("path"), str) or not media["path"]:
            raise ValueError(f"task {task_id}: media path missing or not a string")
        tracks = media.get("tracks", [])
        if not isinstance(tracks, list) or not all(isinstance(t, dict) for t in tracks):
            raise ValueError(f"task {task_id}: media 'tracks' must be a list of objects")
        if filtered.get("output_mode") not in {m.value for m in OutputMode}:
            raise ValueError(f"task {task_id}: invalid output_mode {filtered.get('output_mode')!r}")
        if not isinstance(filtered.get("convert_audio"), bool):
            raise ValueError(f"task {task_id}: 'convert_audio' must be a boolean")
        status = filtered.get("status", "pending")
        if status not in _TASK_STATUSES:
            raise ValueError(f"task {task_id}: invalid status {status!r}")
        for pid_field in ("owner_pid", "ffmpeg_pid"):
            pid = filtered.get(pid_field)
            if pid is not None and (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0):
                raise ValueError(f"task {task_id}: '{pid_field}' must be a positive int or null")
        for str_field in ("added_at", "error_message", "output_path", "batch_dir", "local_cwd"):
            value = filtered.get(str_field)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"task {task_id}: '{str_field}' must be a string or null")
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
            tasks: List[QueuedTask] = []
            quarantined: List[tuple[Any, str]] = []
            seen_ids: set[str] = set()
            for entry in data:
                try:
                    task = QueuedTask.from_dict(entry)
                except ValueError as entry_err:
                    quarantined.append((entry, str(entry_err)))
                    continue
                if task.id in seen_ids:
                    quarantined.append((entry, f"duplicate task id {task.id}"))
                    continue
                seen_ids.add(task.id)
                tasks.append(task)
            self._tasks = tasks
            self._last_mtime_ns = st.st_mtime_ns
            self._last_size = st.st_size
            self._last_ino = st.st_ino
            self._load_failed = False
            if quarantined:
                # One malformed entry must not take the whole queue with it:
                # park the bad entries in a sidecar and rewrite queue.json
                # without them, keeping every valid task.
                logger.error(
                    "Quarantining %d malformed queue entr%s; %d valid task(s) kept",
                    len(quarantined),
                    "y" if len(quarantined) == 1 else "ies",
                    len(tasks),
                )
                self._quarantine_entries(quarantined)
                try:
                    self._save_unlocked()
                except QueueSaveError as save_err:
                    logger.error(
                        "Could not rewrite queue file without quarantined entries: %s",
                        save_err,
                    )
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

    def _quarantine_entries(self, quarantined: List[tuple[Any, str]]) -> None:
        """Append malformed raw entries to a sidecar file for inspection.

        Deduplicated by entry content so repeated loads (before the cleaned
        queue file could be rewritten) do not grow the sidecar forever.
        Best-effort: failures are logged, never raised into the load path.
        """
        sidecar_path = self.queue_file_path + ".quarantine.json"
        try:
            existing: List[Any] = []
            if os.path.exists(sidecar_path):
                try:
                    with open(sidecar_path, "r", encoding="utf-8") as fh:
                        loaded = json.load(fh)
                    if isinstance(loaded, list):
                        existing = loaded
                except (OSError, ValueError):
                    existing = []

            def _key(raw: Any) -> str:
                return json.dumps(raw, sort_keys=True, default=str)

            known_keys = {
                _key(item.get("entry")) for item in existing if isinstance(item, dict)
            }
            new_items = [
                {
                    "quarantined_at": datetime.now().isoformat(),
                    "error": error,
                    "entry": raw,
                }
                for raw, error in quarantined
                if _key(raw) not in known_keys
            ]
            if not new_items:
                return
            parent = os.path.dirname(os.path.abspath(sidecar_path))
            os.makedirs(parent, exist_ok=True)
            temp_path: Optional[str] = None
            try:
                fd, temp_path = tempfile.mkstemp(
                    dir=parent, prefix=".queue_quarantine_", suffix=".tmp"
                )
                with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                    json.dump(existing + new_items, tmp, indent=2, default=str)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(temp_path, sidecar_path)
                temp_path = None
            finally:
                _remove_temp_file(temp_path)
            logger.warning(
                "Moved %d malformed queue entr%s to %s",
                len(new_items),
                "y" if len(new_items) == 1 else "ies",
                sidecar_path,
            )
        except Exception as e:
            logger.error(f"Failed to quarantine malformed queue entries: {e}")

    def _save_unlocked(self):
        """Persist tasks atomically; raise QueueSaveError on failure.

        Retries a few times for transient I/O hiccups, then propagates —
        silently swallowing a failed save lets an unpersisted claim
        double-process a file or an unpersisted completion re-run over an
        already-finalized output.
        """
        if self._load_failed:
            raise QueueSaveError(
                f"Refusing to overwrite unreadable queue file {self.queue_file_path}"
            )
        last_err: Optional[Exception] = None
        for attempt in range(1, _SAVE_ATTEMPTS + 1):
            temp_path: Optional[str] = None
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
                return
            except Exception as e:
                last_err = e
                logger.error(
                    "Failed to save queue file (attempt %d/%d): %s",
                    attempt,
                    _SAVE_ATTEMPTS,
                    e,
                )
                if attempt < _SAVE_ATTEMPTS:
                    time.sleep(0.1 * attempt)
            finally:
                _remove_temp_file(temp_path)
        raise QueueSaveError(
            f"Failed to save queue file {self.queue_file_path}: {last_err}"
        ) from last_err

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
        """Add a new task to the queue, deduplicating pending/running files.

        The dedup check runs here, under the interprocess lock and against
        freshly loaded state — a caller-side has_pending_task() check alone
        races with other processes and can queue (and process) the same
        file twice. If the file is already pending/running, the existing
        task is returned instead of creating a duplicate.
        """
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            new_path = os.path.normpath(os.path.abspath(media_file.path))
            for existing in self._tasks:
                if existing.status not in ("pending", "running"):
                    continue
                existing_path = existing.media_file_dict.get("path")
                if isinstance(existing_path, str) and os.path.normpath(
                    os.path.abspath(existing_path)
                ) == new_path:
                    logger.info(
                        "File already queued as task %s (%s); not duplicating: %s",
                        existing.id,
                        existing.status,
                        media_file.path,
                    )
                    return existing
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
        """Check if a file is already in the queue (pending or running).

        Advisory only (add_task re-checks under the lock); reloads first if
        another process changed the queue file.
        """
        self.reload_if_changed()
        norm_path = os.path.normpath(os.path.abspath(path))
        with self.lock:
            for t in self._tasks:
                existing_path = t.media_file_dict.get("path")
                if (
                    isinstance(existing_path, str)
                    and os.path.normpath(os.path.abspath(existing_path)) == norm_path
                    and t.status in ("pending", "running")
                ):
                    return True
            return False

    def get_next_pending(self, *, claim_any_pending: bool = False) -> Optional[QueuedTask]:
        """Atomically claim and return the next pending or abandoned task as 'running'.

        Pending tasks owned by another live process are normally left for
        that process's worker. With claim_any_pending=True (explicit
        `queue run`), they are claimed too — the claim itself is atomic
        under the interprocess lock, so the other worker cannot also take
        the task. Running tasks are only reclaimed from a dead owner.
        """
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            my_pid = os.getpid()
            for t in self._tasks:
                if t.status in ("pending", "running"):
                    if (
                        t.status == "running"
                        and not is_task_active_in_process(t.id)
                        and t.owner_pid is not None
                        and not self._is_owner_alive(t.owner_pid)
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
                            claim_any_pending
                            or t.owner_pid is None
                            or t.owner_pid == my_pid
                            or not self._is_owner_alive(t.owner_pid)
                        ):
                            t.status = "running"
                            t.owner_pid = my_pid
                            t.ffmpeg_pid = None
                            self._save_unlocked()
                            return t
            return None

    def _is_pid_running(self, pid: int) -> bool:
        """Check if a positive process ID is currently alive.

        Only ProcessLookupError proves death. PermissionError means the
        process exists (owned by someone else); any other error is unknown
        and must not be read as "dead" by callers deciding to steal a task.
        """
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return True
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
        """Return True only when pid > 0 is verifiably an ffmpeg process.

        Unknown command line => False: never signal a process we cannot
        identify as ffmpeg.
        """
        if not self._is_pid_running(pid):
            return False
        cmd = self._get_process_command(pid)
        return cmd is not None and _is_ffmpeg_command(cmd)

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
        """Check if the owner process is still alive and is a trackremux process.

        Fails closed: if the process exists but its command line cannot be
        determined (ps missing/timing out/empty output), the owner is
        treated as alive. Returning False there would let another process
        steal a live task and kill its ffmpeg. The cost of failing closed
        is only that a genuinely stale task waits until ps works again.
        A command line that is known and is not trackremux (PID reuse)
        still counts as dead.
        """
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        if pid == os.getpid():
            return True
        if not self._is_pid_running(pid):
            return False
        cmd = self._get_process_command(pid)
        if not cmd:
            logger.warning(
                "Cannot determine command line of owner pid %d; "
                "assuming it is still alive and not stealing its task",
                pid,
            )
            return True
        return _is_trackremux_command(cmd)

    def clean_stale_tasks(self):
        """Reset any tasks marked as running that belong to dead or non-trackremux processes,
        or that belong to our own PID without an active in-process worker."""
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            my_pid = os.getpid()
            changed = False
            for t in self._tasks:
                if t.status == "running" and not is_task_active_in_process(t.id):
                    if t.owner_pid is None or t.owner_pid == my_pid or not self._is_owner_alive(t.owner_pid):
                        if t.ffmpeg_pid is not None:
                            self._terminate_ffmpeg_pid(t.ffmpeg_pid, t.id)
                        logger.info(f"Resetting stale running task {t.id} to pending")
                        t.status = "pending"
                        t.owner_pid = None
                        t.ffmpeg_pid = None
                        changed = True
            if changed:
                try:
                    self._save_unlocked()
                except QueueSaveError as e:
                    # Best-effort housekeeping (also runs from __init__):
                    # log loudly instead of preventing startup. The reset
                    # simply is not persisted and will be retried later;
                    # no task is claimed or completed on this basis.
                    logger.error(f"Failed to persist stale-task cleanup: {e}")

    def set_task_ffmpeg_pid(self, task_id: str, ffmpeg_pid: Optional[int]) -> None:
        """Persist the active ffmpeg PID for a running task safely under locks.

        Best-effort metadata: a save failure is logged, not raised, so it
        cannot abort a conversion that has just started.
        """
        with self.lock, self._interprocess_lock():
            self._load_unlocked()
            for t in self._tasks:
                if t.id == task_id and t.status == "running":
                    t.ffmpeg_pid = ffmpeg_pid
                    try:
                        self._save_unlocked()
                    except QueueSaveError as e:
                        logger.error(f"Failed to persist ffmpeg pid for task {task_id}: {e}")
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
