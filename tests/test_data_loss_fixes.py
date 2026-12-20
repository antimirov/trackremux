"""Regression tests for issues #47, #49, and the worker/finalize slice of #55."""

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from trackremux.cli import run_cleanup, run_cli
from trackremux.core.converter import MediaConverter
from trackremux.core.donor import DonorAligner
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.preview import MediaPreview
from trackremux.core.probe import MediaProbe
from trackremux.core.queue import QueueManager
from trackremux.core.worker import QueueWorker, validate_task_output
from trackremux.tui.editor import TrackEditor
from trackremux.tui.progress import atomic_finalize


def _media(path, tracks=None, duration=120.0):
    return MediaFile(
        path=path,
        filename=os.path.basename(path),
        duration=duration,
        size_bytes=10_000_000,
        tracks=tracks
        or [
            Track(index=0, codec_name="hevc", codec_type="video"),
            Track(
                index=1,
                codec_name="dts",
                codec_type="audio",
                profile="DTS-HD MA",
                channels=8,
                channel_layout="7.1",
                language="eng",
            ),
        ],
    )


class _FakeProc:
    def __init__(self, rc, lines):
        self.pid = 424242
        self.returncode = rc
        self.stdout = iter(lines)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class DataLossFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_dloss_")

    def tearDown(self):
        MediaPreview.cleanup()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write(self, name, data=b"x"):
        path = os.path.join(self.tmpdir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def _run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = run_cli(argv)
        return rc, out.getvalue(), err.getvalue()

    # -- #47: stdin -------------------------------------------------------

    def test_ffmpeg_command_and_popen_disable_stdin(self):
        media = _media(os.path.join(self.tmpdir, "movie.mkv"))
        cmd = MediaConverter.build_ffmpeg_command(
            media, os.path.join(self.tmpdir, "out.mkv")
        )
        self.assertEqual(cmd[1], "-nostdin")

        with mock.patch("trackremux.core.converter.subprocess.Popen") as popen:
            MediaConverter.convert(media, os.path.join(self.tmpdir, "out.mkv"))
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertIn("-nostdin", popen.call_args.args[0])

    def test_donor_preview_probe_disable_stdin(self):
        src = self._write("movie.mkv")

        donor_proc = mock.Mock()
        donor_proc.communicate.return_value = (None, "")
        with mock.patch(
            "trackremux.core.donor.subprocess.Popen", return_value=donor_proc
        ) as popen:
            DonorAligner._extract_envelope(src, 1)
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertIn("-nostdin", popen.call_args.args[0])

        preview_proc = mock.Mock()
        preview_proc.wait.return_value = 1
        with mock.patch(
            "trackremux.core.preview.subprocess.Popen", return_value=preview_proc
        ) as popen:
            self.assertIsNone(MediaPreview.extract_snippet(src, "audio", 0))
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertIn("-nostdin", popen.call_args.args[0])

        probe_result = mock.Mock(returncode=1, stderr=b"boom", stdout=b"")
        with (
            mock.patch(
                "trackremux.core.probe.subprocess.run", return_value=probe_result
            ) as run,
            self.assertRaisesRegex(RuntimeError, "ffprobe failed: boom"),
        ):
            MediaProbe.probe(src)
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_rc0_truncated_or_empty_output_is_refused(self):
        media = _media(os.path.join(self.tmpdir, "movie.mkv"), duration=120.0)
        staging = os.path.join(self.tmpdir, "staging.mkv")

        def truncated(mf, staging_path, convert_audio=False, codec_overrides=None):
            with open(staging_path, "wb") as fh:
                fh.write(b"partial")
            return _FakeProc(0, ["out_time_us=5000000\n", "progress=end\n"])

        with mock.patch.object(MediaConverter, "convert", side_effect=truncated):
            success, rc, _cmd, _cancelled = MediaConverter.run_with_fallback(
                media, staging
            )
        self.assertFalse(success)
        self.assertNotEqual(rc, 0)
        self.assertFalse(os.path.exists(staging))

        def empty(mf, staging_path, convert_audio=False, codec_overrides=None):
            return _FakeProc(0, ["progress=end\n"])

        with mock.patch.object(MediaConverter, "convert", side_effect=empty):
            success, rc, _cmd, _cancelled = MediaConverter.run_with_fallback(
                media, staging
            )
        self.assertFalse(success)
        self.assertNotEqual(rc, 0)

    # -- #55: codec fallback gating --------------------------------------

    def test_codec_fallback_only_for_codec_failures(self):
        media = _media(os.path.join(self.tmpdir, "movie.mkv"))
        staging = os.path.join(self.tmpdir, "staging.mkv")

        for lines, rc, expect_attempts in (
            (["Error submitting packet to muxer: Input/output error\n"], 251, 1),
            (["No space left on device\n"], 1, 1),
            (["Permission denied\n"], 1, 1),
            (["Error while opening encoder for output stream\n"], 1, 2),
        ):
            attempts = []

            def fake(
                mf,
                staging_path,
                convert_audio=False,
                codec_overrides=None,
                attempts=attempts,
                rc=rc,
                lines=lines,
            ):
                attempts.append(1)
                with open(staging_path, "wb") as fh:
                    fh.write(b"partial")
                if len(attempts) == 1:
                    return _FakeProc(rc, lines)
                return _FakeProc(0, ["progress=end\n"])

            with mock.patch.object(MediaConverter, "convert", side_effect=fake):
                success, _rc, _cmd, _cancelled = MediaConverter.run_with_fallback(
                    media, staging, convert_audio=True
                )
            self.assertEqual(len(attempts), expect_attempts, lines)
            self.assertEqual(success, expect_attempts == 2, lines)
            if os.path.exists(staging):
                os.remove(staging)

    def test_mov_text_converted_to_srt_and_warned(self):
        media = _media(
            os.path.join(self.tmpdir, "movie.mp4"),
            tracks=[
                Track(index=0, codec_name="h264", codec_type="video"),
                Track(index=1, codec_name="mov_text", codec_type="subtitle", language="eng"),
                Track(index=2, codec_name="ttf", codec_type="attachment"),
            ],
        )
        cmd = MediaConverter.build_ffmpeg_command(
            media, os.path.join(self.tmpdir, "out.mkv")
        )
        self.assertIn("-c:s:0", cmd)
        self.assertEqual(cmd[cmd.index("-c:s:0") + 1], "srt")
        warnings = MediaConverter.track_warnings(media)
        self.assertTrue(any("mov_text" in w for w in warnings))
        self.assertTrue(any("attachment" in w for w in warnings))

    # -- #49: atomic_finalize ---------------------------------------------

    def test_finalize_refuses_existing_non_overwrite_and_keeps_trash(self):
        staging = self._write("staging.mkv", b"NEW")
        final = self._write("converted_movie.mkv", b"OLD")
        with self.assertRaises(FileExistsError):
            atomic_finalize(staging, final, OutputMode.REMOTE)
        with open(final, "rb") as fh:
            self.assertEqual(fh.read(), b"OLD")

        trash_path = atomic_finalize(
            staging, final, OutputMode.REMOTE, allow_existing=True
        )
        with open(final, "rb") as fh:
            self.assertEqual(fh.read(), b"NEW")
        self.assertIsNotNone(trash_path)
        with open(trash_path, "rb") as fh:
            self.assertEqual(fh.read(), b"OLD")

    def test_overwrite_finalize_keeps_original_in_trash(self):
        final = self._write("movie.mkv", b"ORIGINAL")
        staging = self._write(".trackremux_staging/movie.mkv", b"REMUXED")
        trash_path = atomic_finalize(staging, final, OutputMode.OVERWRITE)
        with open(final, "rb") as fh:
            self.assertEqual(fh.read(), b"REMUXED")
        self.assertIsNotNone(trash_path)
        self.assertIn(".trackremux_trash", trash_path)
        with open(trash_path, "rb") as fh:
            self.assertEqual(fh.read(), b"ORIGINAL")

    # -- #49: cleanup ------------------------------------------------------

    def test_cleanup_dry_run_refusal_and_yes(self):
        trash = os.path.join(self.tmpdir, ".trackremux_trash")
        self._write(".trackremux_trash/old.bak", b"12345")

        rc, out, _err = self._run_cli(["cleanup", self.tmpdir, "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["removed"], 0)
        self.assertTrue(os.path.isdir(trash))

        # Non-interactive without --yes must refuse and delete nothing.
        rc, out, _err = self._run_cli(["cleanup", self.tmpdir, "--json"])
        self.assertEqual(rc, 1)
        self.assertTrue(json.loads(out)["aborted"])
        self.assertTrue(os.path.isdir(trash))

        rc, out, _err = self._run_cli(["cleanup", self.tmpdir, "--yes", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["removed"], 1)
        self.assertFalse(os.path.exists(trash))

    def test_run_cleanup_interactive_prompt(self):
        trash = os.path.join(self.tmpdir, ".trackremux_trash")
        self._write(".trackremux_trash/old.bak", b"12345")
        with (
            mock.patch("trackremux.cli.sys.stdin") as stdin,
            mock.patch("trackremux.cli.sys.stdout") as stdout,
            mock.patch("builtins.input", return_value="n"),
            redirect_stdout(io.StringIO()),
        ):
            stdin.isatty.return_value = True
            stdout.isatty.return_value = True
            self.assertEqual(run_cleanup(self.tmpdir), 1)
        self.assertTrue(os.path.isdir(trash))

    # -- #49: CLI existing outputs / queued collisions ---------------------

    def _probe_mock(self):
        return mock.patch(
            "trackremux.cli.MediaProbe.probe_cached",
            side_effect=lambda p, force=False: _media(
                p, tracks=[Track(index=0, codec_name="hevc", codec_type="video")]
            ),
        )

    def test_cli_refuses_existing_output_and_dry_run_flags_it(self):
        src = self._write("movie.mkv")
        existing = self._write("converted_movie.mkv", b"OLD")
        with self._probe_mock():
            rc, _out, err = self._run_cli(
                ["remux", src, "--mode", "remote", "--json"]
            )
            self.assertEqual(rc, 1)
            self.assertIn("already exists", err)

            rc, out, _err = self._run_cli(
                ["remux", src, "--mode", "remote", "--dry-run", "--json"]
            )
            self.assertEqual(rc, 0)
            entry = json.loads(out)["results"][0]
            self.assertTrue(entry["output_exists"])
            self.assertTrue(any("already exists" in w for w in entry["warnings"]))
        with open(existing, "rb") as fh:
            self.assertEqual(fh.read(), b"OLD")

    def test_cli_overwrite_existing_replaces_and_keeps_trash(self):
        src = self._write("movie.mkv")
        existing = self._write("converted_movie.mkv", b"OLD")

        def fake_run(media, staging_path, convert_audio=False, **kwargs):
            os.makedirs(os.path.dirname(staging_path), exist_ok=True)
            with open(staging_path, "wb") as fh:
                fh.write(b"NEW")
            return True, 0, ["ffmpeg"], False

        with (
            self._probe_mock(),
            mock.patch(
                "trackremux.cli.MediaConverter.run_with_fallback", side_effect=fake_run
            ),
            mock.patch("trackremux.cli.save_command"),
        ):
            rc, out, _err = self._run_cli(
                [
                    "remux",
                    src,
                    "--mode",
                    "remote",
                    "--overwrite-existing",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["results"][0]["status"], "completed")
        with open(existing, "rb") as fh:
            self.assertEqual(fh.read(), b"NEW")
        trash_dir = os.path.join(self.tmpdir, ".trackremux_trash")
        self.assertTrue(os.path.isdir(trash_dir))
        self.assertEqual(len(os.listdir(trash_dir)), 1)

    def test_cli_enqueue_refuses_collision_with_queued_task(self):
        src_a = self._write("a/movie.mkv")
        src_b = self._write("b/movie.mkv")
        qm = QueueManager(queue_file_path=os.path.join(self.tmpdir, "queue.json"))
        qm.add_task(
            _media(src_a, tracks=[Track(index=0, codec_name="hevc", codec_type="video")]),
            OutputMode.LOCAL,
            False,
            local_cwd=self.tmpdir,
        )
        with (
            self._probe_mock(),
            mock.patch("trackremux.cli.QueueManager", return_value=qm),
            mock.patch("os.getcwd", return_value=self.tmpdir),
        ):
            rc, _out, err = self._run_cli(
                ["remux", src_b, "--mode", "local", "--enqueue", "--json"]
            )
        self.assertEqual(rc, 1)
        self.assertIn("collision with queued task", err)
        self.assertEqual(len(qm.get_tasks()), 1)

    # -- #55: worker execution validation ----------------------------------

    def test_worker_validates_persisted_output(self):
        src = self._write("movie.mkv")
        media = _media(src)
        qm = QueueManager(queue_file_path=os.path.join(self.tmpdir, "queue.json"))

        relative = qm.add_task(
            media, OutputMode.LOCAL, False, output_path="relative/out.mkv"
        )
        with self.assertRaises(ValueError):
            validate_task_output(
                relative, media, OutputMode.LOCAL, os.path.join(self.tmpdir, "out.mkv")
            )

        overwrite_elsewhere = qm.add_task(media, OutputMode.OVERWRITE, False)
        with self.assertRaises(ValueError):
            validate_task_output(
                overwrite_elsewhere,
                media,
                OutputMode.OVERWRITE,
                os.path.join(self.tmpdir, "elsewhere.mkv"),
            )

        non_overwrite_source = qm.add_task(media, OutputMode.REMOTE, False)
        with self.assertRaises(ValueError):
            validate_task_output(
                non_overwrite_source, media, OutputMode.REMOTE, src
            )

        existing = self._write("converted_movie.mkv", b"OLD")
        with self.assertRaises(FileExistsError):
            validate_task_output(
                non_overwrite_source, media, OutputMode.REMOTE, existing
            )

        # End-to-end: a task whose output appeared after enqueue fails
        # before ffmpeg is ever launched.
        worker = QueueWorker(qm)
        with mock.patch(
            "trackremux.core.worker.MediaConverter.run_with_fallback"
        ) as run_mock:
            worker._process_task(non_overwrite_source)
        run_mock.assert_not_called()
        failed = [t for t in qm.get_tasks() if t.id == non_overwrite_source.id]
        self.assertEqual(failed[0].status, "failed")

    # -- #49: TUI sticky overwrite ------------------------------------------

    def test_tui_overwrite_reconfirmed_every_save(self):
        editor = object.__new__(TrackEditor)
        editor.showing_output_dialog = False
        editor.app = mock.Mock()
        editor.app.settings.output_mode_chosen = True
        editor.app.settings.output_mode = OutputMode.OVERWRITE
        editor._start_conversion = mock.Mock()

        editor._on_save_pressed()
        self.assertTrue(editor.showing_output_dialog)
        editor._start_conversion.assert_not_called()

        editor.showing_output_dialog = False
        editor.app.settings.output_mode = OutputMode.LOCAL
        editor._on_save_pressed()
        self.assertFalse(editor.showing_output_dialog)
        editor._start_conversion.assert_called_once()


if __name__ == "__main__":
    unittest.main()
