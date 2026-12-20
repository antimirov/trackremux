import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from trackremux.cli import run_cli
from trackremux.core.batch import BatchDetector
from trackremux.core.cache import close_default_probe_cache, get_probe_cache
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.queue import QueueManager
from trackremux.core.worker import QueueWorker


def _make_ep(path: str, audio_langs: tuple[str, ...]) -> MediaFile:
    tracks = [Track(index=0, codec_name="hevc", codec_type="video")]
    for i, lang in enumerate(audio_langs, start=1):
        tracks.append(Track(index=i, codec_name="ac3", codec_type="audio", language=lang))
    return MediaFile(
        path=path,
        filename=os.path.basename(path),
        duration=100.0,
        size_bytes=5000,
        tracks=tracks,
    )


class BatchAndCLICorrectnessTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_bcli_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = run_cli(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_apply_template_no_cross_type_clobber_and_preserves_target_externals(self):
        tmpl = _make_ep(os.path.join(self.tmpdir, "ep1.mkv"), ("eng", "rus"))
        tmpl.tracks[1].tags["title"] = "English Main"
        tmpl.tracks[2].enabled = False
        # Reorder audio tracks in template
        tmpl.tracks = [tmpl.tracks[0], tmpl.tracks[2], tmpl.tracks[1]]

        target = _make_ep(os.path.join(self.tmpdir, "ep2.mkv"), ("eng", "rus"))
        target_ext = Track(
            index=0,
            codec_name="subrip",
            codec_type="subtitle",
            language="ukr",
            source_path=os.path.join(self.tmpdir, "ep2.ukr.srt"),
        )
        target.tracks.append(target_ext)

        BatchDetector.apply_template(tmpl, target, copy_titles=True, copy_external=False)
        self.assertEqual(target.tracks[0].codec_type, "video")
        self.assertTrue(target.tracks[0].enabled)
        self.assertEqual([t.index for t in target.tracks[:3]], [0, 2, 1])
        self.assertFalse(target.tracks[1].enabled)
        self.assertEqual(target.tracks[2].tags.get("title"), "English Main")
        self.assertIn(target_ext, target.tracks)

    def test_remux_batch_rejects_mismatch_and_enqueue_preserves_output_layout(self):
        ep1 = os.path.join(self.tmpdir, "ep1.mkv")
        ep2 = os.path.join(self.tmpdir, "ep2.mkv")
        ep3 = os.path.join(self.tmpdir, "ep3.mkv")
        for p in (ep1, ep2, ep3):
            with open(p, "wb") as fh:
                fh.write(b"x")

        with mock.patch(
            "trackremux.cli.MediaProbe.probe_cached",
            side_effect=lambda p, force=False: _make_ep(
                p, ("eng", "rus") if p != ep3 else ("eng",)
            ),
        ):
            rc, _, err = self._run(["remux", ep1, ep3, "--batch", "--dry-run"])
            self.assertEqual(rc, 1)
            self.assertIn("fingerprint mismatch", err.lower())

            rc, _, _ = self._run(["remux", ep1, "--dry-run", "--enqueue"])
            self.assertEqual(rc, 1)

            rc, _, _ = self._run(["remux", ep1, "--keep", "99", "--strict-keep", "--enqueue"])
            self.assertEqual(rc, 1)

            qpath = os.path.join(self.tmpdir, "queue.json")
            qm = QueueManager(queue_file_path=qpath)
            explicit_out = os.path.join(self.tmpdir, "custom.mkv")
            with mock.patch("trackremux.cli.QueueManager", return_value=qm):
                rc, out, _ = self._run(
                    ["remux", ep1, "--output", explicit_out, "--enqueue", "--json"]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(qm.get_tasks()[0].output_path, explicit_out)

            # Worker honors explicit output_path
            worker = QueueWorker(qm)
            with (
                mock.patch(
                    "trackremux.core.worker.MediaConverter.run_with_fallback",
                    return_value=(True, 0, ["ffmpeg"], False),
                ),
                mock.patch("trackremux.core.worker.atomic_finalize") as mock_fin,
                mock.patch("trackremux.core.worker.save_command"),
            ):
                worker._process_task(qm.get_tasks()[0])
            self.assertEqual(mock_fin.call_args.args[1], explicit_out)

            # Batch enqueue persists batch_dir and dry-run creates no directory
            qm2 = QueueManager(queue_file_path=os.path.join(self.tmpdir, "q2.json"))
            with mock.patch("trackremux.cli.QueueManager", return_value=qm2):
                rc, _, _ = self._run(
                    ["remux", ep1, ep2, "--batch", "--mode", "remote", "--enqueue", "--json"]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(qm2.get_tasks()[0].batch_dir, self.tmpdir)

    def test_profile_and_config_safety(self):
        bad_cfg = os.path.join(self.tmpdir, "bad.toml")
        with open(bad_cfg, "w", encoding="utf-8") as fh:
            fh.write("[preferences\nbroken = true")
        rc, _, err = self._run(["profile", "set", "--config", bad_cfg, "--keep-langs", "eng"])
        self.assertEqual(rc, 1)
        self.assertIn("malformed", err.lower())
        with open(bad_cfg, encoding="utf-8") as fh:
            self.assertIn("[preferences\nbroken", fh.read())

        for bad in ("", os.path.join(self.tmpdir, "missing.toml")):
            rc, _, _ = self._run(["profile", "show", "--config", bad])
            self.assertEqual(rc, 1)

    def test_cleanup_skips_non_empty_staging_and_reports_errors(self):
        staging = os.path.join(self.tmpdir, ".trackremux_staging")
        os.makedirs(staging)
        with open(os.path.join(staging, "active.mkv"), "wb") as fh:
            fh.write(b"busy")
        empty_staging = os.path.join(self.tmpdir, "sub", ".trackremux_staging")
        os.makedirs(empty_staging)

        rc, out, _ = self._run(["cleanup", self.tmpdir, "--yes", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["removed"], 1)
        self.assertTrue(os.path.exists(staging))
        self.assertFalse(os.path.exists(empty_staging))

        trash = os.path.join(self.tmpdir, ".trackremux_trash")
        os.makedirs(trash)
        with mock.patch("trackremux.cli.shutil.rmtree", side_effect=PermissionError("denied")):
            rc, out, err = self._run(["cleanup", self.tmpdir, "--yes", "--json"])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["freed_bytes"], 0)
        self.assertIn("denied", err)

    def test_close_default_probe_cache_resets_singleton_and_ffprobe_error_is_clean(self):
        c1 = get_probe_cache()
        close_default_probe_cache()
        c2 = get_probe_cache()
        self.assertIsNot(c1, c2)
        close_default_probe_cache()

        target = os.path.join(self.tmpdir, "corrupt.mkv")
        with open(target, "wb") as fh:
            fh.write(b"bad")
        with mock.patch(
            "trackremux.cli.MediaProbe.probe_cached",
            side_effect=RuntimeError("ffprobe failed: corrupt"),
        ):
            rc, _, err = self._run(["inspect", target])
        self.assertEqual(rc, 1)
        self.assertIn("ffprobe failed", err)

    def test_queued_task_output_mode_local_cwd_compatibility(self):
        ep1 = os.path.join(self.tmpdir, "a.mkv")
        qm = QueueManager(queue_file_path=os.path.join(self.tmpdir, "q_local.json"))
        t = qm.add_task(
            _make_ep(ep1, ("eng",)),
            OutputMode.LOCAL,
            False,
            local_cwd=self.tmpdir,
        )
        worker = QueueWorker(qm)
        with (
            mock.patch(
                "trackremux.core.worker.MediaConverter.run_with_fallback",
                return_value=(True, 0, ["ffmpeg"], False),
            ),
            mock.patch("trackremux.core.worker.atomic_finalize") as mock_fin,
            mock.patch("trackremux.core.worker.save_command"),
        ):
            worker._process_task(t)
        self.assertEqual(mock_fin.call_args.args[1], os.path.join(self.tmpdir, "converted_a.mkv"))


if __name__ == "__main__":
    unittest.main()
