"""Regression tests for issues #50 (probe cache) and #59 (scanner/preview)."""
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from trackremux.core.batch import BatchDetector
from trackremux.core.cache import ProbeCache, compute_mini_hash, serialize_media_file
from trackremux.core.history import copy_to_clipboard, save_command
from trackremux.core.models import MediaFile, Track
from trackremux.core.preview import MediaPreview
from trackremux.core.probe import MediaProbe
from trackremux.core.scanner import GlobalScanner


def _media(path, size, duration=100.0):
    return MediaFile(
        path=path, filename=os.path.basename(path), duration=duration,
        size_bytes=size,
        tracks=[Track(index=0, codec_name="hevc", codec_type="video")],
    )


class CacheIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tr_cache_fix_")
        self.db = os.path.join(self.tmp, "cache.db")
        self.cache = ProbeCache(db_path=self.db)

    def tearDown(self):
        self.cache.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _conn(self):
        conn = self.cache._conn
        assert conn is not None
        return conn

    def _file(self, name, content):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(content)
        return path

    def test_replaced_file_same_size_mtime_new_inode_misses_and_evicts(self):
        path = self._file("Movies/Film.mkv", b"A" * 150_000)
        st = os.stat(path)
        self.cache.put(path, _media(path, st.st_size))
        # Replace via rename: same size, mtime restored, different inode/content.
        repl = self._file("Movies/.repl", b"B" * 150_000)
        os.utime(repl, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(repl, path)
        self.assertNotEqual(os.stat(path).st_ino, st.st_ino)
        self.assertIsNone(self.cache.get(path))
        # Stale row evicted: bulk lookup cannot resurrect it.
        st2 = os.stat(path)
        self.assertEqual(
            self.cache.get_many(os.path.dirname(path),
                                {"Film.mkv": (st2.st_size, st2.st_mtime_ns)}),
            {},
        )

    def test_legacy_row_without_identity_hash_verified_and_backfilled(self):
        path = self._file("Movies/Legacy.mkv", b"L" * 150_000)
        st = os.stat(path)
        # Simulate a pre-migration DB: drop identity by nulling columns.
        self.cache.put(path, _media(path, st.st_size))
        self._conn().execute("UPDATE probe_cache SET device=NULL, inode=NULL")
        self._conn().commit()
        hit = self.cache.get(path)
        self.assertIsNotNone(hit)
        row = self._conn().execute(
            "SELECT device, inode FROM probe_cache WHERE filename='Legacy.mkv'"
        ).fetchone()
        self.assertEqual(row, (st.st_dev, st.st_ino))

    def test_old_schema_db_migrates(self):
        legacy_db = os.path.join(self.tmp, "legacy.db")
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            "CREATE TABLE probe_cache (filename TEXT NOT NULL, size_bytes INTEGER NOT NULL,"
            " mtime_ns INTEGER NOT NULL, mini_hash TEXT NOT NULL, probe_version INTEGER NOT NULL,"
            " payload TEXT NOT NULL, updated_at REAL NOT NULL,"
            " PRIMARY KEY (filename, size_bytes, mtime_ns))"
        )
        path = self._file("Movies/Old.mkv", b"O" * 150_000)
        st = os.stat(path)
        conn.execute(
            "INSERT INTO probe_cache VALUES (?,?,?,?,?,?,?)",
            ("Old.mkv", st.st_size, st.st_mtime_ns, compute_mini_hash(path, st.st_size),
             1, serialize_media_file(_media(path, st.st_size)), time.time()),
        )
        conn.commit()
        conn.close()
        cache = ProbeCache(db_path=legacy_db)
        try:
            self.assertIsNotNone(cache.get(path))
        finally:
            cache.close()

    def test_corrupt_db_rebuilds(self):
        bad = os.path.join(self.tmp, "bad.db")
        with open(bad, "wb") as fh:
            fh.write(b"this is not sqlite at all" * 100)
        cache = ProbeCache(db_path=bad)
        try:
            path = self._file("Movies/New.mkv", b"N" * 1000)
            cache.put(path, _media(path, 1000))
            self.assertIsNotNone(cache.get(path))
            self.assertTrue(any(".corrupt-" in n for n in os.listdir(self.tmp)))
        finally:
            cache.close()

    def test_corrupt_payload_evicted_not_raised(self):
        path = self._file("Movies/Payload.mkv", b"P" * 150_000)
        st = os.stat(path)
        self.cache.put(path, _media(path, st.st_size))
        self._conn().execute("UPDATE probe_cache SET payload='{broken'")
        self._conn().commit()
        self.assertIsNone(self.cache.get(path, verify_hash=True))

    def test_dir_snapshot_rejected_for_different_directory_identity(self):
        dir_a = os.path.join(self.tmp, "a")
        os.makedirs(dir_a)
        self.cache.put_dir_snapshot(dir_a, [], ["Film.mkv"], {"Film.mkv": (1, 2)}, set())
        self.assertIsNotNone(self.cache.get_dir_snapshot(dir_a))
        # Simulate remount: snapshot identity no longer matches the directory.
        row = self._conn().execute(
            "SELECT entries_json FROM dir_snapshot WHERE dir_path=?",
            (os.path.normpath(os.path.abspath(dir_a)),),
        ).fetchone()
        raw = json.loads(row[0])
        raw["inode"] = raw["inode"] + 999999
        self._conn().execute(
            "UPDATE dir_snapshot SET entries_json=? WHERE dir_path=?",
            (json.dumps(raw), os.path.normpath(os.path.abspath(dir_a))),
        )
        self._conn().commit()
        self.assertIsNone(self.cache.get_dir_snapshot(dir_a))


class ProbeValidationTests(unittest.TestCase):
    def _probe_with(self, payload):
        result = subprocess.CompletedProcess(
            args=["ffprobe"], returncode=0,
            stdout=json.dumps(payload).encode(), stderr=b"",
        )
        with tempfile.NamedTemporaryFile(suffix=".mkv", delete=False) as fh:
            fh.write(b"x" * 100)
            path = fh.name
        try:
            with mock.patch("trackremux.core.probe.subprocess.run", return_value=result):
                return MediaProbe.probe(path)
        finally:
            os.unlink(path)

    def test_non_finite_and_wrong_types_sanitized(self):
        media = self._probe_with({
            "format": {"duration": "inf", "size": -5},
            "streams": [
                {"index": "0", "codec_type": "video", "codec_name": 42,
                 "width": "1920", "height": -1080, "avg_frame_rate": "30000/1001",
                 "nb_frames": "12.5", "tags": {"language": 7},
                 "disposition": "nope"},
                {"index": 1, "codec_type": "audio", "codec_name": "aac",
                 "channels": "2", "bit_rate": "nan"},
                "garbage",
                {"index": 2, "codec_type": "subtitle", "codec_name": "subrip"},
            ],
        })
        self.assertEqual(media.duration, 0.0)
        self.assertEqual(len(media.tracks), 3)
        video, audio, _sub = media.tracks
        self.assertEqual(video.codec_name, "unknown")
        self.assertEqual(video.width, 1920)
        self.assertIsNone(video.height)
        self.assertIsNone(video.language)
        self.assertEqual(audio.channels, 2)

    def test_non_object_json_raises(self):
        with self.assertRaises(ValueError):
            self._probe_with([1, 2, 3])


class ScannerFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tr_scan_fix_")
        self.path = os.path.join(self.tmp, "Film.mkv")
        with open(self.path, "wb") as fh:
            fh.write(b"A" * 1000)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_once(self, scanner, probe_side_effect):
        done = threading.Event()
        results = []
        with mock.patch.object(MediaProbe, "probe_cached", side_effect=probe_side_effect):
            scanner.add_background_items(
                [(self.path, lambda p, m: (results.append(m), done.set()))]
            )
            self.assertTrue(done.wait(timeout=3.0))
        return results[0]

    def test_error_not_served_stale_after_file_changes(self):
        scanner = GlobalScanner(cache=None)
        try:
            err = MediaFile(path=self.path, filename="Film.mkv", probe_error="boom")
            first = self._run_once(scanner, lambda *a, **k: err)
            self.assertEqual(first.probe_error, "boom")
            # File fixed/replaced -> next add must re-probe, not serve error.
            with open(self.path, "wb") as fh:
                fh.write(b"B" * 2000)
            ok = _media(self.path, 2000)
            second = self._run_once(scanner, lambda *a, **k: ok)
            self.assertIsNone(second.probe_error)
        finally:
            scanner.stop()

    def test_success_invalidated_when_file_replaced(self):
        scanner = GlobalScanner(cache=None)
        try:
            calls = []

            def probe(*a, **k):
                calls.append(1)
                return _media(self.path, os.path.getsize(self.path),
                              duration=float(len(calls)))

            self.assertEqual(self._run_once(scanner, probe).duration, 1.0)
            with open(self.path, "wb") as fh:
                fh.write(b"C" * 3000)
            self.assertEqual(self._run_once(scanner, probe).duration, 2.0)
        finally:
            scanner.stop()

    def test_stop_discards_inflight_result_and_clears_queue(self):
        scanner = GlobalScanner(cache=None)
        started = threading.Event()
        release = threading.Event()

        def slow_probe(*a, **k):
            started.set()
            release.wait(timeout=5.0)
            return _media(self.path, 1000)

        callbacks = []
        with mock.patch.object(MediaProbe, "probe_cached", side_effect=slow_probe):
            scanner.add_background_items([(self.path, lambda p, m: callbacks.append(m))])
            self.assertTrue(started.wait(timeout=3.0))
            scanner.stop(timeout=0.2)
            release.set()
            scanner.thread.join(timeout=3.0)
        self.assertFalse(scanner.thread.is_alive())
        self.assertEqual(callbacks, [])
        self.assertNotIn(self.path, scanner.processed_files)


class PreviewClipboardTests(unittest.TestCase):
    def tearDown(self):
        MediaPreview.cleanup()

    def test_stop_removes_unplayed_extracted_snippet(self):
        temp_dir = MediaPreview._ensure_temp_dir()
        fd, wav = tempfile.mkstemp(dir=temp_dir, suffix=".wav")
        os.close(fd)
        with MediaPreview._lock:
            MediaPreview._extracted_paths.add(wav)
        MediaPreview.stop()
        self.assertFalse(os.path.exists(wav))

    def test_clipboard_timeout_does_not_hang(self):
        class HungProc:
            returncode = None

            def communicate(self, input=None, timeout=None):
                raise subprocess.TimeoutExpired(cmd="pbcopy", timeout=timeout or 0)

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                return -9

        with mock.patch("trackremux.core.history.subprocess.Popen",
                        return_value=HungProc()):
            start = time.monotonic()
            self.assertFalse(copy_to_clipboard("hello"))
            self.assertLess(time.monotonic() - start, 5.0)

    def test_history_log_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp}):
                save_command(["ffmpeg", "-i", "a.mkv"], "a.mkv", "b.mkv")
            log = os.path.join(tmp, "trackremux", "history.log")
            self.assertEqual(os.stat(log).st_mode & 0o777, 0o600)
            self.assertEqual(
                os.stat(os.path.dirname(log)).st_mode & 0o777, 0o700
            )


class SingletonGroupTests(unittest.TestCase):
    def test_singletons_only_when_requested(self):
        movie = _media("/Movies/A.mkv", 1)
        ep = MediaFile(
            path="/Show/Show S01E01.mkv", filename="Show S01E01.mkv",
            tracks=[Track(index=0, codec_name="hevc", codec_type="video")],
        )
        self.assertEqual(BatchDetector.detect_groups([movie]), [])
        groups = BatchDetector.detect_groups([movie, ep], include_singletons=True)
        self.assertEqual(sorted(g.count for g in groups), [1, 1])
        self.assertEqual(
            sum(g.count for g in groups), 2,
            "every file accounted for exactly once",
        )


if __name__ == "__main__":
    unittest.main()
