import errno
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from trackremux.cli import run_cli
from trackremux.core.converter import MediaConverter
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.tui.progress import (
    atomic_finalize,
    resolve_batch_output_path,
    resolve_staging_path,
)


def _make_media(path: str, tracks: list[Track], duration: float = 100.0, size_bytes: int = 10_000_000) -> MediaFile:
    return MediaFile(
        path=path,
        filename=os.path.basename(path),
        duration=duration,
        size_bytes=size_bytes,
        tracks=tracks,
    )


class ConverterAndFinalizeFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_cfix_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_staging_path_is_unique_per_call(self):
        out = os.path.join(self.tmpdir, "converted_movie.mkv")
        s1 = resolve_staging_path(out)
        s2 = resolve_staging_path(out)
        self.assertNotEqual(s1, s2)
        self.assertTrue(s1.endswith(".mkv"))

    def test_atomic_finalize_rejects_dir_and_samefile_and_rolls_back_exdev(self):
        staging = os.path.join(self.tmpdir, "staged.mkv")
        with open(staging, "wb") as fh:
            fh.write(b"NEW")
        target_dir = os.path.join(self.tmpdir, "existing_dir")
        os.makedirs(target_dir)
        with self.assertRaises(IsADirectoryError):
            atomic_finalize(staging, target_dir, OutputMode.OVERWRITE)
        with self.assertRaises(ValueError):
            atomic_finalize(staging, staging, OutputMode.OVERWRITE)

        final_path = os.path.join(self.tmpdir, "orig.mkv")
        with open(final_path, "wb") as fh:
            fh.write(b"ORIGINAL")
        real_rename = os.rename
        calls = 0

        def fake_rename(src, dst):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError(errno.EXDEV, "Cross-device link")
            return real_rename(src, dst)

        with (
            mock.patch("trackremux.tui.progress.os.replace", side_effect=fake_rename),
            mock.patch(
                "trackremux.tui.progress.shutil.copy2",
                side_effect=OSError(errno.ENOSPC, "No space left"),
            ),
            self.assertRaises(OSError),
        ):
            atomic_finalize(staging, final_path, OutputMode.OVERWRITE)

        with open(final_path, "rb") as fh:
            self.assertEqual(fh.read(), b"ORIGINAL")

    def test_stereo_dts_hd_ma_preserves_channels_and_distinct_offsets(self):
        t_stereo = Track(
            index=1,
            codec_name="dts",
            codec_type="audio",
            profile="DTS-HD MA",
            channels=2,
            channel_layout="stereo",
            language="eng",
            tags={"title": "Stereo DTS-HD MA"},
        )
        chain = MediaConverter.get_audio_fallback_chain(t_stereo)
        self.assertEqual(chain[0]["ac"], 2)
        self.assertEqual(chain[0]["codec"], "ac3")

        main_path = os.path.join(self.tmpdir, "main.mkv")
        ext_path = os.path.join(self.tmpdir, "donor.mkv")
        media = _make_media(
            main_path,
            [
                Track(index=0, codec_name="hevc", codec_type="video"),
                t_stereo,
                Track(index=1, codec_name="ac3", codec_type="audio", source_path=ext_path, offset_seconds=1.5),
                Track(index=2, codec_name="ac3", codec_type="audio", source_path=ext_path, offset_seconds=-0.5),
            ],
        )
        cmd = MediaConverter.build_ffmpeg_command(media, os.path.join(self.tmpdir, "out.mkv"), convert_audio=True)
        self.assertEqual(cmd.count(ext_path), 2)
        self.assertIn("1.500000", cmd)
        self.assertIn("-0.500000", cmd)
        self.assertTrue(any("(ENG)" in tok for tok in cmd if tok.startswith("title=")))

    def test_zero_enabled_tracks_raises_value_error(self):
        media = _make_media(
            os.path.join(self.tmpdir, "main.mkv"),
            [Track(index=0, codec_name="hevc", codec_type="video", enabled=False)],
        )
        with self.assertRaises(ValueError):
            MediaConverter.build_ffmpeg_command(media, os.path.join(self.tmpdir, "out.mkv"))

    def test_estimate_output_size_includes_external_tracks(self):
        ext_track = Track(
            index=1,
            codec_name="ac3",
            codec_type="audio",
            bit_rate=640_000,
            source_path=os.path.join(self.tmpdir, "donor.ac3"),
            enabled=True,
        )
        media = _make_media(
            os.path.join(self.tmpdir, "main.mkv"),
            [Track(index=0, codec_name="hevc", codec_type="video"), ext_track],
            duration=80.0,
            size_bytes=1_000_000,
        )
        self.assertEqual(MediaConverter.estimate_output_size(media), 1_000_000 + 6_400_000)

    def test_run_with_fallback_kills_and_cleans_on_keyboard_interrupt(self):
        media = _make_media(
            os.path.join(self.tmpdir, "main.mkv"),
            [Track(index=0, codec_name="hevc", codec_type="video")],
        )
        staging = os.path.join(self.tmpdir, "staging.mkv")
        with open(staging, "wb") as fh:
            fh.write(b"partial")

        class _InterruptStdout:
            def __init__(self):
                self.closed = False

            def __iter__(self):
                raise KeyboardInterrupt

            def close(self):
                self.closed = True

        fake_proc = mock.Mock()
        fake_proc.stdout = _InterruptStdout()
        fake_proc.poll.return_value = None
        fake_proc.wait.side_effect = subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=2.0)

        with (
            mock.patch("trackremux.core.converter.MediaConverter.convert", return_value=fake_proc),
            self.assertRaises(KeyboardInterrupt),
        ):
            MediaConverter.run_with_fallback(media, staging)

        fake_proc.terminate.assert_called_once()
        fake_proc.kill.assert_called_once()
        self.assertTrue(fake_proc.stdout.closed)
        self.assertFalse(os.path.exists(staging))

    def test_cli_output_validation_and_dry_run_batch_no_mkdir(self):
        dir_a = os.path.join(self.tmpdir, "a")
        dir_b = os.path.join(self.tmpdir, "b")
        os.makedirs(dir_a)
        os.makedirs(dir_b)
        ep_a = os.path.join(dir_a, "ep1.mkv")
        ep_b = os.path.join(dir_b, "ep1.mkv")
        for p in (ep_a, ep_b):
            with open(p, "wb") as fh:
                fh.write(b"x")

        # resolve_batch_output_path create_dir=False does not create folder
        fake_media = _make_media(ep_a, [Track(index=0, codec_name="hevc", codec_type="video")])
        out_path = resolve_batch_output_path(fake_media, OutputMode.REMOTE, dir_a, create_dir=False)
        self.assertFalse(os.path.exists(os.path.dirname(out_path)))

        with mock.patch(
            "trackremux.cli.MediaProbe.probe_cached",
            side_effect=lambda p, force=False: _make_media(
                p, [Track(index=0, codec_name="hevc", codec_type="video")]
            ),
        ):
            for bad_args in (
                ["remux", ep_a, "--output", ""],
                ["remux", ep_a, "--output", os.path.join(self.tmpdir, "x.mkv"), "--mode", "overwrite"],
                ["remux", ep_a, "--output", dir_b],
                ["remux", ep_a, "--output", ep_a],
                ["remux", ep_a, ep_b, "--mode", "local", "--dry-run"],
            ):
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    rc = run_cli(bad_args)
                self.assertEqual(rc, 1, f"Expected error for {bad_args}, got rc={rc}")


if __name__ == "__main__":
    unittest.main()
