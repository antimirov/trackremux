import collections
import os
import threading
import time

from .models import MediaFile
from .probe import MediaProbe

# Probe errors are retried after this long even if the file looks unchanged
# (e.g. ffprobe was temporarily broken); a changed file retries immediately.
ERROR_RETRY_SECONDS = 60.0


def _stat_fingerprint(file_path: str):
    try:
        st = os.stat(file_path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino)


class GlobalScanner:
    def __init__(self, cache=None, should_pause_background=None):
        self.priority_queue = collections.deque()
        self.background_queue = collections.deque()
        self.processed_files = {}  # Cache: path -> MediaFile object
        self._processed_fingerprint = {}  # path -> stat fingerprint at probe time
        self._processed_at = {}  # path -> monotonic time stored
        self.cache = cache
        self.should_pause_background = should_pause_background
        self.queue_lock = threading.Lock()
        self._stop_event = threading.Event()
        self.running = True
        self.thread = threading.Thread(target=self._worker, daemon=True)
        self.thread.start()

    def _is_fresh(self, file_path: str) -> bool:
        """True if the in-memory result still matches the file on disk.

        Caller must hold queue_lock. A changed/replaced file (size, mtime,
        device, or inode) invalidates both successes and errors; errors also
        expire after ERROR_RETRY_SECONDS so a fixed ffprobe/file is retried
        instead of serving the stale error for the whole session.
        """
        media = self.processed_files.get(file_path)
        if media is None:
            return False
        if _stat_fingerprint(file_path) != self._processed_fingerprint.get(file_path):
            return False
        if getattr(media, "probe_error", None):
            age = time.monotonic() - self._processed_at.get(file_path, 0.0)
            if age >= ERROR_RETRY_SECONDS:
                return False
        return True

    def _store(self, file_path: str, media) -> None:
        with self.queue_lock:
            self.processed_files[file_path] = media
            self._processed_fingerprint[file_path] = _stat_fingerprint(file_path)
            self._processed_at[file_path] = time.monotonic()

    def _evict(self, file_path: str) -> None:
        self.processed_files.pop(file_path, None)
        self._processed_fingerprint.pop(file_path, None)
        self._processed_at.pop(file_path, None)

    def seed_cached(self, file_path: str, media) -> None:
        """Register an already-cached MediaFile in the in-memory session map."""
        self._store(file_path, media)

    def add_priority_items(self, items, clear_priority=False, force=False):
        """
        Add items to the FRONT of the priority queue.
        items: list of tuples (file_path, callback)
        clear_priority: If True, remove all pending priority tasks first (good for view switching).
        force: If True, re-scan even if already processed or cached.
        """
        with self.queue_lock:
            if clear_priority:
                # Preserve explicit force=True metadata refreshes when prioritizing visible rows
                self.priority_queue = collections.deque(
                    item for item in self.priority_queue if item[2]
                )

            if force:
                for path, _ in items:
                    self._evict(path)

            existing_priority = {item[0] for item in self.priority_queue}

            # We reverse to keep the order within the added batch correct when pushing to front
            # e.g. [A, B, C] -> push C, then B, then A -> Queue: [A, B, C, ...]
            for path, callback in reversed(items):
                if not force and (self._is_fresh(path) or path in existing_priority):
                    continue
                self.priority_queue.appendleft((path, callback, force))
                existing_priority.add(path)

    def add_background_items(self, items, force=False):
        """
        Add items to the BACK of the queue.
        items: list of tuples (file_path, callback)
        force: If True, re-scan even if already processed or cached.
        """
        with self.queue_lock:
            if force:
                for path, _ in items:
                    self._evict(path)

            existing_bg = {item[0] for item in self.background_queue}
            for path, callback in items:
                if not force and (self._is_fresh(path) or path in existing_bg):
                    continue
                self.background_queue.append((path, callback, force))
                existing_bg.add(path)

    def stop(self, timeout: float = 1.0):
        """Cooperatively stop: drop queued work, wake the worker, join briefly.

        A probe already in flight cannot be interrupted (ffprobe has its own
        timeout); its result is discarded instead of cached/delivered.
        """
        self.running = False
        self._stop_event.set()
        with self.queue_lock:
            self.priority_queue.clear()
            self.background_queue.clear()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=timeout)

    def _worker(self):
        while not self._stop_event.is_set():
            task = None

            with self.queue_lock:
                if self.priority_queue:
                    task = self.priority_queue.popleft()
                elif self.background_queue:
                    pause_fn = self.should_pause_background
                    if pause_fn is None:
                        task = self.background_queue.popleft()
                    else:
                        for i, cand in enumerate(self.background_queue):
                            try:
                                paused = bool(pause_fn(cand[0]))
                            except Exception:
                                paused = False
                            if not paused:
                                del self.background_queue[i]
                                task = cand
                                break

            if not task:
                self._stop_event.wait(0.1)
                continue

            file_path, callback, force = task

            # Check if already processed (and still fresh) to avoid re-work
            if not force:
                with self.queue_lock:
                    cached = self.processed_files.get(file_path) if self._is_fresh(file_path) else None
                if cached is not None:
                    if callback:
                        try:
                            callback(file_path, cached)
                        except Exception:
                            pass
                    continue

            if not os.path.exists(file_path):
                media = MediaFile(
                    path=file_path,
                    filename=os.path.basename(file_path),
                    probe_error="File not found",
                )
                if self._stop_event.is_set():
                    continue
                self._store(file_path, media)
                if callback:
                    try:
                        callback(file_path, media)
                    except Exception:
                        pass
                continue

            try:
                # Probe the file (uses SQLite cache + mini-hash fallback unless force=True)
                media = MediaProbe.probe_cached(file_path, force=force, cache=self.cache)
            except Exception as exc:
                try:
                    size_bytes = os.path.getsize(file_path)
                except OSError:
                    size_bytes = 0
                err_msg = str(exc).strip() or type(exc).__name__
                media = MediaFile(
                    path=file_path,
                    filename=os.path.basename(file_path),
                    size_bytes=size_bytes,
                    probe_error=err_msg,
                )

            if self._stop_event.is_set():
                continue
            self._store(file_path, media)

            # Signal completion
            if callback:
                try:
                    callback(file_path, media)
                except Exception:
                    pass
