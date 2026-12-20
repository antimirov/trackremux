"""
Persistent, multi-process-safe probe cache backed by local SQLite (WAL mode).

Lookup uses mount-agnostic file identity:
  - Fast path (zero file reads): (filename, size_bytes, mtime_ns)
  - Verification & mtime-drift fallback: blake2b mini-hash of first 64 KB + last 64 KB
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from typing import Dict, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from .models import MediaFile, Track

logger = logging.getLogger(__name__)

PROBE_CACHE_VERSION = 1
MINI_HASH_CHUNK_SIZE = 65536  # 64 KB head + 64 KB tail

_TRACK_FIELDS = {f.name for f in dataclasses.fields(Track)}
_MEDIA_FIELDS = {f.name for f in dataclasses.fields(MediaFile)} - {"tracks"}


def default_cache_path() -> str:
    """Return the XDG-compliant local SQLite cache path."""
    xdg_cache = os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
    return os.path.join(xdg_cache, "trackremux", "probe_cache.db")


def compute_mini_hash(file_path: str, size_bytes: Optional[int] = None) -> str:
    """
    Compute a fast partial BLAKE2b digest (first 64 KB + last 64 KB + size).

    Disables kernel read-ahead on macOS (F_RDAHEAD=0) so SMB mounts don't
    speculatively pull megabytes for a 64 KB read.
    """
    if size_bytes is None:
        size_bytes = os.path.getsize(file_path)

    hasher = hashlib.blake2b(digest_size=16)
    hasher.update(size_bytes.to_bytes(8, "little", signed=False))

    with open(file_path, "rb") as fh:
        if fcntl is not None and hasattr(fcntl, "F_RDAHEAD"):
            try:
                fcntl.fcntl(fh.fileno(), fcntl.F_RDAHEAD, 0)
            except OSError:
                pass

        head = fh.read(MINI_HASH_CHUNK_SIZE)
        hasher.update(head)

        if size_bytes > MINI_HASH_CHUNK_SIZE:
            tail_offset = max(MINI_HASH_CHUNK_SIZE, size_bytes - MINI_HASH_CHUNK_SIZE)
            fh.seek(tail_offset)
            tail = fh.read(MINI_HASH_CHUNK_SIZE)
            hasher.update(tail)

    return hasher.hexdigest()


def serialize_media_file(media_file: MediaFile) -> str:
    """Serialize a MediaFile to JSON, omitting transient/mount-specific path."""
    data = dataclasses.asdict(media_file)
    # Path is always re-bound to the current mount path on load.
    data["path"] = ""
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def deserialize_media_file(payload: str, current_path: str) -> MediaFile:
    """Reconstruct a MediaFile from cached JSON and bind it to current_path."""
    raw = json.loads(payload)
    tracks = [
        Track(**{k: v for k, v in t.items() if k in _TRACK_FIELDS})
        for t in raw.get("tracks", [])
    ]
    media_kwargs = {k: v for k, v in raw.items() if k in _MEDIA_FIELDS}
    media_kwargs["path"] = current_path
    media_kwargs["filename"] = os.path.basename(current_path)
    return MediaFile(**media_kwargs, tracks=tracks)


class ProbeCache:
    """Thread- and multi-process-safe SQLite WAL cache for MediaProbe results."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or default_cache_path()
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            last_err: Optional[Exception] = None
            for attempt in range(5):
                conn: Optional[sqlite3.Connection] = None
                try:
                    conn = self._connect()
                    conn.execute("PRAGMA journal_mode=WAL;")
                    conn.execute("PRAGMA synchronous=NORMAL;")
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS probe_cache (
                            filename TEXT NOT NULL,
                            size_bytes INTEGER NOT NULL,
                            mtime_ns INTEGER NOT NULL,
                            mini_hash TEXT NOT NULL,
                            probe_version INTEGER NOT NULL,
                            payload TEXT NOT NULL,
                            updated_at REAL NOT NULL,
                            PRIMARY KEY (filename, size_bytes, mtime_ns)
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_probe_cache_name_size
                        ON probe_cache (filename, size_bytes, probe_version)
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS dir_snapshot (
                            dir_path TEXT PRIMARY KEY,
                            entries_json TEXT NOT NULL,
                            updated_at REAL NOT NULL
                        )
                        """
                    )
                    conn.commit()
                    self._conn = conn
                    return
                except sqlite3.OperationalError as exc:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    last_err = exc
                    time.sleep(0.05 * (attempt + 1))
                except Exception as exc:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    last_err = exc
                    break
            if last_err is not None:
                logger.warning("Failed to initialize probe cache at %s: %s", self.db_path, last_err)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def get_many(
        self, dir_path: str, file_stats: Dict[str, Tuple[int, int]]
    ) -> Dict[str, MediaFile]:
        """
        Batch-lookup cached MediaFile objects using (filename, size_bytes, mtime_ns).
        Performs zero reads on target media files.
        """
        if not file_stats:
            return {}

        with self._lock:
            if self._conn is None:
                return {}

            hits: Dict[str, MediaFile] = {}
            filenames = list(file_stats.keys())
            chunk_size = 400

            try:
                for i in range(0, len(filenames), chunk_size):
                    chunk = filenames[i : i + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    sql = (
                        f"SELECT filename, size_bytes, mtime_ns, payload "
                        f"FROM probe_cache "
                        f"WHERE probe_version = ? AND filename IN ({placeholders})"
                    )
                    rows = self._conn.execute(sql, [PROBE_CACHE_VERSION, *chunk]).fetchall()
                    for fname, sz, mtime, payload in rows:
                        expected = file_stats.get(fname)
                        if expected == (sz, mtime):
                            try:
                                full_path = os.path.join(dir_path, fname)
                                media = deserialize_media_file(payload, full_path)
                                setattr(media, "_from_disk_cache", True)  # noqa: B010
                                hits[fname] = media
                            except Exception:
                                continue
            except Exception as exc:
                logger.warning("ProbeCache.get_many failed: %s", exc)
            return hits

    def get(
        self,
        file_path: str,
        size_bytes: Optional[int] = None,
        mtime_ns: Optional[int] = None,
        verify_hash: bool = False,
    ) -> Optional[MediaFile]:
        """
        Look up a single file in the cache.

        1. Fast exact match on (filename, size_bytes, mtime_ns).
           If verify_hash=True, also validates mini_hash against disk.
        2. Fallback match on (filename, size_bytes) + mini_hash to survive
           mtime drift (e.g. file copied without preserving timestamps).
        """
        try:
            if size_bytes is None or mtime_ns is None:
                st = os.stat(file_path)
                size_bytes = st.st_size
                mtime_ns = st.st_mtime_ns
        except OSError:
            return None

        filename = os.path.basename(file_path)

        row = None
        candidates = []
        with self._lock:
            if self._conn is None:
                return None
            try:
                row = self._conn.execute(
                    """
                    SELECT mini_hash, payload
                    FROM probe_cache
                    WHERE filename = ? AND size_bytes = ? AND mtime_ns = ? AND probe_version = ?
                    """,
                    (filename, size_bytes, mtime_ns, PROBE_CACHE_VERSION),
                ).fetchone()
                if row is None:
                    candidates = self._conn.execute(
                        """
                        SELECT mtime_ns, mini_hash, payload
                        FROM probe_cache
                        WHERE filename = ? AND size_bytes = ? AND probe_version = ?
                        ORDER BY updated_at DESC
                        LIMIT 5
                        """,
                        (filename, size_bytes, PROBE_CACHE_VERSION),
                    ).fetchall()
            except Exception as exc:
                logger.warning("ProbeCache.get failed for %s: %s", file_path, exc)
                return None

        if row is not None:
            cached_hash, payload = row
            if verify_hash:
                try:
                    actual_hash = compute_mini_hash(file_path, size_bytes)
                except OSError:
                    return None
                if actual_hash != cached_hash:
                    return None
            media = deserialize_media_file(payload, file_path)
            setattr(media, "_from_disk_cache", not verify_hash)  # noqa: B010
            return media

        if not candidates:
            return None

        # Compute mini_hash outside self._lock so slow SMB reads never block other threads
        try:
            actual_hash = compute_mini_hash(file_path, size_bytes)
        except OSError:
            return None

        for _old_mtime, cached_hash, payload in candidates:
            if actual_hash == cached_hash:
                with self._lock:
                    if self._conn is not None:
                        try:
                            self._conn.execute(
                                """
                                INSERT OR REPLACE INTO probe_cache
                                (filename, size_bytes, mtime_ns, mini_hash, probe_version, payload, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    filename,
                                    size_bytes,
                                    mtime_ns,
                                    cached_hash,
                                    PROBE_CACHE_VERSION,
                                    payload,
                                    time.time(),
                                ),
                            )
                            self._conn.commit()
                        except Exception as exc:
                            logger.warning("ProbeCache refresh failed for %s: %s", file_path, exc)
                media = deserialize_media_file(payload, file_path)
                setattr(media, "_from_disk_cache", False)  # noqa: B010
                return media

        return None

    def put(
        self,
        file_path: str,
        media_file: MediaFile,
        size_bytes: Optional[int] = None,
        mtime_ns: Optional[int] = None,
        mini_hash: Optional[str] = None,
    ) -> None:
        """Persist a probed MediaFile entry into the SQLite cache."""
        try:
            if size_bytes is None or mtime_ns is None:
                st = os.stat(file_path)
                size_bytes = st.st_size
                mtime_ns = st.st_mtime_ns
            if mini_hash is None:
                mini_hash = compute_mini_hash(file_path, size_bytes)
        except OSError:
            return

        filename = os.path.basename(file_path)
        payload = serialize_media_file(media_file)
        now = time.time()

        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO probe_cache
                    (filename, size_bytes, mtime_ns, mini_hash, probe_version, payload, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        filename,
                        size_bytes,
                        mtime_ns,
                        mini_hash,
                        PROBE_CACHE_VERSION,
                        payload,
                        now,
                    ),
                )
                self._conn.commit()
            except Exception as exc:
                logger.warning("ProbeCache.put failed for %s: %s", file_path, exc)

    def verify_cached_entry(self, media_file: MediaFile) -> bool:
        """
        Verify a MediaFile that was loaded via fast stat-only lookup against its
        stored mini_hash on disk. Returns True if valid, False if stale/mismatched.
        """
        file_path = media_file.path
        try:
            st = os.stat(file_path)
            size_bytes = st.st_size
            mtime_ns = st.st_mtime_ns
        except OSError:
            return False

        filename = os.path.basename(file_path)
        with self._lock:
            if self._conn is None:
                return False
            try:
                row = self._conn.execute(
                    """
                    SELECT mini_hash
                    FROM probe_cache
                    WHERE filename = ? AND size_bytes = ? AND mtime_ns = ? AND probe_version = ?
                    """,
                    (filename, size_bytes, mtime_ns, PROBE_CACHE_VERSION),
                ).fetchone()
            except Exception:
                return False

        if row is None:
            return False

        try:
            actual_hash = compute_mini_hash(file_path, size_bytes)
        except OSError:
            return False

        return bool(actual_hash == row[0])

    def get_dir_snapshot(
        self, dir_path: str
    ) -> Optional[Tuple[list[str], list[str], Dict[str, Tuple[int, int]], set[str]]]:
        """Return cached (dirs, files, file_stats, local_converted) for dir_path from local SQLite."""
        norm_dir = os.path.normpath(os.path.abspath(dir_path))
        with self._lock:
            if self._conn is None:
                return None
            try:
                row = self._conn.execute(
                    "SELECT entries_json FROM dir_snapshot WHERE dir_path = ?",
                    (norm_dir,),
                ).fetchone()
            except Exception as exc:
                logger.warning("ProbeCache.get_dir_snapshot failed for %s: %s", norm_dir, exc)
                return None

        if row is None:
            return None

        try:
            raw = json.loads(row[0])
            if not isinstance(raw, dict):
                return None
            dirs = [str(d) for d in raw.get("dirs", [])]
            files = [str(f) for f in raw.get("files", [])]
            raw_stats = raw.get("file_stats", {})
            file_stats: Dict[str, Tuple[int, int]] = {}
            if isinstance(raw_stats, dict):
                for fname, pair in raw_stats.items():
                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                        file_stats[str(fname)] = (int(pair[0]), int(pair[1]))
            local_converted = {str(c) for c in raw.get("local_converted", [])}
            return dirs, files, file_stats, local_converted
        except Exception as exc:
            logger.warning("ProbeCache.get_dir_snapshot decode failed for %s: %s", norm_dir, exc)
            return None

    def put_dir_snapshot(
        self,
        dir_path: str,
        dirs: list[str],
        files: list[str],
        file_stats: Dict[str, Tuple[int, int]],
        local_converted: set[str],
    ) -> None:
        """Persist a lightweight local directory listing snapshot for instant SMB startup."""
        norm_dir = os.path.normpath(os.path.abspath(dir_path))
        payload = json.dumps(
            {
                "dirs": dirs,
                "files": files,
                "file_stats": {k: [v[0], v[1]] for k, v in file_stats.items()},
                "local_converted": sorted(local_converted),
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
        now = time.time()
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO dir_snapshot (dir_path, entries_json, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (norm_dir, payload, now),
                )
                self._conn.commit()
            except Exception as exc:
                logger.warning("ProbeCache.put_dir_snapshot failed for %s: %s", norm_dir, exc)


_DEFAULT_CACHE_LOCK = threading.Lock()
_DEFAULT_CACHE: Optional[ProbeCache] = None


def get_probe_cache() -> ProbeCache:
    """Return the process-wide ProbeCache singleton."""
    global _DEFAULT_CACHE
    with _DEFAULT_CACHE_LOCK:
        if _DEFAULT_CACHE is None:
            _DEFAULT_CACHE = ProbeCache()
        return _DEFAULT_CACHE


def close_default_probe_cache() -> None:
    """Close and reset the process-wide ProbeCache singleton if initialized."""
    global _DEFAULT_CACHE
    with _DEFAULT_CACHE_LOCK:
        if _DEFAULT_CACHE is not None:
            _DEFAULT_CACHE.close()
            _DEFAULT_CACHE = None
