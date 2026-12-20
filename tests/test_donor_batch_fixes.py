"""Regression tests for issues #51, #54, and the donor/scan/envelope slice of #55."""
import math
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from trackremux.core.batch import BatchDetector
from trackremux.core.config import AppConfig
from trackremux.core.donor import DonorAligner
from trackremux.core.library import (
    apply_track_edits,
    discover_external_tracks,
    external_matches_media,
    find_donor_candidates,
    import_donor_tracks,
    scan_media_path,
)
from trackremux.core.models import MediaFile, Track


def _envelope(seed=7, n=2000):
    rng = random.Random(seed)
    return [-30 + 10 * math.sin(i / 37) + rng.uniform(-4, 4) for i in range(n)]


def _media(path, tracks, duration=100.0):
    return MediaFile(
        path=path,
        filename=os.path.basename(path),
        duration=duration,
        size_bytes=5000,
        tracks=tracks,
    )


class DonorConfidenceTests(unittest.TestCase):
    def test_in_window_offset_scores_high(self):
        base = _envelope()
        off, conf = DonorAligner._sliding_mae(base[:1200], base[50:1250], 10, 15.0)
        self.assertAlmostEqual(off, 5.0, places=1)
        self.assertGreater(conf, 0.9)

    def test_out_of_window_offset_scores_below_gate(self):
        base = _envelope()
        for delay_s in (16, 20, 30):
            d = delay_s * 10
            _off, conf = DonorAligner._sliding_mae(base[:1200], base[d:d + 1200], 10, 15.0)
            self.assertLess(conf, DonorAligner.MIN_CONFIDENCE, f"delay {delay_s}s")

    def test_edge_of_window_is_capped_below_gate(self):
        base = _envelope()
        off, conf = DonorAligner._sliding_mae(base[:1200], base[150:1350], 10, 15.0)
        self.assertAlmostEqual(off, 15.0, places=1)
        self.assertLess(conf, DonorAligner.MIN_CONFIDENCE)

    def test_unrelated_envelopes_score_low(self):
        ref = _envelope(seed=7)[:1200]
        query = _envelope(seed=99)[:1200]
        _off, conf = DonorAligner._sliding_mae(ref, query, 10, 15.0)
        self.assertLess(conf, DonorAligner.MIN_CONFIDENCE)

    def test_noisy_true_match_still_passes_gate(self):
        base = _envelope()
        rng = random.Random(3)
        query = [v * 0.8 - 5 + rng.uniform(-2, 2) for v in base[50:1250]]
        off, conf = DonorAligner._sliding_mae(base[:1200], query, 10, 15.0)
        self.assertAlmostEqual(off, 5.0, places=1)
        self.assertGreater(conf, DonorAligner.MIN_CONFIDENCE)

    def test_speed_drift_reduces_confidence_below_gate(self):
        base = _envelope()
        drifted = [base[int(i * 1.01)] for i in range(1200)]  # 1% fast
        _off, conf = DonorAligner._sliding_mae(base[:1200], drifted, 10, 15.0)
        self.assertLess(conf, DonorAligner.MIN_CONFIDENCE)

    def test_envelope_ffmpeg_failure_returns_empty(self):
        fake_proc = mock.Mock()
        fake_proc.communicate.return_value = (
            None,
            "t: 0.1 M: -20.0 S: -25.0 LUFS\nt: 0.2 M: -18.0 S: -24.0 LUFS\n",
        )
        fake_proc.returncode = 1
        with mock.patch("trackremux.core.donor.subprocess.Popen", return_value=fake_proc):
            self.assertEqual(DonorAligner._extract_envelope("/x.mkv", 1), [])

    def test_import_gates_low_confidence_and_aligns_selected_only(self):
        target = _media(
            "/tmp/movie.mkv",
            [Track(0, "hevc", "video"), Track(1, "aac", "audio", "eng")],
        )
        donor = _media(
            "/tmp/donor.mkv",
            [
                Track(0, "h264", "video"),
                Track(1, "ac3", "audio", "rus"),
                Track(2, "ac3", "audio", "ukr"),
            ],
        )
        seen = {}

        def fake_align(file_a, stream_a, file_b, tracks_b, env_a=None, track_indexes=None):
            seen["track_indexes"] = track_indexes
            return 0.0, 0.0  # confidence 0 must not import

        with (
            mock.patch(
                "trackremux.core.library.MediaProbe.probe_cached", return_value=donor
            ),
            mock.patch.object(DonorAligner, "align_best_track", side_effect=fake_align),
        ):
            with self.assertRaises(ValueError):
                import_donor_tracks(target, "/tmp/donor.mkv", donor_tracks=[2])
        self.assertEqual(seen["track_indexes"], [2])
        self.assertEqual(len(target.tracks), 2)  # nothing appended

        with (
            mock.patch(
                "trackremux.core.library.MediaProbe.probe_cached", return_value=donor
            ),
            mock.patch.object(
                DonorAligner, "align_best_track", return_value=(1.5, 0.9)
            ),
        ):
            imported, off, conf = import_donor_tracks(
                target, "/tmp/donor.mkv", donor_tracks=[2]
            )
        self.assertEqual((off, conf), (1.5, 0.9))
        self.assertEqual([t.index for t in imported], [2])


class BatchTemplateTests(unittest.TestCase):
    def test_template_matches_identity_when_target_streams_swapped(self):
        tmpl = _media(
            "/Show S01E01.mkv",
            [
                Track(0, "hevc", "video"),
                Track(1, "ac3", "audio", "eng", enabled=True),
                Track(2, "ac3", "audio", "rus", enabled=False),
            ],
        )
        target = _media(
            "/Show S01E02.mkv",
            [
                Track(0, "hevc", "video"),
                Track(1, "ac3", "audio", "rus", enabled=True),
                Track(2, "ac3", "audio", "eng", enabled=True),
            ],
        )
        BatchDetector.apply_template(tmpl, target)
        by_lang = {t.language: t.enabled for t in target.tracks if t.codec_type == "audio"}
        self.assertEqual(by_lang, {"eng": True, "rus": False})

    def test_extra_target_tracks_are_disabled_not_left_enabled(self):
        tmpl = _media(
            "/Show S01E01.mkv",
            [Track(0, "hevc", "video"), Track(1, "ac3", "audio", "eng")],
        )
        target = _media(
            "/Show S01E02.mkv",
            [
                Track(0, "hevc", "video"),
                Track(1, "ac3", "audio", "eng"),
                Track(2, "aac", "audio", "jpn", enabled=True),
            ],
        )
        BatchDetector.apply_template(tmpl, target)
        self.assertFalse(target.tracks[-1].enabled)

    def test_external_state_transfers_to_own_episode_file_donor_dropped(self):
        tmpl = _media(
            "/Show S01E01.mkv",
            [
                Track(0, "hevc", "video"),
                Track(1, "ac3", "audio", "eng"),
                Track(
                    0, "subrip", "subtitle", "ukr",
                    enabled=True, source_path="/Show S01E01.ukr.srt",
                ),
                Track(
                    1, "aac", "audio", "ukr",
                    enabled=True, source_path="/donor.mka",
                ),
            ],
        )
        target = _media(
            "/Show S01E02.mkv",
            [
                Track(0, "hevc", "video"),
                Track(1, "ac3", "audio", "eng"),
                Track(
                    0, "subrip", "subtitle", "ukr",
                    enabled=False, source_path="/Show S01E02.ukr.srt",
                ),
                Track(
                    0, "subrip", "subtitle", "eng",
                    enabled=False, source_path="/Show S01E02.eng.srt",
                ),
            ],
        )
        dropped = BatchDetector.apply_template(tmpl, target)
        ext = {t.source_path: t.enabled for t in target.tracks if t.source_path}
        self.assertEqual(
            ext,
            {"/Show S01E02.ukr.srt": True, "/Show S01E02.eng.srt": False},
        )
        self.assertEqual([t.source_path for t in dropped], ["/donor.mka"])


class ExternalMatchingTests(unittest.TestCase):
    def test_generic_srt_does_not_match_episodes(self):
        self.assertFalse(external_matches_media("Show S01E01.mkv", "Show.srt"))
        self.assertFalse(external_matches_media("Show S01E02.mkv", "Show.srt"))
        self.assertFalse(external_matches_media("Show S01E01.mkv", "Show.ukr.srt"))

    def test_episode_srt_matches_only_its_episode(self):
        self.assertTrue(
            external_matches_media("Show S01E01.mkv", "Show S01E01.ukr.srt")
        )
        self.assertFalse(
            external_matches_media("Show S01E02.mkv", "Show S01E01.ukr.srt")
        )
        self.assertTrue(
            external_matches_media("Show.S01E01.1080p.mkv", "Show S01E01.ukr.srt")
        )

    def test_movie_matching_unchanged(self):
        self.assertTrue(external_matches_media("Movie.mkv", "Movie.en.srt"))
        self.assertTrue(external_matches_media("Movie[EtHD].mkv", "Movie.srt"))
        self.assertFalse(external_matches_media("Movie.mkv", "Movie S01E01.srt"))


class ScanAndDonorCandidateSymlinkTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_db_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_discover_external_tracks_per_episode(self):
        for name in (
            "Show S01E01.mkv",
            "Show S01E02.mkv",
            "Show.srt",
            "Show S01E01.ukr.srt",
            "Show S01E02.ukr.srt",
        ):
            with open(os.path.join(self.tmpdir, name), "wb") as fh:
                fh.write(b"x")

        def fake_probe(path, force=False, cache=None):
            return _media(path, [Track(0, "subrip", "subtitle", "und")])

        for ep, expected in (
            ("Show S01E01.mkv", "Show S01E01.ukr.srt"),
            ("Show S01E02.mkv", "Show S01E02.ukr.srt"),
        ):
            media = _media(
                os.path.join(self.tmpdir, ep), [Track(0, "hevc", "video")]
            )
            with mock.patch(
                "trackremux.core.library.MediaProbe.probe_cached",
                side_effect=fake_probe,
            ):
                found = discover_external_tracks(media.path, media)
            found_names = []
            for track in found:
                assert track.source_path is not None
                found_names.append(os.path.basename(track.source_path))
            self.assertEqual(found_names, [expected])

    def test_recursive_scan_does_not_follow_symlink_out_of_tree(self):
        root = os.path.join(self.tmpdir, "root")
        outside = os.path.join(self.tmpdir, "outside")
        os.makedirs(root)
        os.makedirs(outside)
        for path in (
            os.path.join(root, "inside.mkv"),
            os.path.join(outside, "outside.mkv"),
        ):
            with open(path, "wb") as fh:
                fh.write(b"x")
        os.symlink(outside, os.path.join(root, "escape"))

        def fake_probe(path, force=False, cache=None):
            return _media(path, [Track(0, "hevc", "video")])

        with mock.patch(
            "trackremux.core.library.MediaProbe.probe_cached", side_effect=fake_probe
        ):
            items = scan_media_path(root, recursive=True)
        self.assertEqual([m.filename for m in items], ["inside.mkv"])

    def test_donor_candidates_via_symlinked_dir_keep_media_info(self):
        real_dir = os.path.join(self.tmpdir, "real")
        os.makedirs(real_dir)
        target_path = os.path.join(real_dir, "movie.mkv")
        donor_path = os.path.join(real_dir, "movie_alt.mkv")
        for path in (target_path, donor_path):
            with open(path, "wb") as fh:
                fh.write(b"x")
        link_dir = os.path.join(self.tmpdir, "link")
        os.symlink(real_dir, link_dir)

        target = _media(target_path, [Track(1, "aac", "audio", "eng")], duration=100.0)
        scanned = [
            _media(os.path.join(link_dir, "movie.mkv"), [], duration=100.0),
            _media(
                os.path.join(link_dir, "movie_alt.mkv"),
                [Track(1, "ac3", "audio", "rus"), Track(2, "aac", "audio", "ukr")],
                duration=100.5,
            ),
        ]
        with mock.patch(
            "trackremux.core.library.scan_media_path", return_value=scanned
        ):
            results = find_donor_candidates(target, link_dir)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["audio_tracks"], 2)
        self.assertEqual(results[0]["duration"], 100.5)


class PreferAc3CrossSourceTests(unittest.TestCase):
    def test_external_default_ac3_disables_internal_hd(self):
        media = _media(
            "/movie.mkv",
            [
                Track(0, "hevc", "video"),
                Track(1, "dts", "audio", "eng", enabled=True),
                Track(
                    0, "ac3", "audio", "eng",
                    enabled=True, is_default=True, source_path="/movie.eng.ac3",
                ),
            ],
        )
        cfg = AppConfig(keep_langs=["eng"], prefer_ac3_over_hd=True)
        apply_track_edits(media, config=cfg)
        self.assertFalse(media.tracks[1].enabled)  # internal DTS
        self.assertTrue(media.tracks[2].enabled)  # external AC3


if __name__ == "__main__":
    unittest.main()
