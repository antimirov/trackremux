import multiprocessing
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from trackremux.core.cache import ProbeCache, compute_mini_hash
from trackremux.core.models import MediaFile, Track
from trackremux.core.probe import MediaProbe
from trackremux.core.scanner import GlobalScanner
from trackremux.tui.explorer import FileExplorer


def _make_sample_media(path: str, size_bytes: int, duration: float = 123.4) -> MediaFile:
    return MediaFile(
        path=path,
        filename=os.path.basename(path),
        duration=duration,
        size_bytes=size_bytes,
        tracks=[
            Track(
                index=0,
                codec_name="hevc",
                codec_type="video",
                width=1920,
                height=1080,
                pix_fmt="yuv420p10le",
                color_space="bt2020nc",
                nb_frames=2960,
                is_default=True,
            ),
            Track(
                index=1,
                codec_name="dts",
                codec_type="audio",
                language="eng",
                profile="DTS-HD MA",
                channels=6,
                channel_layout="5.1(side)",
                bit_rate=3500000,
                bit_rate_is_estimated=True,
                tags={"title": "Surround 5.1", "language": "eng"},
                is_default=True,
            ),
            Track(
                index=2,
                codec_name="subrip",
                codec_type="subtitle",
                language="eng",
                tags={"title": "English SDH", "language": "eng"},
                is_sdh_disposition=True,
            ),
        ],
    )


def _worker_process_stress(db_path: str, work_dir: str, worker_id: int, count: int) -> None:
    cache = ProbeCache(db_path=db_path)
    try:
        for i in range(count):
            fname = f"movie_{worker_id}_{i % 15}.mkv"
            fpath = os.path.join(work_dir, fname)
            with open(fpath, "wb") as fh:
                fh.write(f"header-{worker_id}-{i}".encode("utf-8") + b"\x00" * 1024)
            st = os.stat(fpath)
            media = _make_sample_media(fpath, st.st_size, duration=100.0 + i)
            cache.put(fpath, media, size_bytes=st.st_size, mtime_ns=st.st_mtime_ns)
            got = cache.get(fpath, size_bytes=st.st_size, mtime_ns=st.st_mtime_ns)
            assert got is not None
            assert got.path == fpath
            assert len(got.tracks) == 3
    finally:
        cache.close()


class ProbeCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_cache_test_")
        self.db_path = os.path.join(self.tmpdir, "probe_cache.db")
        self.cache = ProbeCache(db_path=self.db_path)

    def tearDown(self):
        self.cache.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _create_file(self, rel_path: str, content: bytes) -> str:
        full_path = os.path.join(self.tmpdir, rel_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as fh:
            fh.write(content)
        return full_path

    def test_mini_hash_head_tail_and_size(self):
        small_a = self._create_file("small_a.mkv", b"abc123")
        small_b = self._create_file("small_b.mkv", b"abc124")
        self.assertNotEqual(compute_mini_hash(small_a), compute_mini_hash(small_b))

        large_payload = b"HEAD" + (b"\x11" * 200_000) + b"TAIL"
        large_a = self._create_file("large_a.mkv", large_payload)
        large_b = self._create_file("large_b.mkv", b"XEAD" + (b"\x11" * 200_000) + b"TAIL")
        large_c = self._create_file("large_c.mkv", b"HEAD" + (b"\x11" * 200_000) + b"TAIX")
        h_a = compute_mini_hash(large_a)
        self.assertNotEqual(h_a, compute_mini_hash(large_b))
        self.assertNotEqual(h_a, compute_mini_hash(large_c))

    def test_mount_agnostic_hit_and_path_rebinding(self):
        payload = b"MKV_HEADER" + os.urandom(150_000) + b"MKV_TAIL"
        path_mount1 = self._create_file("Media/Movies/Inception (2010).mkv", payload)
        path_mount2 = self._create_file("Media2/Movies/Inception (2010).mkv", payload)

        st1 = os.stat(path_mount1)
        os.utime(path_mount2, ns=(st1.st_atime_ns, st1.st_mtime_ns))

        media1 = _make_sample_media(path_mount1, st1.st_size)
        self.cache.put(path_mount1, media1)

        # Lookup via get_many under a different mount point
        st2 = os.stat(path_mount2)
        hits = self.cache.get_many(
            os.path.dirname(path_mount2),
            {"Inception (2010).mkv": (st2.st_size, st2.st_mtime_ns)},
        )
        self.assertIn("Inception (2010).mkv", hits)
        hit = hits["Inception (2010).mkv"]
        self.assertEqual(hit.path, path_mount2)
        self.assertEqual(hit.filename, "Inception (2010).mkv")
        self.assertEqual(len(hit.tracks), 3)
        self.assertEqual(hit.tracks[1].profile, "DTS-HD MA")
        self.assertTrue(hit.tracks[1].bit_rate_is_estimated)
        # Different inode (other mount): hit only after mini-hash verification,
        # so it no longer needs ensure_verified().
        self.assertFalse(getattr(hit, "_from_disk_cache", True))

    def test_different_server_same_mount_name_misses(self):
        path_a = self._create_file("serverA/Media/Movies/Dune.mkv", b"A" * 100_000)
        st_a = os.stat(path_a)
        self.cache.put(path_a, _make_sample_media(path_a, st_a.st_size))

        # Different size on server B at identical path name -> miss
        path_b = self._create_file("serverB/Media/Movies/Dune.mkv", b"B" * 100_512)
        self.assertIsNone(self.cache.get(path_b))

    def test_mtime_drift_fallback_via_mini_hash(self):
        payload = b"UNIQUE_MEDIA_HEADER" + b"\x22" * 140_000 + b"END"
        fpath = self._create_file("Movies/Arrival.mkv", payload)
        st = os.stat(fpath)
        self.cache.put(fpath, _make_sample_media(fpath, st.st_size))

        # Shift mtime by +60 seconds (e.g., copied without -p or SMB rounding)
        new_mtime_ns = st.st_mtime_ns + 60_000_000_000
        os.utime(fpath, ns=(st.st_atime_ns, new_mtime_ns))

        # Bulk stat-only lookup misses old mtime
        self.assertEqual(
            self.cache.get_many(
                os.path.dirname(fpath),
                {"Arrival.mkv": (st.st_size, new_mtime_ns)},
            ),
            {},
        )

        # Single get() falls back to mini_hash, hits, and refreshes mtime_ns in DB
        hit = self.cache.get(fpath)
        self.assertIsNotNone(hit)
        self.assertFalse(getattr(hit, "_from_disk_cache", True))

        # Subsequent bulk lookup now hits with zero file reads
        hits = self.cache.get_many(
            os.path.dirname(fpath),
            {"Arrival.mkv": (st.st_size, new_mtime_ns)},
        )
        self.assertIn("Arrival.mkv", hits)

    def test_ensure_verified_detects_same_size_mtime_tamper(self):
        fpath = self._create_file("Movies/Tampered.mkv", b"ORIGINAL_HEAD" + b"\x00" * 150_000)
        st = os.stat(fpath)
        self.cache.put(fpath, _make_sample_media(fpath, st.st_size, duration=100.0))

        # Identity-matched bulk hit is served unverified (flagged for verify).
        hits = self.cache.get_many(
            os.path.dirname(fpath),
            {"Tampered.mkv": (st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino)},
        )
        cached_media = hits["Tampered.mkv"]
        self.assertTrue(getattr(cached_media, "_from_disk_cache", False))

        # Overwrite header bytes in place, preserving size/mtime/inode.
        with open(fpath, "r+b") as fh:
            fh.write(b"MODIFIED_HEAD")
        os.utime(fpath, ns=(st.st_atime_ns, st.st_mtime_ns))

        # Without identity, get_many hash-verifies and rejects the stale row.
        self.assertEqual(
            self.cache.get_many(
                os.path.dirname(fpath),
                {"Tampered.mkv": (st.st_size, st.st_mtime_ns)},
            ),
            {},
        )

        # Re-cache the original layout, then ensure_verified must re-probe.
        self.cache.put(
            fpath,
            _make_sample_media(fpath, st.st_size, duration=100.0),
            mini_hash=compute_mini_hash(fpath, st.st_size),
        )
        # Restore a stale hash to simulate the pre-tamper row.
        assert self.cache._conn is not None
        self.cache._conn.execute(
            "UPDATE probe_cache SET mini_hash='stale' WHERE filename='Tampered.mkv'"
        )
        self.cache._conn.commit()
        cached_media = self.cache.get_many(
            os.path.dirname(fpath),
            {"Tampered.mkv": (st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino)},
        )["Tampered.mkv"]
        fresh_media = _make_sample_media(fpath, st.st_size, duration=222.0)
        with mock.patch.object(MediaProbe, "probe", return_value=fresh_media) as mock_probe:
            verified = MediaProbe.ensure_verified(cached_media, cache=self.cache)
            mock_probe.assert_called_once_with(fpath)
            self.assertEqual(verified.duration, 222.0)

        # Now cache holds updated mini_hash -> second verify does NOT re-probe
        cached_again = self.cache.get(fpath)
        assert cached_again is not None
        with mock.patch.object(MediaProbe, "probe") as mock_probe2:
            verified2 = MediaProbe.ensure_verified(cached_again, cache=self.cache)
            mock_probe2.assert_not_called()
            self.assertEqual(verified2.duration, 222.0)

    def test_global_scanner_uses_cache_and_force_refreshes(self):
        fpath = self._create_file("Movies/CachedFilm.mkv", b"DATA" * 40_000)
        st = os.stat(fpath)
        sample = _make_sample_media(fpath, st.st_size, duration=150.0)

        # First scanner: cache miss -> calls MediaProbe.probe once
        scanner1 = GlobalScanner(cache=self.cache)
        done1 = threading.Event()
        results1 = []
        with mock.patch.object(MediaProbe, "probe", return_value=sample) as mock_probe:
            scanner1.add_background_items(
                [(fpath, lambda p, m: (results1.append(m), done1.set()))]
            )
            self.assertTrue(done1.wait(timeout=3.0))
            mock_probe.assert_called_once_with(fpath)
        scanner1.stop()

        # Second scanner (new process/session): hits disk cache -> zero ffprobe calls
        scanner2 = GlobalScanner(cache=self.cache)
        done2 = threading.Event()
        results2 = []
        with mock.patch.object(MediaProbe, "probe") as mock_probe2:
            scanner2.add_background_items(
                [(fpath, lambda p, m: (results2.append(m), done2.set()))]
            )
            self.assertTrue(done2.wait(timeout=3.0))
            mock_probe2.assert_not_called()
        self.assertEqual(results2[0].duration, 150.0)

        # Force rescan bypasses cache and updates DB
        updated = _make_sample_media(fpath, st.st_size, duration=199.0)
        done3 = threading.Event()
        results3 = []
        with mock.patch.object(MediaProbe, "probe", return_value=updated) as mock_probe3:
            scanner2.add_priority_items(
                [(fpath, lambda p, m: (results3.append(m), done3.set()))],
                force=True,
            )
            self.assertTrue(done3.wait(timeout=3.0))
            mock_probe3.assert_called_once_with(fpath)
        self.assertEqual(results3[0].duration, 199.0)
        scanner2.stop()

    def test_multiprocess_wal_concurrency_no_corruption(self):
        ctx = multiprocessing.get_context("spawn")
        procs = []
        for wid in range(6):
            wdir = os.path.join(self.tmpdir, f"w_{wid}")
            os.makedirs(wdir, exist_ok=True)
            p = ctx.Process(
                target=_worker_process_stress,
                args=(self.db_path, wdir, wid, 30),
            )
            p.start()
            procs.append(p)

        for p in procs:
            p.join(timeout=30)
            self.assertEqual(p.exitcode, 0)

        conn = sqlite3.connect(self.db_path)
        try:
            integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
            count = conn.execute("SELECT COUNT(*) FROM probe_cache;").fetchone()[0]
        finally:
            conn.close()

        self.assertEqual(integrity, "ok")
        self.assertGreaterEqual(count, 6 * 15)

    def test_file_explorer_loads_cache_and_submits_only_uncached(self):
        from trackremux.core.donor import DonorCache

        movie_dir = os.path.join(self.tmpdir, "Movies")
        cached_path = self._create_file("Movies/Cached.mkv", b"C" * 80_000)
        uncached_path = self._create_file("Movies/Uncached.mkv", b"U" * 80_000)
        conv_path = self._create_file("Movies/converted_Cached.mkv", b"X" * 10_000)
        _ = conv_path

        st_c = os.stat(cached_path)
        self.cache.put(cached_path, _make_sample_media(cached_path, st_c.st_size, duration=111.0))

        st_u = os.stat(uncached_path)
        uncached_media = _make_sample_media(uncached_path, st_u.st_size, duration=222.0)

        scanner = GlobalScanner(cache=self.cache)
        donor_cache = DonorCache()

        class DummyApp:
            stdscr = None
            scanner: GlobalScanner | None = None
            donor_cache: DonorCache | None = None

        app = DummyApp()
        app.scanner = scanner
        app.donor_cache = donor_cache

        probed_calls = []

        def fake_probe(path):
            probed_calls.append(path)
            return uncached_media

        with mock.patch("trackremux.tui.explorer.get_probe_cache", return_value=self.cache), mock.patch.object(
            MediaProbe, "probe", side_effect=fake_probe
        ):
            explorer = FileExplorer(app, movie_dir)
            # Wait for _async_load and background scan of the single uncached file
            import time

            deadline = time.time() + 3.0
            while time.time() < deadline:
                if not explorer.loading and explorer.probed_count == 2:
                    break
                time.sleep(0.02)

            self.assertFalse(explorer.loading)
            self.assertEqual(explorer.probed_count, 2)
            self.assertEqual(probed_calls, [uncached_path])
            self.assertTrue(explorer.metadata.get("Cached.mkv_has_converted"))
            self.assertEqual(len(donor_cache._registry), 2)
        scanner.stop()

    def test_global_scanner_and_explorer_surface_probe_errors(self):
        import time

        movie_dir = os.path.join(self.tmpdir, "MoviesErr")
        broken_path = self._create_file("MoviesErr/Broken.mkv", b"B" * 80_000)

        scanner = GlobalScanner(cache=self.cache)

        class DummyScreen:
            def __init__(self):
                self.lines = []

            def erase(self):
                self.lines.clear()

            def getmaxyx(self):
                return (24, 100)

            def attron(self, *args):
                pass

            def attroff(self, *args):
                pass

            def addstr(self, y, x, text, *args):
                self.lines.append((y, x, text))

            def refresh(self):
                pass

        class DummyApp:
            mouse_enabled = False

            def __init__(self):
                self.stdscr = DummyScreen()
                self.scanner = scanner

        app = DummyApp()

        def failing_probe(_path):
            raise Exception("ffprobe failed: Library not loaded: libx265.217.dylib")

        with mock.patch("trackremux.tui.explorer.get_probe_cache", return_value=self.cache), mock.patch.object(
            MediaProbe, "probe", side_effect=failing_probe
        ), mock.patch("curses.color_pair", return_value=0):
            explorer = FileExplorer(app, movie_dir)
            deadline = time.time() + 3.0
            while time.time() < deadline:
                if not explorer.loading and explorer.probed_count == 1:
                    break
                time.sleep(0.02)

            self.assertFalse(explorer.loading)
            self.assertEqual(explorer.probed_count, 1)
            self.assertEqual(explorer.total_count, 1)
            self.assertEqual(explorer.probe_error_count, 1)
            assert explorer.last_probe_error is not None
            self.assertIn("libx265.217.dylib", explorer.last_probe_error)
            self.assertIn(broken_path, scanner.processed_files)
            self.assertIsNotNone(scanner.processed_files[broken_path].probe_error)

            explorer.draw()
            rendered = "\n".join(text for _, _, text in app.stdscr.lines)
            self.assertIn("Scan Complete (1 failed)", rendered)
            self.assertIn("PROBE ERROR", rendered)
            self.assertIn("Probe error: ffprobe failed: Library not loaded: libx265.217.dylib", rendered)
        scanner.stop()

    def test_dir_snapshot_roundtrip_and_corrupt_handling(self):
        target_dir = os.path.join(self.tmpdir, "movies")
        os.makedirs(target_dir, exist_ok=True)
        self.assertIsNone(self.cache.get_dir_snapshot(target_dir))

        self.cache.put_dir_snapshot(
            target_dir,
            dirs=["Sub"],
            files=["Film.mkv"],
            file_stats={"Film.mkv": (12345, 999)},
            local_converted={"converted_Film.mkv"},
        )
        snap = self.cache.get_dir_snapshot(target_dir)
        assert snap is not None
        dirs, files, file_stats, local_converted = snap
        self.assertEqual(dirs, ["Sub"])
        self.assertEqual(files, ["Film.mkv"])
        self.assertEqual(file_stats, {"Film.mkv": (12345, 999)})
        self.assertIsInstance(file_stats["Film.mkv"], tuple)
        self.assertEqual(local_converted, {"converted_Film.mkv"})

        # Corrupt JSON returns None safely
        assert self.cache._conn is not None
        self.cache._conn.execute(
            "UPDATE dir_snapshot SET entries_json = ? WHERE dir_path = ?",
            ("{bad", os.path.normpath(os.path.abspath(target_dir))),
        )
        self.cache._conn.commit()
        self.assertIsNone(self.cache.get_dir_snapshot(target_dir))

    def test_scanner_pauses_background_queue_on_busy_volume(self):
        movie_vol = "/Volumes/Media/Movies/a.mkv"
        local_vol = os.path.join(self.tmpdir, "local.mkv")
        with open(local_vol, "wb") as fh:
            fh.write(b"x")

        done: list[str] = []
        done_evt = __import__("threading").Event()

        def pause_fn(path: str) -> bool:
            return path.startswith("/Volumes/Media")

        scanner = GlobalScanner(cache=self.cache, should_pause_background=pause_fn)
        try:
            scanner.add_background_items(
                [
                    (movie_vol, lambda p, _m: done.append(p)),
                    (local_vol, lambda p, _m: (done.append(p), done_evt.set())),
                ]
            )
            fake_media = MediaFile(path=local_vol, filename="local.mkv")
            with mock.patch.object(MediaProbe, "probe_cached", return_value=fake_media):
                self.assertTrue(done_evt.wait(timeout=2.0))
            self.assertEqual(done, [local_vol])
            with scanner.queue_lock:
                self.assertEqual([item[0] for item in scanner.background_queue], [movie_vol])

            # Explicit priority items still run even on the paused volume
            prio_evt = __import__("threading").Event()
            with mock.patch.object(
                MediaProbe, "probe_cached", return_value=MediaFile(path=movie_vol, filename="a.mkv")
            ), mock.patch("os.path.exists", return_value=True):
                scanner.add_priority_items([(movie_vol, lambda _p, _m: prio_evt.set())])
                self.assertTrue(prio_evt.wait(timeout=2.0))
        finally:
            scanner.stop()


if __name__ == "__main__":
    unittest.main()
