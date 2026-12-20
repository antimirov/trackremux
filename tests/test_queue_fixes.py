import glob
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from trackremux.cli import run_cli
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.queue import (
    QueuedTask,
    QueueManager,
    register_active_task,
    unregister_active_task,
)
from trackremux.core.worker import QueueWorker


def _make_media(path: str) -> MediaFile:
    return MediaFile(
        path=path,
        filename=os.path.basename(path),
        duration=10.0,
        size_bytes=100,
        tracks=[Track(index=0, codec_name="hevc", codec_type="video")],
    )


class QueueSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_qfix_")
        self.qpath = os.path.join(self.tmpdir, "queue.json")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_corrupt_queue_json_is_backed_up_not_silently_wiped(self):
        with open(self.qpath, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        qm = QueueManager(queue_file_path=self.qpath)
        backups = glob.glob(self.qpath + ".corrupt.*")
        self.assertEqual(len(backups), 1)
        with open(backups[0], encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "{not valid json")
        qm.add_task(_make_media(os.path.join(self.tmpdir, "a.mkv")), OutputMode.LOCAL, False)
        self.assertEqual(len(qm.get_tasks()), 1)

    def test_from_dict_ignores_unknown_fields(self):
        task = QueuedTask.create(
            _make_media(os.path.join(self.tmpdir, "a.mkv")), OutputMode.LOCAL, False
        )
        raw = task.to_dict()
        raw["future_field"] = "value"
        restored = QueuedTask.from_dict(raw)
        self.assertEqual(restored.id, task.id)

    def test_get_next_pending_claims_atomically_and_blocks_duplicate(self):
        qm = QueueManager(queue_file_path=self.qpath)
        task = qm.add_task(_make_media(os.path.join(self.tmpdir, "a.mkv")), OutputMode.LOCAL, False)
        claimed = qm.get_next_pending()
        assert claimed is not None
        self.assertEqual(claimed.id, task.id)
        self.assertEqual(claimed.status, "running")
        self.assertIsNone(qm.get_next_pending())

    def test_unverified_pid_and_non_positive_pid_are_never_killed(self):
        qm = QueueManager(queue_file_path=self.qpath)
        with mock.patch("os.kill") as mock_kill:
            self.assertFalse(qm._is_ffmpeg_pid(0))
            self.assertFalse(qm._is_ffmpeg_pid(-1))
            qm._terminate_ffmpeg_pid(0, "t0")
            mock_kill.assert_not_called()

        with (
            mock.patch.object(qm, "_is_pid_running", return_value=True),
            mock.patch.object(qm, "_get_process_command", return_value="python3 unrelated.py"),
            mock.patch("os.kill") as mock_kill,
        ):
            self.assertFalse(qm._is_ffmpeg_pid(4242))
            self.assertFalse(qm._is_owner_alive(4242))
            qm._terminate_ffmpeg_pid(4242, "t1")
            mock_kill.assert_not_called()

    def test_clean_stale_tasks_skips_active_in_process_task(self):
        qm = QueueManager(queue_file_path=self.qpath)
        task = qm.add_task(_make_media(os.path.join(self.tmpdir, "a.mkv")), OutputMode.LOCAL, False)
        claimed = qm.get_next_pending()
        assert claimed is not None
        register_active_task(task.id)
        try:
            qm.clean_stale_tasks()
            self.assertEqual(qm.get_tasks()[0].status, "running")
        finally:
            unregister_active_task(task.id)

    def test_remove_task_refuses_running_and_missing_and_allows_unique_prefix(self):
        qm = QueueManager(queue_file_path=self.qpath)
        t1 = qm.add_task(_make_media(os.path.join(self.tmpdir, "a.mkv")), OutputMode.LOCAL, False)
        qm.update_task_status(t1.id, "running")
        self.assertFalse(qm.remove_task(t1.id))
        qm.update_task_status(t1.id, "pending")
        self.assertFalse(qm.remove_task("does-not-exist"))
        self.assertTrue(qm.remove_task(t1.id[:8], allow_prefix=True))
        self.assertEqual(qm.get_tasks(), [])

        with mock.patch("trackremux.cli.QueueManager", return_value=qm):
            rc = run_cli(["queue", "remove", "missing-id"])
        self.assertEqual(rc, 1)

    def test_retry_failed_tasks_clears_error_atomically(self):
        qm = QueueManager(queue_file_path=self.qpath)
        t1 = qm.add_task(_make_media(os.path.join(self.tmpdir, "a.mkv")), OutputMode.LOCAL, False)
        qm.update_task_status(t1.id, "failed", "boom")
        self.assertEqual(qm.retry_failed_tasks(), 1)
        reloaded = qm.get_tasks()[0]
        self.assertEqual(reloaded.status, "pending")
        self.assertIsNone(reloaded.error_message)

    def test_set_task_ffmpeg_pid_requires_running_status(self):
        qm = QueueManager(queue_file_path=self.qpath)
        t1 = qm.add_task(_make_media(os.path.join(self.tmpdir, "a.mkv")), OutputMode.LOCAL, False)
        qm.set_task_ffmpeg_pid(t1.id, 9999)
        self.assertIsNone(qm.get_tasks()[0].ffmpeg_pid)

    def test_worker_callback_error_keeps_completed_and_interrupt_resets_pending(self):
        src = os.path.join(self.tmpdir, "a.mkv")
        out_file = os.path.join(self.tmpdir, "converted_a.mkv")
        with open(src, "wb") as fh:
            fh.write(b"x")
        qm = QueueManager(queue_file_path=self.qpath)
        t1 = qm.add_task(_make_media(src), OutputMode.LOCAL, False)
        worker = QueueWorker(qm)
        worker.on_task_completed = mock.Mock(side_effect=RuntimeError("ui boom"))

        with (
            mock.patch(
                "trackremux.core.worker.resolve_output_path", return_value=out_file
            ),
            mock.patch(
                "trackremux.core.worker.resolve_staging_path", return_value=out_file + ".tmp"
            ),
            mock.patch(
                "trackremux.core.worker.MediaConverter.run_with_fallback",
                return_value=(True, 0, ["ffmpeg"], False),
            ),
            mock.patch("trackremux.core.worker.atomic_finalize"),
            mock.patch("trackremux.core.worker.save_command"),
        ):
            worker._process_task(t1)
        self.assertEqual(qm.get_tasks()[0].status, "completed")

        t2 = qm.add_task(_make_media(src), OutputMode.LOCAL, False)
        with (
            mock.patch(
                "trackremux.core.worker.resolve_output_path", return_value=out_file
            ),
            mock.patch(
                "trackremux.core.worker.resolve_staging_path", return_value=out_file + ".tmp"
            ),
            mock.patch(
                "trackremux.core.worker.MediaConverter.run_with_fallback",
                side_effect=KeyboardInterrupt,
            ),
        ):
            with self.assertRaises(KeyboardInterrupt):
                worker._process_task(t2)
        t2_after = next(t for t in qm.get_tasks() if t.id == t2.id)
        self.assertEqual(t2_after.status, "pending")
        self.assertIsNone(t2_after.ffmpeg_pid)

    def test_reload_if_changed_detects_equal_size_atomic_replace(self):
        qm = QueueManager(queue_file_path=self.qpath)
        t1 = qm.add_task(_make_media(os.path.join(self.tmpdir, "a.mkv")), OutputMode.LOCAL, False)
        with open(self.qpath, encoding="utf-8") as fh:
            data = json.load(fh)
        data[0]["status"] = "running"  # same 7-byte length as "pending"
        tmp = self.qpath + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, self.qpath)
        self.assertTrue(qm.reload_if_changed())
        self.assertEqual(qm.get_tasks()[0].id, t1.id)
        self.assertEqual(qm.get_tasks()[0].status, "running")

    def test_worker_captures_last_ffmpeg_error_line(self):
        src = os.path.join(self.tmpdir, "movie.mkv")
        out_file = os.path.join(self.tmpdir, "converted_movie.mkv")
        with open(src, "wb") as fh:
            fh.write(b"x")
        qm = QueueManager(queue_file_path=self.qpath)
        task = qm.add_task(_make_media(src), OutputMode.LOCAL, False)
        worker = QueueWorker(qm)

        def fake_run(*_args, on_attempt_start=None, on_line=None, **_kwargs):
            if on_attempt_start:
                on_attempt_start(None, ["ffmpeg"], "copy")
            if on_line:
                for line in (
                    "ffmpeg version 7.0",
                    "frame=42",
                    "progress=continue",
                    "Error submitting packet to muxer: Input/output error",
                    "Conversion failed!",
                ):
                    on_line(line + "\n")
            return False, 251, ["ffmpeg"], False

        with (
            mock.patch("trackremux.core.worker.resolve_output_path", return_value=out_file),
            mock.patch(
                "trackremux.core.worker.resolve_staging_path", return_value=out_file + ".tmp"
            ),
            mock.patch(
                "trackremux.core.worker.MediaConverter.run_with_fallback",
                side_effect=fake_run,
            ),
        ):
            worker._process_task(task)

        failed = next(t for t in qm.get_tasks() if t.id == task.id)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(
            failed.error_message,
            "Process exited with code 251: Error submitting packet to muxer: Input/output error",
        )

    def test_move_task_reorders_pending_and_anchors_non_pending(self):
        qm = QueueManager(queue_file_path=self.qpath)
        t_comp = qm.add_task(_make_media(os.path.join(self.tmpdir, "c.mkv")), OutputMode.LOCAL, False)
        t_p1 = qm.add_task(_make_media(os.path.join(self.tmpdir, "p1.mkv")), OutputMode.LOCAL, False)
        t_run = qm.add_task(_make_media(os.path.join(self.tmpdir, "r.mkv")), OutputMode.LOCAL, False)
        t_p2 = qm.add_task(_make_media(os.path.join(self.tmpdir, "p2.mkv")), OutputMode.LOCAL, False)
        t_p3 = qm.add_task(_make_media(os.path.join(self.tmpdir, "p3.mkv")), OutputMode.LOCAL, False)
        qm.update_task_status(t_comp.id, "completed")
        qm.update_task_status(t_run.id, "running")

        # Cannot move non-pending or missing tasks
        self.assertFalse(qm.move_task(t_comp.id, "down"))
        self.assertFalse(qm.move_task(t_run.id, "up"))
        self.assertFalse(qm.move_task("nonexistent", "up"))
        self.assertFalse(qm.move_task(t_p1.id, "up"))  # already first pending

        # Move p2 up -> swaps across anchored running task directly with p1
        self.assertTrue(qm.move_task(t_p2.id[:8], "up", allow_prefix=True))
        self.assertEqual(
            [t.id for t in qm.get_tasks()],
            [t_comp.id, t_p2.id, t_run.id, t_p1.id, t_p3.id],
        )

        # Move p3 to top and p2 to bottom while keeping completed/running anchored
        self.assertTrue(qm.move_task(t_p3.id, "top"))
        self.assertEqual(
            [t.id for t in qm.get_tasks()],
            [t_comp.id, t_p3.id, t_run.id, t_p2.id, t_p1.id],
        )
        self.assertTrue(qm.move_task(t_p3.id, "bottom"))
        self.assertEqual(
            [t.id for t in qm.get_tasks()],
            [t_comp.id, t_p2.id, t_run.id, t_p1.id, t_p3.id],
        )
        self.assertTrue(qm.move_task(t_p2.id, "down"))
        self.assertEqual(
            [t.id for t in qm.get_tasks()],
            [t_comp.id, t_p1.id, t_run.id, t_p2.id, t_p3.id],
        )


if __name__ == "__main__":
    unittest.main()
