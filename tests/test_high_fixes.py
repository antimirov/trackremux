import multiprocessing
import os
import shutil
import tempfile
import unittest
from unittest import mock

from trackremux.core.config import AppConfig
from trackremux.core.converter import MediaConverter
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.preview import MediaPreview
from trackremux.core.queue import QueuedTask, QueueManager
from trackremux.core.worker import QueueWorker
from trackremux.tui.batch_progress import BatchProgressView
from trackremux.tui.constants import KEY_ENTER, KEY_L_LOWER, KEY_SPACE
from trackremux.tui.editor import TrackEditor
from trackremux.tui.progress import atomic_finalize


def _make_hd_media(path: str) -> MediaFile:
    return MediaFile(
        path=path,
        filename=os.path.basename(path),
        duration=120.0,
        size_bytes=50_000_000,
        tracks=[
            Track(index=0, codec_name="hevc", codec_type="video", nb_frames=2880),
            Track(
                index=1,
                codec_name="dts",
                codec_type="audio",
                language="eng",
                profile="DTS-HD MA",
                channels=6,
            ),
        ],
    )


def _queue_stress_worker(queue_path: str, wid: int, count: int) -> None:
    qm = QueueManager(queue_file_path=queue_path)
    for i in range(count):
        media = _make_hd_media(f"/tmp/fake_{wid}_{i}.mkv")
        qm.add_task(media, OutputMode.LOCAL, False)


class HighFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_high_test_")

    def tearDown(self):
        MediaPreview.cleanup()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # Issue #2: QueueManager concurrency & unknown-field safety
    def test_queue_manager_multiprocess_add_no_lost_tasks(self):
        qpath = os.path.join(self.tmpdir, "queue.json")
        ctx = multiprocessing.get_context("spawn")
        procs = [
            ctx.Process(target=_queue_stress_worker, args=(qpath, wid, 12))
            for wid in range(4)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=30)
            self.assertEqual(p.exitcode, 0)

        qm = QueueManager(queue_file_path=qpath)
        self.assertEqual(len(qm.get_tasks()), 48)

    def test_queued_task_ignores_unknown_track_fields(self):
        task = QueuedTask(
            id="t1",
            media_file_dict={
                "path": "/tmp/a.mkv",
                "filename": "a.mkv",
                "duration": 10.0,
                "size_bytes": 100,
                "future_media_field": 123,
                "tracks": [
                    {
                        "index": 0,
                        "codec_name": "aac",
                        "codec_type": "audio",
                        "future_track_field": "ignored",
                    }
                ],
            },
            output_mode="local",
            convert_audio=False,
        )
        media = task.get_media_file()
        self.assertEqual(media.filename, "a.mkv")
        self.assertEqual(len(media.tracks), 1)
        self.assertEqual(media.tracks[0].codec_name, "aac")

    # Issue #3: QueueWorker HD audio fallback + staging cleanup
    def test_queue_worker_uses_hd_fallback_and_cleans_staging_on_fail(self):
        qpath = os.path.join(self.tmpdir, "queue.json")
        src = os.path.join(self.tmpdir, "movie.mkv")
        with open(src, "wb") as fh:
            fh.write(b"source")

        qm = QueueManager(queue_file_path=qpath)
        media = _make_hd_media(src)
        task = qm.add_task(media, OutputMode.REMOTE, convert_audio=True)
        worker = QueueWorker(qm)

        attempts = []

        class FakeProc:
            def __init__(self, rc, staging):
                self.pid = 99999
                self.returncode = rc
                self.stdout = iter(["frame=10\n", "progress=end\n"])
                self._staging = staging

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

        def fake_convert(mf, staging_path, convert_audio=False, codec_overrides=None):
            attempts.append(codec_overrides[0]["codec"] if codec_overrides else None)
            os.makedirs(os.path.dirname(staging_path), exist_ok=True)
            with open(staging_path, "wb") as sf:
                sf.write(b"partial")
            # First attempt (eac3) fails; second attempt (ac3) succeeds
            rc = 1 if len(attempts) == 1 else 0
            return FakeProc(rc, staging_path)

        with mock.patch.object(MediaConverter, "convert", side_effect=fake_convert), mock.patch(
            "trackremux.core.worker.save_command"
        ) as mock_save_cmd:
            worker._process_task(task)

        self.assertEqual(attempts, ["eac3", "ac3"])
        self.assertEqual(qm.get_tasks("completed")[0].id, task.id)
        mock_save_cmd.assert_called_once()
        out_file = os.path.join(self.tmpdir, "converted_movie.mkv")
        self.assertTrue(os.path.exists(out_file))

        # Now verify staging cleanup when all attempts fail
        task2 = qm.add_task(media, OutputMode.REMOTE, convert_audio=True)

        def fake_fail(mf, staging_path, convert_audio=False, codec_overrides=None):
            os.makedirs(os.path.dirname(staging_path), exist_ok=True)
            with open(staging_path, "wb") as sf:
                sf.write(b"bad")
            return FakeProc(1, staging_path)

        with mock.patch.object(MediaConverter, "convert", side_effect=fake_fail):
            worker._process_task(task2)

        staging_dir = os.path.join(self.tmpdir, ".trackremux_staging")
        self.assertEqual(os.listdir(staging_dir) if os.path.isdir(staging_dir) else [], [])

    # Issue #4: BatchProgressView nb_frames & fallback
    def test_batch_progress_uses_nb_frames_and_fallback(self):
        src = os.path.join(self.tmpdir, "ep01.mkv")
        with open(src, "wb") as fh:
            fh.write(b"ep01")
        media = _make_hd_media(src)
        batch_group = mock.Mock(name="Series S01", files=[media], count=1)

        class DummyApp:
            pass

        with mock.patch("threading.Thread"):
            view = BatchProgressView(
                DummyApp(), batch_group, media, back_view=None, output_mode=OutputMode.LOCAL, convert_audio=True
            )

        attempts = []

        class FakeProc:
            def __init__(self, rc):
                self.returncode = rc
                self.stdout = iter(["progress=end\n"])

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

        def fake_convert(mf, staging_path, convert_audio=False, codec_overrides=None):
            attempts.append(codec_overrides[0]["codec"] if codec_overrides else None)
            os.makedirs(os.path.dirname(staging_path), exist_ok=True)
            with open(staging_path, "wb") as sf:
                sf.write(b"ok")
            return FakeProc(1 if len(attempts) == 1 else 0)

        prev_cwd = os.getcwd()
        try:
            os.chdir(self.tmpdir)
            with mock.patch.object(MediaConverter, "convert", side_effect=fake_convert), mock.patch(
                "trackremux.tui.batch_progress.save_command"
            ):
                view._run_batch()
        finally:
            os.chdir(prev_cwd)

        self.assertEqual(view.total_frames, 2880)
        self.assertEqual(attempts, ["eac3", "ac3"])
        self.assertTrue(view.success)

    # Issue #5: atomic_finalize rollback + MediaPreview private temp dir
    def test_atomic_finalize_rolls_back_original_on_move_failure(self):
        final_path = os.path.join(self.tmpdir, "Movie.mkv")
        staging_dir = os.path.join(self.tmpdir, ".trackremux_staging")
        os.makedirs(staging_dir, exist_ok=True)
        staging_path = os.path.join(staging_dir, "Movie.mkv")

        with open(final_path, "wb") as fh:
            fh.write(b"ORIGINAL_DATA")
        with open(staging_path, "wb") as fh:
            fh.write(b"NEW_DATA")

        real_rename = os.rename
        call_count = 0

        def failing_second_rename(src, dst):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise OSError(13, "Simulated permission failure")
            return real_rename(src, dst)

        with mock.patch("trackremux.tui.progress.os.replace", side_effect=failing_second_rename), mock.patch(
            "trackremux.tui.progress.shutil.move", side_effect=OSError(13, "Simulated move failure")
        ):
            with self.assertRaises(OSError):
                atomic_finalize(staging_path, final_path, OutputMode.OVERWRITE)

        # Original must be restored at final_path!
        self.assertTrue(os.path.exists(final_path))
        with open(final_path, "rb") as fh:
            self.assertEqual(fh.read(), b"ORIGINAL_DATA")

    def test_media_preview_uses_unique_private_temp_files_and_cleans_up(self):
        fake_media = os.path.join(self.tmpdir, "clip.mkv")

        def fake_popen(cmd, **_kwargs):
            out = cmd[-1]
            with open(out, "wb") as fh:
                fh.write(b"RIFFWAVE")
            proc = mock.Mock()
            proc.wait.return_value = 0
            proc.poll.return_value = 0
            return proc

        with mock.patch("trackremux.core.preview.subprocess.Popen", side_effect=fake_popen):
            p1 = MediaPreview.extract_snippet(fake_media, "audio", 0)
            p2 = MediaPreview.extract_snippet(fake_media, "audio", 0)

        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)
        self.assertNotEqual(p1, p2)
        assert p1 is not None and p2 is not None
        self.assertEqual(os.stat(os.path.dirname(p1)).st_mode & 0o777, 0o700)

        MediaPreview._current_wav_path = p1
        MediaPreview.stop()
        self.assertFalse(os.path.exists(p1))
        MediaPreview.cleanup()
        self.assertFalse(os.path.exists(p2))

    # Issue #6: TrackEditor empty-track safety + colliding track.index discard + language change tracking
    def test_track_editor_handles_empty_tracks_and_colliding_indices_on_discard(self):
        class DummyStdscr:
            def getmaxyx(self):
                return (30, 120)

        class DummyApp:
            stdscr = DummyStdscr()
            config = AppConfig()
            mouse_enabled = False

            class settings:
                convert_audio = False
                output_mode = OutputMode.LOCAL
                output_mode_chosen = False
                profile_hint_dismissed = False

        empty_media = MediaFile(path=os.path.join(self.tmpdir, "broken.mkv"), filename="broken.mkv")
        with mock.patch("threading.Thread"):
            ed_empty = TrackEditor(DummyApp(), empty_media)
        # Should not raise IndexError
        ed_empty.handle_input(KEY_SPACE)
        ed_empty.handle_input(KEY_ENTER)
        ed_empty.handle_input(KEY_L_LOWER)
        ed_empty.handle_input(ord("d"))

        # Donor/external track with colliding index=1
        main_t0 = Track(index=0, codec_name="hevc", codec_type="video", enabled=True)
        main_t1 = Track(index=1, codec_name="ac3", codec_type="audio", language="eng", enabled=True)
        donor_t1 = Track(
            index=1,
            codec_name="ac3",
            codec_type="audio",
            language="ukr",
            enabled=True,
            source_path="/tmp/donor.mkv",
            trackremux_id=2,
        )
        media = MediaFile(
            path=os.path.join(self.tmpdir, "film.mkv"),
            filename="film.mkv",
            tracks=[main_t0, main_t1, donor_t1],
        )
        with mock.patch("threading.Thread"):
            ed = TrackEditor(DummyApp(), media)

        # Language change triggers _has_changes() (mutate editor's deep-copied tracks)
        ed_t0, ed_t1, ed_donor = ed.media_file.tracks
        ed_t1.language = "jpn"
        self.assertTrue(ed._has_changes())

        # Toggle & reorder & discard cleanly restores both index=1 tracks without collision
        ed_donor.enabled = False
        ed.media_file.tracks = [ed_t0, ed_donor, ed_t1]
        ed._restore_initial_state()
        self.assertFalse(ed._has_changes())
        self.assertEqual([t.language for t in ed.media_file.tracks], ["eng", "ukr"] if len(ed.media_file.tracks) == 2 else [None, "eng", "ukr"])
        self.assertTrue(ed_donor.enabled)


if __name__ == "__main__":
    unittest.main()
