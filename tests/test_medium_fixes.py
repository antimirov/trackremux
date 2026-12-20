import curses
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from trackremux.core.batch import BatchDetector
from trackremux.core.config import AppConfig
from trackremux.core.converter import MediaConverter
from trackremux.core.history import save_command
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.preview import MediaPreview
from trackremux.core.queue import QueueManager
from trackremux.tui.batch_selector import BatchSelectorView
from trackremux.tui.constants import KEY_P_LOWER
from trackremux.tui.editor import TrackEditor
from trackremux.tui.explorer import FileExplorer
from trackremux.tui.progress import ProgressView
from trackremux.tui.queue_view import QueueView
from trackremux.tui.ui_helpers import clamp_modal, safe_addstr


class FakeStdscr:
    def __init__(self, height=14, width=48):
        self._h = height
        self._w = width
        self.calls = []

    def getmaxyx(self):
        return (self._h, self._w)

    def erase(self):
        pass

    def refresh(self):
        pass

    def attron(self, *_):
        pass

    def attroff(self, *_):
        pass

    def addstr(self, y, x, text, *_):
        # Simulate strict ncurses bounds & bottom-right cell error
        if y < 0 or y >= self._h or x < 0 or x >= self._w:
            raise curses.error("out of bounds")
        if y == self._h - 1 and x + len(text) >= self._w:
            raise curses.error("bottom-right cell")
        if x + len(text) > self._w:
            raise curses.error("line overflow")
        self.calls.append((y, x, text))


class MediumFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_med_test_")

    def tearDown(self):
        MediaPreview.cleanup()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # Issue #7: safe_addstr & narrow-terminal rendering
    def test_safe_addstr_and_narrow_views_do_not_crash(self):
        scr = FakeStdscr(height=12, width=42)
        safe_addstr(scr, 11, 0, "X" * 100)  # Clips to width-1 on bottom row
        safe_addstr(scr, -1, 0, "skip")
        safe_addstr(scr, 5, -2, "abcdef")

        mw, mh, my, mx = clamp_modal(12, 42, 74, 16)
        self.assertLessEqual(mw, 40)
        self.assertLessEqual(mh, 10)
        self.assertGreaterEqual(mx, 0)
        self.assertGreaterEqual(my, 0)

        class DummyApp:
            stdscr = scr
            config = AppConfig()
            mouse_enabled = True
            queue_manager: QueueManager
            queue_worker: mock.Mock

            class settings:
                convert_audio = False
                output_mode = OutputMode.LOCAL
                output_mode_chosen = False
                profile_hint_dismissed = False

        media = MediaFile(
            path=os.path.join(self.tmpdir, "Long Movie Title (2025).mkv"),
            filename="Long Movie Title (2025).mkv",
            duration=120.0,
            size_bytes=1_000_000_000,
            tracks=[Track(index=0, codec_name="hevc", codec_type="video")],
        )
        app = DummyApp()
        app.queue_manager = QueueManager(queue_file_path=os.path.join(self.tmpdir, "q.json"))
        app.queue_worker = mock.Mock(is_running=lambda: False, current_task=None, percent=0)

        with mock.patch("curses.color_pair", return_value=0), mock.patch("threading.Thread"):
            ed = TrackEditor(app, media)
            ed.showing_overwrite_warning = True
            ed.residual_file_to_delete = "/tmp/converted_Long Movie Title (2025).mkv"
            ed.draw()
            ed.showing_overwrite_warning = False
            ed.showing_profile_overlay = True
            ed.draw()

            qv = QueueView(app, back_view=ed)
            qv.draw()

            exp = FileExplorer(app, self.tmpdir)
            exp.loading = False
            exp.batches = [mock.Mock(name="Series", display_fingerprint="(eng)", count=2, files=[media, media])]
            exp.draw()

            bs = BatchSelectorView(app, exp)
            bs.draw()

            pv = ProgressView(app, media, back_view=ed)
            pv.draw()

    # Issue #8: shlex.join & safe ffmpeg path normalization
    def test_history_uses_shlex_quoting_and_converter_abspath(self):
        hist_dir = os.path.join(self.tmpdir, "xdg_data")
        cmd = ["ffmpeg", "-i", "/tmp/-evil (2025).mkv", "/tmp/out's file.mkv"]
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": hist_dir}):
            save_command(cmd, "/tmp/-evil (2025).mkv", "/tmp/out's file.mkv")
        log_path = os.path.join(hist_dir, "trackremux", "history.log")
        with open(log_path, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("'/tmp/-evil (2025).mkv'", content)
        self.assertIn("'\"'\"'", content)

        media = MediaFile(
            path="-leading_dash.mkv",
            filename="-leading_dash.mkv",
            tracks=[Track(index=0, codec_name="hevc", codec_type="video")],
        )
        built = MediaConverter.build_ffmpeg_command(media, "out.mkv")
        i_idx = built.index("-i")
        self.assertTrue(os.path.isabs(built[i_idx + 1]))
        self.assertFalse(built[i_idx + 1].startswith("-"))

    # Issue #9: Shared footer hitboxes + full [P] profile reset
    def test_footer_consistency_and_profile_reset(self):
        class DummyApp:
            stdscr = FakeStdscr(height=30, width=120)
            config = AppConfig(
                keep_langs=["eng"],
                discard_langs=["rus"],
                prefer_ac3_over_hd=True,
                discard_commentaries=True,
                discard_descriptions=True,
                discard_sdh=True,
            )
            mouse_enabled = True

            class settings:
                convert_audio = True
                output_mode = OutputMode.REMOTE
                output_mode_chosen = False
                profile_hint_dismissed = False

        media = MediaFile(
            path=os.path.join(self.tmpdir, "m.mkv"),
            filename="m.mkv",
            tracks=[Track(index=0, codec_name="ac3", codec_type="audio")],
        )
        with mock.patch("threading.Thread"):
            ed = TrackEditor(DummyApp(), media)
        footer = ed._build_footer(120)
        self.assertIn("[D] Donor", footer)
        self.assertIn("[C] DTS>AC3:On", footer)

        # Mutate transient profile overlay fields, then press [P] -> all 6 fields reset
        ed._profile_discard_commentaries = False
        ed._profile_discard_descriptions = False
        ed._profile_discard_sdh = False
        ed._profile_save_msg = "old msg"
        ed.handle_input(KEY_P_LOWER)
        self.assertTrue(ed._profile_discard_commentaries)
        self.assertTrue(ed._profile_discard_descriptions)
        self.assertTrue(ed._profile_discard_sdh)
        self.assertEqual(ed._profile_save_msg, "")

    # Issue #10: QueueManager.reload_if_changed & non-blocking async preview
    def test_queue_reload_if_changed_skips_unchanged_and_async_preview_nonblocking(self):
        qpath = os.path.join(self.tmpdir, "q.json")
        qm = QueueManager(queue_file_path=qpath)
        media = MediaFile(path="/tmp/a.mkv", filename="a.mkv", tracks=[Track(0, "ac3", "audio")])
        qm.add_task(media, OutputMode.LOCAL, False)

        with mock.patch.object(qm, "load", wraps=qm.load) as mock_load:
            self.assertFalse(qm.reload_if_changed())
            mock_load.assert_not_called()

        class DummyApp:
            stdscr = FakeStdscr(height=30, width=120)
            config = AppConfig()
            mouse_enabled = False

            class settings:
                convert_audio = False
                output_mode = OutputMode.LOCAL
                output_mode_chosen = False
                profile_hint_dismissed = False

        with mock.patch("threading.Thread"):
            ed = TrackEditor(DummyApp(), media)

        extracted_evt = __import__("threading").Event()
        allow_finish = __import__("threading").Event()

        def slow_extract(*_args, **_kwargs):
            extracted_evt.set()
            allow_finish.wait(timeout=2.0)
            return os.path.join(self.tmpdir, "fake.wav")

        with mock.patch.object(MediaPreview, "extract_snippet", side_effect=slow_extract), mock.patch.object(
            MediaPreview, "play_snippet"
        ):
            ed._play_current_track()
            self.assertIn("Extracting", ed.status_message)
            self.assertTrue(extracted_evt.wait(timeout=2.0))
            allow_finish.set()
            time.sleep(0.05)
            self.assertIn("Playing", ed.status_message)

    # Issue #11: BatchDetector >= 2 files & template preserves target stats tags + donor tracks
    def test_batch_detector_skips_singletons_and_apply_template_preserves_stats(self):
        movie1 = MediaFile(
            path="/Movies/A.mkv",
            filename="A.mkv",
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="ac3", codec_type="audio", language="eng", channels=6),
            ],
        )
        movie2 = MediaFile(
            path="/Movies/B.mkv",
            filename="B.mkv",
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="dts", codec_type="audio", language="rus", channels=6),
                Track(index=2, codec_name="subrip", codec_type="subtitle", language="eng"),
            ],
        )
        # Distinct movies must NOT form 1-file batches
        self.assertEqual(BatchDetector.detect_groups([movie1, movie2]), [])

        ep1 = MediaFile(
            path="/Show/Show S01E01.mkv",
            filename="Show S01E01.mkv",
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="ac3", codec_type="audio", language="eng", tags={"BPS": "640000", "title": "Ep1"}),
            ],
        )
        ep2 = MediaFile(
            path="/Show/Show S01E02.mkv",
            filename="Show S01E02.mkv",
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video"),
                Track(index=1, codec_name="ac3", codec_type="audio", language="eng", tags={"BPS": "448000", "title": "Ep2"}),
            ],
        )
        groups = BatchDetector.detect_groups([ep1, ep2])
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].count, 2)

        # Edit template (disable audio + attach donor) and apply to ep2
        ep1.tracks[1].enabled = False
        ep1.tracks[1].language = "und"
        ep1.tracks.append(
            Track(index=1, codec_name="aac", codec_type="audio", language="ukr", enabled=True, source_path="/donor.mka")
        )
        dropped = BatchDetector.apply_template(ep1, ep2)
        self.assertFalse(ep2.tracks[1].enabled)
        self.assertEqual(ep2.tracks[1].language, "und")
        self.assertEqual(ep2.tracks[1].tags["BPS"], "448000")  # Preserved!
        # #54: the template episode's donor file is NOT copied to ep2;
        # it is reported as dropped instead.
        self.assertEqual(len(ep2.tracks), 2)
        self.assertEqual([t.source_path for t in dropped], ["/donor.mka"])

    # Issue #12: AppConfig TOML comments, escaping, load_error, and language aliases
    def test_app_config_toml_comments_escaping_and_language_aliases(self):
        cfg_path = os.path.join(self.tmpdir, "config.toml")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write(
                '[preferences]\n'
                'keep_langs = ["EN", "uk"] # inline comment\n'
                'discard_langs = ["ru"]\n'
                'prefer_ac3_over_hd = true # another comment\n'
            )
        cfg = AppConfig.load(cfg_path)
        self.assertIsNone(cfg.load_error)
        self.assertTrue(cfg.prefer_ac3_over_hd)
        self.assertTrue(cfg._should_keep("eng"))
        self.assertTrue(cfg._should_keep("ukr"))
        self.assertFalse(cfg._should_keep("rus"))

        # Malformed TOML sets load_error without crashing
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write('keep_langs = ["unclosed\n')
        bad = AppConfig.load(cfg_path)
        self.assertIsNotNone(bad.load_error)


if __name__ == "__main__":
    unittest.main()
