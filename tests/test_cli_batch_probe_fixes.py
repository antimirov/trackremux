import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from trackremux.cli import _parse_int_csv, run_cli
from trackremux.core.batch import BatchDetector
from trackremux.core.converter import MediaConverter
from trackremux.core.donor import DonorAligner
from trackremux.core.library import apply_track_edits, discover_external_tracks
from trackremux.core.models import MediaFile, Track
from trackremux.core.probe import MediaProbe


class TestCliBatchProbeFixes(unittest.TestCase):
    def test_keep_preserves_protected_donor_tracks(self):
        v = Track(index=0, codec_name="h264", codec_type="video")
        a1 = Track(index=1, codec_name="ac3", codec_type="audio", language="eng")
        a2 = Track(index=2, codec_name="aac", codec_type="audio", language="jpn")
        donor = Track(
            index=1,
            codec_name="ac3",
            codec_type="audio",
            language="ukr",
            source_path="/tmp/donor.mkv",
        )
        mf = MediaFile(path="/tmp/movie.mkv", filename="movie.mkv", tracks=[v, a1, a2, donor])

        apply_track_edits(mf, keep=["1"], protected_track_ids={id(donor)})
        self.assertTrue(v.enabled)
        self.assertTrue(a1.enabled)
        self.assertFalse(a2.enabled)
        self.assertTrue(donor.enabled)

    def test_batch_set_title_only_copies_edited_track_titles(self):
        ep1 = MediaFile(
            path="/tmp/ep1.mkv",
            filename="ep1.mkv",
            tracks=[
                Track(index=0, codec_name="h264", codec_type="video", tags={"title": "Ep1 Video"}),
                Track(index=1, codec_name="aac", codec_type="audio", language="eng", tags={"title": "Edited Audio"}),
                Track(index=2, codec_name="subrip", codec_type="subtitle", language="eng", tags={"title": "Ep1 Sub"}),
            ],
        )
        ep2 = MediaFile(
            path="/tmp/ep2.mkv",
            filename="ep2.mkv",
            tracks=[
                Track(index=0, codec_name="h264", codec_type="video", tags={"title": "Ep2 Video"}),
                Track(index=1, codec_name="aac", codec_type="audio", language="eng", tags={"title": "Orig Audio"}),
                Track(index=2, codec_name="subrip", codec_type="subtitle", language="eng", tags={"title": "Ep2 Sub"}),
            ],
        )
        BatchDetector.apply_template(ep1, ep2, copy_title_positions={("audio", 0)}, copy_external=False)
        self.assertEqual(ep2.tracks[0].tags["title"], "Ep2 Video")
        self.assertEqual(ep2.tracks[1].tags["title"], "Edited Audio")
        self.assertEqual(ep2.tracks[2].tags["title"], "Ep2 Sub")

    def test_discover_external_tracks_prunes_trash_and_hidden_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            movie = os.path.join(tmp, "Show S01E01.mkv")
            open(movie, "wb").close()
            trash_dir = os.path.join(tmp, ".trackremux_trash")
            os.makedirs(trash_dir)
            with open(os.path.join(trash_dir, "Show S01E01.srt"), "w") as f:
                f.write("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
            converted_dir = os.path.join(tmp, "converted_Show")
            os.makedirs(converted_dir)
            with open(os.path.join(converted_dir, "Show S01E01.ukr.srt"), "w") as f:
                f.write("1\n00:00:01,000 --> 00:00:02,000\nhi\n")

            mf = MediaFile(path=movie, filename="Show S01E01.mkv")
            with patch.object(MediaProbe, "probe_cached") as mock_probe:
                found = discover_external_tracks(movie, mf)
                self.assertEqual(found, [])
                mock_probe.assert_not_called()

    def test_batch_detector_100_plus_episodes_and_separators(self):
        def _mf(name: str) -> MediaFile:
            return MediaFile(
                path=f"/tmp/{name}",
                filename=name,
                tracks=[Track(index=0, codec_name="h264", codec_type="video")],
            )

        anime_files = [_mf("Naruto 99.mkv"), _mf("Naruto 100.mkv"), _mf("Naruto 101.mkv")]
        groups = BatchDetector.detect_groups(anime_files)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].count, 3)

        sep_files = [_mf("My-Show-S01.E01.mkv"), _mf("My.Show.S01E02.mkv")]
        groups2 = BatchDetector.detect_groups(sep_files)
        self.assertEqual(len(groups2), 1)
        self.assertEqual(groups2[0].count, 2)

    def test_attached_pic_does_not_corrupt_nb_frames(self):
        ffprobe_payload = {
            "format": {"duration": "100.0", "size": "1000"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "avg_frame_rate": "24/1",
                    "disposition": {"attached_pic": 0},
                },
                {
                    "index": 1,
                    "codec_type": "video",
                    "codec_name": "mjpeg",
                    "avg_frame_rate": "90000/1",
                    "disposition": {"attached_pic": 1},
                },
            ],
        }
        mock_proc = MagicMock(returncode=0, stdout=json.dumps(ffprobe_payload).encode("utf-8"), stderr=b"")
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "test.mkv")
            open(p, "wb").close()
            with patch("subprocess.run", return_value=mock_proc):
                mf = MediaProbe.probe(p)
        self.assertEqual(mf.tracks[0].nb_frames, 2400)
        self.assertIsNone(mf.tracks[1].nb_frames)

    def test_case_insensitive_safe_title_lookup(self):
        t_upper = Track(index=1, codec_name="aac", codec_type="audio", tags={"TITLE": "Director's Commentary"})
        self.assertEqual(t_upper.title, "Director's Commentary")
        self.assertTrue(t_upper.is_commentary)

        t_none = Track(index=2, codec_name="aac", codec_type="audio", tags={"title": None})
        self.assertEqual(t_none.title, "")
        self.assertFalse(t_none.is_commentary)

        mf = MediaFile(path="/tmp/a.mkv", filename="a.mkv", tracks=[t_upper, t_none])
        cmd = MediaConverter.build_ffmpeg_command(mf, "/tmp/out.mkv")
        self.assertIn("title=Director's Commentary", cmd)

    def test_donor_extract_envelope_clamps_positive_inf(self):
        fake_stderr = (
            "[Parsed_ebur128_0] t: 0.1  M: inf S: -20.0 LUFS\n"
            "[Parsed_ebur128_0] t: 0.2  M: -18.5 S: -20.0 LUFS\n"
        )
        mock_proc = MagicMock()
        mock_proc.communicate.return_value = ("", fake_stderr)
        mock_proc.returncode = 0
        with patch("subprocess.Popen", return_value=mock_proc):
            env = DonorAligner._extract_envelope("/tmp/a.mkv", 0)
        self.assertGreaterEqual(len(env), 3)
        self.assertEqual(env[1], DonorAligner.SILENCE_FLOOR)
        self.assertAlmostEqual(env[2], -18.5)

    def test_empty_donor_tracks_rejected_and_profile_show_error_exits_1(self):
        with self.assertRaises(ValueError):
            _parse_int_csv("")
        with self.assertRaises(ValueError):
            _parse_int_csv(" , ")

        with tempfile.TemporaryDirectory() as tmp:
            bad_cfg = os.path.join(tmp, "bad.toml")
            with open(bad_cfg, "w") as f:
                f.write("keep_langs = [unclosed\n")
            rc = run_cli(["profile", "show", "--config", bad_cfg, "--json"])
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
