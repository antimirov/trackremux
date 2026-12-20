import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from trackremux.core.cache import ProbeCache
from trackremux.core.config import AppConfig
from trackremux.core.donor import DonorAligner, DonorCache
from trackremux.core.languages import LANGUAGE_MAP, guess_language_from_filename
from trackremux.core.library import (
    discover_external_tracks,
    guess_language_from_path,
    import_donor_tracks,
    scan_media_path,
)
from trackremux.core.models import MediaFile, Track
from trackremux.core.probe import MediaProbe


class CoreHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_ch_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_donor_aligner_rejects_silence_and_finds_late_shift(self):
        silence = [-70.0] * 300
        self.assertEqual(DonorAligner._sliding_mae(silence, silence, 10, 15.0), (0.0, 0.0))

        # Pattern starts after 25s (beyond the old 200-sample / 20s cutoff)
        base = [-70.0] * 260 + [-20.0, -10.0, -40.0, -15.0, -50.0] * 30
        shifted = [-70.0] * 10 + base  # ref leads query by +1.0s? query shifted +10 -> ref_start=0
        off, conf = DonorAligner._sliding_mae(shifted, base, 10, 15.0)
        self.assertAlmostEqual(off, 1.0, places=1)
        self.assertGreater(conf, 0.8)

    def test_donor_cache_realpath_self_exclusion_and_duration_update(self):
        real_file = os.path.join(self.tmpdir, "movie.mkv")
        link_file = os.path.join(self.tmpdir, "movie_link.mkv")
        with open(real_file, "wb") as fh:
            fh.write(b"x")
        os.symlink(real_file, link_file)

        dc = DonorCache()
        dc.register(real_file, 100.0)
        dc.register(real_file, 200.0)  # update duration
        self.assertEqual(dc.get_donors(link_file, 200.0), [])

    def test_config_id_keying_normalization_and_commentary_rules(self):
        internal_eng = Track(index=1, codec_name="dts", codec_type="audio", language="eng")
        internal_ac3 = Track(index=2, codec_name="ac3", codec_type="audio", language="en", is_default=True)
        external_rus = Track(
            index=1,
            codec_name="ac3",
            codec_type="audio",
            language="rus",
            source_path="/donor.ac3",
        )
        sub_desc = Track(
            index=3, codec_name="subrip", codec_type="subtitle", language="eng", tags={"title": "Audio Description"}
        )
        directors_cut = Track(
            index=4, codec_name="ac3", codec_type="audio", language="eng", tags={"title": "Director's Cut"}
        )
        self.assertFalse(directors_cut.is_commentary)

        media = MediaFile(
            path="/m.mkv",
            filename="m.mkv",
            tracks=[internal_eng, internal_ac3, external_rus, sub_desc, directors_cut],
        )
        cfg = AppConfig(
            keep_langs=["eng", "rus"],
            prefer_ac3_over_hd=True,
            discard_descriptions=True,
            discard_commentaries=True,
        )
        cfg.apply_to(media)
        self.assertFalse(internal_eng.enabled)  # "en" AC3 default disables "eng" DTS
        self.assertTrue(internal_ac3.enabled)
        self.assertTrue(external_rus.enabled)  # no index=1 collision with internal_eng
        self.assertTrue(sub_desc.enabled)  # discard_descriptions applies to audio only
        self.assertTrue(directors_cut.enabled)

        bad_toml = os.path.join(self.tmpdir, "bad.toml")
        with open(bad_toml, "w", encoding="utf-8") as fh:
            fh.write('[preferences]\nkeep_langs = "eng"\ndiscard_sdh = "false"\n')
        loaded = AppConfig.load(bad_toml)
        self.assertIsNotNone(loaded.load_error)

    def test_languages_and_external_track_preservation(self):
        self.assertEqual(LANGUAGE_MAP["ja"], "jpn")
        self.assertEqual(LANGUAGE_MAP["ice"], "isl")
        self.assertEqual(LANGUAGE_MAP["slo"], "svk")
        self.assertEqual(guess_language_from_filename("movie.unknown.eng.srt"), "eng")
        self.assertEqual(guess_language_from_path("It.2017/It.2017.rus.mka"), "rus")

        main = os.path.join(self.tmpdir, "It.mkv")
        ext = os.path.join(self.tmpdir, "It.ita.mka")
        for p in (main, ext):
            with open(p, "wb") as fh:
                fh.write(b"x")
        main_media = MediaFile(
            path=main, filename="It.mkv", tracks=[Track(index=0, codec_name="hevc", codec_type="video")]
        )
        ext_media = MediaFile(
            path=ext,
            filename="It.ita.mka",
            tracks=[Track(index=0, codec_name="ac3", codec_type="audio", language="rus")],
        )
        with mock.patch("trackremux.core.library.MediaProbe.probe_cached", return_value=ext_media):
            found = discover_external_tracks(main, main_media)
            with self.assertRaises(ValueError):
                import_donor_tracks(main_media, ext, ref_track=0)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].language, "rus")  # embedded tag preserved
        self.assertEqual(found[0].trackremux_id, 1)  # does not collide with video 0

    def test_recursive_scan_terminates_on_symlink_loop(self):
        sub = os.path.join(self.tmpdir, "sub")
        os.makedirs(sub)
        os.symlink(self.tmpdir, os.path.join(sub, "loop"))
        items = scan_media_path(self.tmpdir, recursive=True)
        self.assertEqual(items, [])

    def test_probe_handles_na_fields_and_uppercase_language_and_fail_closed_cache(self):
        media_path = os.path.join(self.tmpdir, "edge.mkv")
        with open(media_path, "wb") as fh:
            fh.write(b"12345")
        payload = {
            "format": {"duration": "N/A", "size": "N/A"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "audio",
                    "codec_name": None,
                    "bit_rate": "N/A",
                    "tags": {"LANGUAGE": "eng", "BPS": "640000"},
                    "disposition": {},
                }
            ],
        }
        fake_res = mock.Mock(returncode=0, stdout=json.dumps(payload).encode("utf-8"), stderr=b"")
        with mock.patch("trackremux.core.probe.subprocess.run", return_value=fake_res):
            mf = MediaProbe.probe(media_path)
        self.assertEqual(mf.duration, 0.0)
        self.assertEqual(mf.size_bytes, 5)
        self.assertEqual(mf.tracks[0].codec_name, "unknown")
        self.assertEqual(mf.tracks[0].language, "eng")
        self.assertEqual(mf.tracks[0].bit_rate, 640000)

        cache = ProbeCache(db_path=os.path.join(self.tmpdir, "cache.db"))
        cache.close()
        self.assertFalse(cache.verify_cached_entry(mf))


if __name__ == "__main__":
    unittest.main()
