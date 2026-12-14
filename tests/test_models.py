import unittest

from trackremux.core.models import Track


class TrackDisplayLanguageTests(unittest.TestCase):
    def test_infers_bracketed_iso_codes_including_nld_from_avi_titles(self):
        t_nld = Track(index=1, codec_name="mp3", codec_type="audio", tags={"title": "Audio Stream (NLD)"})
        self.assertEqual(t_nld.display_language, "nld")

        t_ukr = Track(index=2, codec_name="ac3", codec_type="audio", tags={"title": "Dub [UKR]"})
        self.assertEqual(t_ukr.display_language, "ukr")

        t_nl = Track(index=3, codec_name="mp3", codec_type="audio", tags={"title": "Commentary (NL)"})
        self.assertEqual(t_nl.display_language, "nld")

    def test_infers_full_language_names_and_cyrillic(self):
        self.assertEqual(
            Track(index=0, codec_name="mp3", codec_type="audio", tags={"title": "Dutch"}).display_language,
            "nld",
        )
        self.assertEqual(
            Track(index=0, codec_name="mp3", codec_type="audio", tags={"title": "Русский дубляж"}).display_language,
            "rus",
        )
        self.assertEqual(
            Track(index=0, codec_name="mp3", codec_type="audio", tags={"title": "NLD"}).display_language,
            "nld",
        )

    def test_avoids_false_positives_on_common_english_words(self):
        for title in ("This is a stereo track", "Audio Stream", "Surround 5.1", "Unknown (NLD)"):
            t = Track(index=1, codec_name="mp3", codec_type="audio", tags={"title": title})
            expected = "nld" if "(NLD)" in title else "und"
            self.assertEqual(t.display_language, expected, f"Unexpected inference for {title!r}")

    def test_explicit_language_tag_takes_precedence(self):
        t = Track(index=1, codec_name="aac", codec_type="audio", language="fre", tags={"title": "English"})
        self.assertEqual(t.display_language, "fre")


if __name__ == "__main__":
    unittest.main()
