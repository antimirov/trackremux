"""
Persistent, multi-process-safe probe cache backed by local SQLite (WAL mode).

Lookup uses mount-agnostic file identity:
  - Fast path (zero file reads): (filename, size_bytes, mtime_ns) AND the
    stored (device, inode) still matches the file on disk.
  - Otherwise (replaced file, different mount, legacy row without identity):
    the blake2b mini-hash of first 64 KB + last 64 KB must match before the
    cached layout is trusted; a mismatch evicts the row. This stops a file
    replaced with the same size/mtime from inheriting the old track layout.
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

    def _quarantine_corrupt_db(self) -> bool:
        """Move a corrupt cache DB (and WAL sidecars) aside so it can rebuild."""
        moved = False
        stamp = time.strftime("%Y%m%d%H%M%S")
        for suffix in ("", "-wal", "-shm"):
            src = self.db_path + suffix
            if os.path.exists(src):
                try:
                    os.replace(src, f"{src}.corrupt-{stamp}")
                    moved = True
                except OSError:
                    pass
        if moved:
            logger.warning("Probe cache at %s was corrupt; moved aside and rebuilding", self.db_path)
        return moved

    def _init_db(self) -> None:
        with self._lock:
            last_err: Optional[Exception] = None
            rebuilt = False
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
                            device INTEGER,
                            inode INTEGER,
                            PRIMARY KEY (filename, size_bytes, mtime_ns)
                        )
                        """
                    )
                    # Backward-compatible migration: identity columns added
                    # after v1 shipped; legacy rows keep NULL and are
                    # hash-verified (then backfilled) on first lookup.
                    cols = {row[1] for row in conn.execute("PRAGMA table_info(probe_cache)")}
                    for col in ("device", "inode"):
                        if col not in cols:
                            conn.execute(f"ALTER TABLE probe_cache ADD COLUMN {col} INTEGER")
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
                except sqlite3.DatabaseError as exc:
                    # Corrupt/non-database file: quarantine and rebuild once
                    # instead of leaving the cache permanently disabled.
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    last_err = exc
                    msg = str(exc).lower()
                    corrupt = any(s in msg for s in ("not a database", "malformed", "corrupt"))
                    if not corrupt:
                        # e.g. database is locked: transient, retry.
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    if rebuilt or not self._quarantine_corrupt_db():
                        break
                    rebuilt = True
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

    def _evict(self, filename: str, size_bytes: int, mtime_ns: int) -> None:
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    "DELETE FROM probe_cache WHERE filename=? AND size_bytes=? AND mtime_ns=?",
                    (filename, size_bytes, mtime_ns),
                )
                self._conn.commit()
            except Exception:
                pass

    def _backfill_identity(self, filename, size_bytes, mtime_ns, device, inode) -> None:
        if device is None or inode is None:
            return
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    "UPDATE probe_cache SET device=?, inode=? "
                    "WHERE filename=? AND size_bytes=? AND mtime_ns=?",
                    (device, inode, filename, size_bytes, mtime_ns),
                )
                self._conn.commit()
            except Exception:
                pass

    def get_many(
        self, dir_path: str, file_stats: Dict[str, Tuple[int, ...]]
    ) -> Dict[str, MediaFile]:
        """
        Batch-lookup cached MediaFile objects.

        file_stats values are (size_bytes, mtime_ns) or, preferably,
        (size_bytes, mtime_ns, device, inode). A hit is served with zero file
        reads only when the stored (device, inode) matches; otherwise the
        head/tail mini-hash must match (replaced file / other mount / legacy
        row), and a mismatch evicts the stale row.
        """
        if not file_stats:
            return {}

        with self._lock:
            if self._conn is None:
                return {}
            rows = []
            filenames = list(file_stats.keys())
            try:
                for i in range(0, len(filenames), 400):
                    chunk = filenames[i : i + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    rows.extend(
                        self._conn.execute(
                            f"SELECT filename, size_bytes, mtime_ns, mini_hash, payload, device, inode "
                            f"FROM probe_cache "
                            f"WHERE probe_version = ? AND filename IN ({placeholders})",
                            [PROBE_CACHE_VERSION, *chunk],
                        ).fetchall()
                    )
            except Exception as exc:
                logger.warning("ProbeCache.get_many failed: %s", exc)
                return {}

        hits: Dict[str, MediaFile] = {}
        for fname, sz, mtime, mini_hash, payload, dev, ino in rows:
            expected = file_stats.get(fname)
            if not expected or tuple(expected[:2]) != (sz, mtime):
                continue
            exp_dev = expected[2] if len(expected) > 2 else None
            exp_ino = expected[3] if len(expected) > 3 else None
            identity_match = (
                dev is not None and ino is not None
                and exp_dev is not None and exp_ino is not None
                and (dev, ino) == (exp_dev, exp_ino)
            )
            full_path = os.path.join(dir_path, fname)
            verified = identity_match
            if not identity_match:
                # Hash outside the lock: slow SMB reads must not block others.
                try:
                    verified = compute_mini_hash(full_path, sz) == mini_hash
                except OSError:
                    verified = False
                if not verified:
                    self._evict(fname, sz, mtime)
                    continue
                self._backfill_identity(fname, sz, mtime, exp_dev, exp_ino)
            try:
                media = deserialize_media_file(payload, full_path)
            except Exception:
                self._evict(fname, sz, mtime)
                continue
            # Only identity-matched hits still need ensure_verified() before
            # destructive use; hash-verified hits are already checked.
            setattr(media, "_from_disk_cache", identity_match)  # noqa: B010
            hits[fname] = media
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

        1. Exact match on (filename, size_bytes, mtime_ns). Served unverified
           only when the stored (device, inode) matches the file on disk;
           a replaced file, a different mount, or a legacy row without
           identity must pass the head/tail mini-hash check, and a mismatch
           evicts the row. verify_hash=True always checks the mini-hash
           (catches in-place edits preserving size/mtime/inode).
        2. Fallback match on (filename, size_bytes) + mini_hash to survive
           mtime drift (e.g. file copied without preserving timestamps).
        """
        device = inode = None
        try:
            st = os.stat(file_path)
            device, inode = st.st_dev, st.st_ino
            if size_bytes is None:
                size_bytes = st.st_size
            if mtime_ns is None:
                mtime_ns = st.st_mtime_ns
        except OSError:
            if size_bytes is None or mtime_ns is None:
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
                    SELECT mini_hash, payload, device, inode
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
            cached_hash, payload, dev, ino = row
            identity_match = (
                dev is not None and ino is not None
                and device is not None and inode is not None
                and (dev, ino) == (device, inode)
            )
            if verify_hash or not identity_match:
                try:
                    actual_hash = compute_mini_hash(file_path, size_bytes)
                except OSError:
                    return None
                if actual_hash != cached_hash:
                    # Same name/size/mtime, different content: stale row.
                    self._evict(filename, size_bytes, mtime_ns)
                    return None
                self._backfill_identity(filename, size_bytes, mtime_ns, device, inode)
                verified = True
            else:
                verified = False
            try:
                media = deserialize_media_file(payload, file_path)
            except Exception:
                self._evict(filename, size_bytes, mtime_ns)
                return None
            setattr(media, "_from_disk_cache", not verified)  # noqa: B010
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
                                (filename, size_bytes, mtime_ns, mini_hash, probe_version, payload, updated_at, device, inode)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    filename,
                                    size_bytes,
                                    mtime_ns,
                                    cached_hash,
                                    PROBE_CACHE_VERSION,
                                    payload,
                                    time.time(),
                                    device,
                                    inode,
                                ),
                            )
                            self._conn.commit()
                        except Exception as exc:
                            logger.warning("ProbeCache refresh failed for %s: %s", file_path, exc)
                try:
                    media = deserialize_media_file(payload, file_path)
                except Exception:
                    return None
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
        device = inode = None
        try:
            st = os.stat(file_path)
            device, inode = st.st_dev, st.st_ino
            if size_bytes is None:
                size_bytes = st.st_size
            if mtime_ns is None:
                mtime_ns = st.st_mtime_ns
            if mini_hash is None:
                mini_hash = compute_mini_hash(file_path, size_bytes)
        except OSError:
            if size_bytes is None or mtime_ns is None or mini_hash is None:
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
                    (filename, size_bytes, mtime_ns, mini_hash, probe_version, payload, updated_at, device, inode)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        filename,
                        size_bytes,
                        mtime_ns,
                        mini_hash,
                        PROBE_CACHE_VERSION,
                        payload,
                        now,
                        device,
                        inode,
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
    ) -> Optional[Tuple[list[str], list[str], Dict[str, Tuple[int, ...]], set[str]]]:
        """Return cached (dirs, files, file_stats, local_converted) for dir_path.

        Snapshots record the directory's (device, inode); if the path now
        resolves to a different directory (remounted/replaced volume) the
        snapshot is rejected. Legacy snapshots without identity are accepted,
        but their entries are hash-verified by get_many.
        """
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
            snap_dev, snap_ino = raw.get("device"), raw.get("inode")
            if snap_dev is not None and snap_ino is not None:
                try:
                    st = os.stat(norm_dir)
                except OSError:
                    return None
                if (st.st_dev, st.st_ino) != (snap_dev, snap_ino):
                    return None
            raw_stats = raw.get("file_stats", {})
            file_stats: Dict[str, Tuple[int, ...]] = {}
            if isinstance(raw_stats, dict):
                for fname, pair in raw_stats.items():
                    if isinstance(pair, (list, tuple)) and len(pair) in (2, 4):
                        file_stats[str(fname)] = tuple(int(x) for x in pair)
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
        file_stats: Dict[str, Tuple[int, ...]],
        local_converted: set[str],
    ) -> None:
        """Persist a lightweight local directory listing snapshot for instant SMB startup."""
        norm_dir = os.path.normpath(os.path.abspath(dir_path))
        device: Optional[int] = None
        inode: Optional[int] = None
        try:
            st = os.stat(norm_dir)
            device, inode = st.st_dev, st.st_ino
        except OSError:
            pass
        payload = json.dumps(
            {
                "dirs": dirs,
                "files": files,
                "device": device,
                "inode": inode,
                "file_stats": {k: list(v) for k, v in file_stats.items()},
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
