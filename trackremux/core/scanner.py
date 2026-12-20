import collections
import os
import threading
import time

from .models import MediaFile
from .probe import MediaProbe


class GlobalScanner:
    def __init__(self, cache=None, should_pause_background=None):
        self.priority_queue = collections.deque()
        self.background_queue = collections.deque()
        self.processed_files = {}  # Cache: path -> MediaFile object
        self.cache = cache
        self.should_pause_background = should_pause_background
        self.queue_lock = threading.Lock()
        self.running = True
        self.thread = threading.Thread(target=self._worker, daemon=True)
        self.thread.start()

    def seed_cached(self, file_path: str, media) -> None:
        """Register an already-cached MediaFile in the in-memory session map."""
        with self.queue_lock:
            self.processed_files[file_path] = media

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
                    self.processed_files.pop(path, None)

            existing_priority = {item[0] for item in self.priority_queue}

            # We reverse to keep the order within the added batch correct when pushing to front
            # e.g. [A, B, C] -> push C, then B, then A -> Queue: [A, B, C, ...]
            for path, callback in reversed(items):
                if not force and (path in self.processed_files or path in existing_priority):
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
                    self.processed_files.pop(path, None)

            existing_bg = {item[0] for item in self.background_queue}
            for path, callback in items:
                if not force and (path in self.processed_files or path in existing_bg):
                    continue
                self.background_queue.append((path, callback, force))
                existing_bg.add(path)

    def stop(self):
        self.running = False
        if self.thread.is_alive():
            self.thread.join(timeout=1.0)

    def _worker(self):
        while self.running:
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
                time.sleep(0.1)
                continue

            file_path, callback, force = task

            # Check if already processed to avoid re-work
            if not force:
                with self.queue_lock:
                    cached = self.processed_files.get(file_path)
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
                with self.queue_lock:
                    self.processed_files[file_path] = media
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

            with self.queue_lock:
                self.processed_files[file_path] = media

            # Signal completion
            if callback:
                try:
                    callback(file_path, media)
                except Exception:
                    pass
