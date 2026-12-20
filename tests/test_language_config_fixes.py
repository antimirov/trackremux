"""Regression tests for issues #52 (language matching) and #53 (config safety)."""

import argparse
import os
import tempfile
import unittest

from trackremux.cli import _build_remux_config, run_cli
from trackremux.core.config import AppConfig, _xdg_config_home
from trackremux.core.languages import (
    infer_language_from_title,
    is_valid_language_value,
    normalize_language_tag,
)
from trackremux.core.library import normalize_language_code
from trackremux.core.models import MediaFile, Track


def _media(*tracks):
    return MediaFile(path="/m.mkv", filename="m.mkv", tracks=list(tracks))


class NormalizeTagTests(unittest.TestCase):
    def test_table(self):
        cases = {
            "en-US": "eng", "en_US": "eng", "pt-BR": "por", "zh-Hans": "chi",
            "sr-Latn": "srp", "UND": "und", "und": "und", "nob": "nor",
            "nno": "nor", "nb": "nor", "alb": "alb", "sqi": "alb",
            "ces": "cze", "deu": "ger", "fra": "fre", "zho": "chi",
            "Dutch": "nld", "EN": "eng", "xyz": "xyz", "xyz-AB": "xyz",
            "": "", "  eng  ": "eng",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_language_tag(raw), expected)

    def test_validity_table(self):
        for raw in ("eng", "en", "en-US", "english", "nob", "xyz", "pt-BR"):
            with self.subTest(raw=raw):
                self.assertTrue(is_valid_language_value(raw))
        for raw in ("enlish", "englishh", "e", "eng1", "", "en-"):
            with self.subTest(raw=raw):
                self.assertFalse(is_valid_language_value(raw))

    def test_normalize_language_code(self):
        self.assertEqual(normalize_language_code("en-US"), "eng")
        self.assertEqual(normalize_language_code("pt-BR"), "por")
        self.assertEqual(normalize_language_code("nob"), "nor")
        with self.assertRaises(ValueError):
            normalize_language_code("enlish")


class KeepDiscardMatchingTests(unittest.TestCase):
    def test_bcp47_and_macrolanguage_tracks_match_keep(self):
        media = _media(
            Track(1, "aac", "audio", language="en-US"),
            Track(2, "aac", "audio", language="pt-BR"),
            Track(3, "aac", "audio", language="nob"),
            Track(4, "aac", "audio", language="sqi"),
            Track(5, "aac", "audio", language="rus"),
        )
        cfg = AppConfig(keep_langs=["eng", "por", "nor", "alb"])
        states = cfg.get_target_states(media)
        self.assertEqual(states, {1: True, 2: True, 3: True, 4: True, 5: False})

    def test_keep_list_accepts_bcp47_and_names(self):
        media = _media(Track(1, "aac", "audio", language="eng"))
        cfg = AppConfig(keep_langs=["en-US"])
        self.assertTrue(cfg.get_target_states(media)[1])

    def test_discard_wins_over_keep(self):
        media = _media(Track(1, "aac", "audio", language="eng"))
        cfg = AppConfig(keep_langs=["eng"], discard_langs=["en-US"])
        self.assertFalse(cfg.get_target_states(media)[1])

    def test_und_sole_audio_not_dropped_by_keep_list(self):
        media = _media(
            Track(1, "aac", "audio", language="und"),
            Track(2, "subrip", "subtitle", language="rus"),
        )
        cfg = AppConfig(keep_langs=["eng"])
        states = cfg.get_target_states(media)
        self.assertTrue(states[1])   # sole audio survives
        self.assertFalse(states[2])  # non-kept subtitle still dropped

    def test_und_default_audio_not_dropped_but_explicit_discard_drops(self):
        media = _media(
            Track(1, "aac", "audio", language="und", is_default=True),
            Track(2, "aac", "audio", language="eng"),
        )
        self.assertTrue(AppConfig(keep_langs=["eng"]).get_target_states(media)[1])
        cfg = AppConfig(keep_langs=["eng"], discard_langs=["und"])
        self.assertFalse(cfg.get_target_states(media)[1])

    def test_und_non_main_audio_still_dropped(self):
        media = _media(
            Track(1, "aac", "audio", language="eng", is_default=True),
            Track(2, "aac", "audio", language="und"),
        )
        self.assertFalse(AppConfig(keep_langs=["eng"]).get_target_states(media)[2])


class TitleInferenceTests(unittest.TestCase):
    def test_table(self):
        cases = {
            "The Cat Returns": None,
            "Director's Cut": None,
            "Signs and Songs": None,
            "English Commentary": "eng",
            "English SDH": "eng",
            "Dub [UKR]": "ukr",
            "Audio (pt-BR)": "por",
            "NLD": "nld",
            "Dub RUS": "rus",
            "Русский дубляж": "rus",
        }
        for title, expected in cases.items():
            with self.subTest(title=title):
                self.assertEqual(infer_language_from_title(title), expected)

    def test_sdh_markers(self):
        cases = {
            "SDH": True, "English SDH": True, "CC": True,
            "English (CC)": True, "Closed Captions": True,
            "Subtitles for the deaf": True, "Hearing Impaired": True,
            "English": False, "Forced": False, "Success": False,
        }
        for title, expected in cases.items():
            with self.subTest(title=title):
                track = Track(1, "subrip", "subtitle", tags={"title": title})
                self.assertEqual(track.is_sdh, expected)


class ConfigValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.path = os.path.join(self.tmpdir, "config.toml")

    def _load(self, text):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return AppConfig.load(self.path)

    def test_unknown_key_is_loud(self):
        cfg = self._load('[preferences]\nkeep_lang = ["eng"]\n')
        self.assertIsNotNone(cfg.load_error)
        self.assertIn("keep_lang", cfg.load_error)

    def test_unknown_section_is_loud(self):
        cfg = self._load('[preferences]\nkeep_langs = ["eng"]\n[other]\nx = 1\n')
        self.assertIsNotNone(cfg.load_error)
        self.assertIn("other", cfg.load_error)

    def test_invalid_keep_language_is_loud(self):
        cfg = self._load('[preferences]\nkeep_langs = ["enlish"]\n')
        self.assertIsNotNone(cfg.load_error)
        self.assertIn("keep_langs", cfg.load_error)
        self.assertIn("enlish", cfg.load_error)

    def test_languages_normalized_on_load(self):
        cfg = self._load('[preferences]\nkeep_langs = ["EN", "en-US", "nob", "uk"]\n')
        self.assertIsNone(cfg.load_error)
        self.assertEqual(cfg.keep_langs, ["eng", "nor", "ukr"])

    def test_missing_config(self):
        missing = os.path.join(self.tmpdir, "nope.toml")
        cfg = AppConfig.load(missing)
        self.assertIsNone(cfg.load_error)
        self.assertFalse(cfg.source_exists)
        cfg = AppConfig.load(missing, require_exists=True)
        self.assertIsNotNone(cfg.load_error)
        self.assertIn("not found", cfg.load_error or "")

    def test_save_preserves_comments_and_unrelated_lines(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(
                "# my header comment\n"
                "[preferences]\n"
                'keep_langs = ["rus"] # keep russian\n'
                "\n"
                "# trailing comment\n"
            )
        cfg = AppConfig.load(self.path)
        cfg.keep_langs = ["eng"]
        cfg.discard_sdh = True
        cfg.save(self.path)
        with open(self.path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("# my header comment", text)
        self.assertIn("# keep russian", text)
        self.assertIn("# trailing comment", text)
        self.assertIn('keep_langs = ["eng"]', text)
        self.assertIn("discard_sdh = true", text)
        reloaded = AppConfig.load(self.path)
        self.assertIsNone(reloaded.load_error)
        self.assertEqual(reloaded.keep_langs, ["eng"])
        self.assertTrue(reloaded.discard_sdh)

    def test_save_refuses_malformed_existing_config(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write('[preferences]\nkeep_langs = ["unclosed\n')
        with self.assertRaises(ValueError):
            AppConfig(keep_langs=["eng"]).save(self.path)
        # Original content untouched.
        with open(self.path, encoding="utf-8") as fh:
            self.assertIn("unclosed", fh.read())

    def test_save_refuses_unknown_key_config(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write('[preferences]\ncustom_thing = 3\n')
        with self.assertRaises(ValueError) as ctx:
            AppConfig().save(self.path)
        self.assertIn("custom_thing", str(ctx.exception))

    def test_save_validates_languages(self):
        with self.assertRaises(ValueError) as ctx:
            AppConfig(keep_langs=["enlish"]).save(self.path)
        self.assertIn("keep_langs", str(ctx.exception))
        self.assertFalse(os.path.exists(self.path))

    def test_xdg_relative_ignored(self):
        self.assertTrue(os.path.isabs(_xdg_config_home({"XDG_CONFIG_HOME": "rel/path"})))
        self.assertNotIn("rel", _xdg_config_home({"XDG_CONFIG_HOME": "rel/path"}))
        self.assertEqual(
            _xdg_config_home({"XDG_CONFIG_HOME": "/abs/path"}), "/abs/path"
        )
        self.assertTrue(os.path.isabs(_xdg_config_home({"XDG_CONFIG_HOME": ""})))


class CliPrecedenceTests(unittest.TestCase):
    def _args(self, config_path, **overrides):
        args = argparse.Namespace(
            apply_profile=False, config=config_path, keep_langs=None,
            discard_langs=None, discard_commentaries=False,
            discard_descriptions=False, discard_sdh=False,
            prefer_ac3_over_hd=False,
        )
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def test_discard_langs_flag_beats_profile_keep(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            AppConfig(keep_langs=["eng", "rus"]).save(path)
            cfg = _build_remux_config(self._args(path, discard_langs="eng"))
            self.assertIsNotNone(cfg)
            assert cfg is not None
            self.assertEqual(cfg.keep_langs, ["rus"])
            self.assertEqual(cfg.discard_langs, ["eng"])
            media = _media(Track(1, "aac", "audio", language="en-US"))
            self.assertFalse(cfg.get_target_states(media)[1])

    def test_keep_langs_flag_beats_profile_discard(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            AppConfig(discard_langs=["eng"]).save(path)
            cfg = _build_remux_config(self._args(path, keep_langs="en-US"))
            self.assertIsNotNone(cfg)
            assert cfg is not None
            self.assertEqual(cfg.keep_langs, ["eng"])
            self.assertEqual(cfg.discard_langs, [])


class SkillInstallTests(unittest.TestCase):
    def test_refuses_overwrite_differing_skill_without_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest_dir = os.path.join(tmp, "skills", "trackremux")
            os.makedirs(dest_dir)
            dest = os.path.join(dest_dir, "SKILL.md")
            with open(dest, "w", encoding="utf-8") as fh:
                fh.write("my local edits\n")
            rc = run_cli(["skill", "--dir", os.path.join(tmp, "skills")])
            self.assertEqual(rc, 1)
            with open(dest, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "my local edits\n")
            rc = run_cli(["skill", "--dir", os.path.join(tmp, "skills"), "--force"])
            self.assertEqual(rc, 0)
            with open(dest, encoding="utf-8") as fh:
                self.assertIn("name: trackremux", fh.read())
            # Reinstalling identical content is idempotent without --force.
            rc = run_cli(["skill", "--dir", os.path.join(tmp, "skills")])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
