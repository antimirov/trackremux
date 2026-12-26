import errno
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

from trackremux.__main__ import do_cleanup
from trackremux.cli import run_cleanup, run_cli
from trackremux.core.converter import MediaConverter
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.queue import QueueManager
from trackremux.core.worker import QueueWorker
from trackremux.tui.progress import (
    STAGING_DIR,
    TRASH_DIR,
    atomic_finalize,
    resolve_batch_output_path,
)


class TestCleanupFinalizeConverterSafety(unittest.TestCase):
    def test_run_cleanup_uses_atomic_rmdir_for_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = os.path.join(tmp, STAGING_DIR)
            os.makedirs(staging)
            # Simulate a concurrent worker creating a file between walk and removal
            orig_rmdir = os.rmdir

            def rmdir_with_race(path):
                with open(os.path.join(path, "active.mkv"), "wb") as f:
                    f.write(b"in-progress")
                return orig_rmdir(path)

            with patch("os.rmdir", side_effect=rmdir_with_race):
                rc = run_cleanup(tmp, as_json=True)
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(os.path.join(staging, "active.mkv")))

    def test_do_cleanup_returns_nonzero_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            trash = os.path.join(tmp, TRASH_DIR)
            os.makedirs(trash)
            with patch("shutil.rmtree", side_effect=PermissionError("denied")):
                rc = do_cleanup(tmp)
            self.assertEqual(rc, 1)

    def test_atomic_finalize_rejects_symlink_to_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = os.path.join(tmp, "real_dir")
            os.makedirs(target_dir)
            dir_link = os.path.join(tmp, "dir_link")
            os.symlink(target_dir, dir_link)
            staging = os.path.join(tmp, "staged.mkv")
            open(staging, "wb").close()
            with self.assertRaises(IsADirectoryError):
                atomic_finalize(staging, dir_link, OutputMode.REMOTE)
            self.assertTrue(os.path.islink(dir_link))

    def test_atomic_finalize_surfaces_trash_path_when_rollback_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            orig = os.path.join(tmp, "movie.mkv")
            with open(orig, "wb") as f:
                f.write(b"original")
            staging = os.path.join(tmp, "staged.mkv")
            with open(staging, "wb") as f:
                f.write(b"new")

            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(src, dst):
                calls["n"] += 1
                if calls["n"] == 1:
                    return real_replace(src, dst)  # orig -> trash succeeds
                raise OSError(errno.EACCES, "permission denied")  # finalize & rollback both fail

            with patch("os.replace", side_effect=flaky_replace):
                with self.assertRaises(RuntimeError) as ctx:
                    atomic_finalize(staging, orig, OutputMode.OVERWRITE)
            self.assertIn(TRASH_DIR, str(ctx.exception))

    def test_atomic_finalize_cleans_broken_symlink_in_trash(self):
        with tempfile.TemporaryDirectory() as tmp:
            target_link = os.path.join(tmp, "movie.mkv")
            os.symlink("nonexistent_rel_target.mkv", target_link)
            staging = os.path.join(tmp, "staged.mkv")
            with open(staging, "wb") as f:
                f.write(b"new")
            atomic_finalize(staging, target_link, OutputMode.OVERWRITE)
            self.assertFalse(os.path.exists(os.path.join(tmp, TRASH_DIR)))

    def test_resolve_batch_output_path_handles_relative_dot(self):
        mf = MediaFile(path="/tmp/ep1.mkv", filename="ep1.mkv")
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "MyShow")
            os.makedirs(sub)
            old_cwd = os.getcwd()
            try:
                os.chdir(sub)
                out = resolve_batch_output_path(mf, OutputMode.REMOTE, ".", create_dir=False)
            finally:
                os.chdir(old_cwd)
            self.assertTrue(out.endswith(os.path.join("converted_MyShow", "ep1.mkv")))

    def test_build_ffmpeg_command_registers_main_track_offset_and_mkv_attachments(self):
        mf = MediaFile(
            path="/tmp/movie.mkv",
            filename="movie.mkv",
            tracks=[
                Track(index=0, codec_name="h264", codec_type="video"),
                Track(index=1, codec_name="ac3", codec_type="audio", offset_seconds=1.5),
            ],
        )
        cmd = MediaConverter.build_ffmpeg_command(mf, "/tmp/out.mkv")
        self.assertEqual(cmd.count("-i"), 2)
        self.assertIn("-itsoffset", cmd)
        self.assertIn("-map", cmd)
        # Verify -map 0:t? is present for MKV attachment preservation
        map_pairs = [(cmd[i], cmd[i + 1]) for i in range(len(cmd) - 1) if cmd[i] == "-map"]
        self.assertIn(("-map", "0:t?"), map_pairs)
        self.assertIn(("-map", "1:1"), map_pairs)

    def test_run_with_fallback_stops_if_cancelled_before_stdout_loop(self):
        mf = MediaFile(
            path="/tmp/movie.mkv",
            filename="movie.mkv",
            tracks=[Track(index=0, codec_name="h264", codec_type="video")],
        )
        mock_proc = MagicMock()
        mock_proc.stdout = iter([])
        mock_proc.poll.return_value = None
        cancelled = {"flag": False}

        def on_started(_p):
            cancelled["flag"] = True

        with patch.object(MediaConverter, "convert", return_value=mock_proc):
            ok, rc, _, was_cancelled = MediaConverter.run_with_fallback(
                mf,
                "/tmp/staged.mkv",
                is_cancelled=lambda: cancelled["flag"],
                on_process_started=on_started,
            )
        self.assertFalse(ok)
        self.assertTrue(was_cancelled)
        mock_proc.terminate.assert_called()

    def test_worker_update_progress_handles_frame_status_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            qm = QueueManager(queue_file_path=os.path.join(tmp, "queue.json"))
            worker = QueueWorker(qm)
            worker._update_progress("frame=  120 fps=30 time=00:00:50.00 bitrate=1000kbits/s", 100.0)
            self.assertEqual(worker.percent, 50)

    def test_cli_remux_continues_after_atomic_finalize_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            f1 = os.path.join(tmp, "a.mkv")
            f2 = os.path.join(tmp, "b.mkv")
            open(f1, "wb").close()
            open(f2, "wb").close()
            mf1 = MediaFile(path=f1, filename="a.mkv", tracks=[Track(index=0, codec_name="h264", codec_type="video")])
            mf2 = MediaFile(path=f2, filename="b.mkv", tracks=[Track(index=0, codec_name="h264", codec_type="video")])

            calls = {"n": 0}

            def fake_finalize(staging, final, mode):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError("disk full")
                with open(final, "wb") as out:
                    out.write(b"ok")

            buf = io.StringIO()
            with (
                patch("trackremux.cli.MediaProbe.probe_cached", side_effect=[mf1, mf2]),
                patch("trackremux.cli.MediaConverter.run_with_fallback", return_value=(True, 0, ["ffmpeg"], False)),
                patch("trackremux.cli.atomic_finalize", side_effect=fake_finalize),
                patch("trackremux.cli.save_command"),
                redirect_stdout(buf),
            ):
                rc = run_cli(["remux", f1, f2, "--mode", "remote", "--json"])
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertEqual(len(payload["results"]), 2)
            self.assertEqual(payload["results"][0]["status"], "failed")
            self.assertEqual(payload["results"][1]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
