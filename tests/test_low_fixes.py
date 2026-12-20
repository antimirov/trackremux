import curses
import os
import shutil
import tempfile
import unittest
from unittest import mock

from trackremux.__main__ import do_cleanup
from trackremux.core import history
from trackremux.core.config import AppConfig
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.probe import MediaProbe
from trackremux.tui.batch_progress import BatchProgressView
from trackremux.tui.constants import KEY_C_LOWER, KEY_ENTER, KEY_ESC
from trackremux.tui.editor import TrackEditor
from trackremux.tui.explorer import FileExplorer
from trackremux.tui.progress import ProgressView


class RecordingStdscr:
    def __init__(self, height=24, width=100):
        self._h = height
        self._w = width
        self.lines = []

    def getmaxyx(self):
        return (self._h, self._w)

    def erase(self):
        self.lines.clear()

    def refresh(self):
        pass

    def attron(self, *_):
        pass

    def attroff(self, *_):
        pass

    def addstr(self, y, x, text, *_):
        self.lines.append(text)


class LowFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_low_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # Issue #13: _copy_status rendering, scoped convert_audio, and FileExplorer / search
    def test_progress_and_batch_render_copy_status(self):
        scr = RecordingStdscr()

        class DummyApp:
            stdscr = scr
            mouse_enabled = False

        media = MediaFile(
            path=os.path.join(self.tmpdir, "clip.mkv"),
            filename="clip.mkv",
            duration=60.0,
            tracks=[Track(0, "ac3", "audio")],
        )
        with mock.patch("curses.color_pair", return_value=0), mock.patch("threading.Thread"):
            pv = ProgressView(DummyApp(), media, back_view=None)
            with mock.patch("trackremux.tui.progress.copy_to_clipboard", return_value=True):
                pv.handle_input(ord("c"))
            pv.draw()
            self.assertTrue(any("Copied!" in ln for ln in scr.lines))

            batch_group = mock.Mock(name="S01", files=[media], count=1)
            bpv = BatchProgressView(DummyApp(), batch_group, media, back_view=None)
            with mock.patch("trackremux.tui.batch_progress.copy_to_clipboard", return_value=True):
                bpv.handle_input(ord("c"))
            bpv.draw()
            self.assertTrue(any("Copied!" in ln for ln in scr.lines))

    def test_convert_audio_does_not_leak_from_existing_output(self):
        scr = RecordingStdscr()

        class DummyApp:
            stdscr = scr
            config = AppConfig()
            mouse_enabled = False

            class settings:
                convert_audio = False
                output_mode = OutputMode.LOCAL
                output_mode_chosen = False
                profile_hint_dismissed = False

        src = os.path.join(self.tmpdir, "Movie.mkv")
        out = os.path.join(self.tmpdir, "converted_Movie.mkv")
        with open(out, "wb") as fh:
            fh.write(b"fake")

        src_media = MediaFile(
            path=src,
            filename="Movie.mkv",
            tracks=[Track(index=1, codec_name="dts", codec_type="audio", language="eng")],
        )
        out_media = MediaFile(
            path=out,
            filename="converted_Movie.mkv",
            tracks=[Track(index=0, codec_name="ac3", codec_type="audio", language="eng", tags={"trackremux_id": "1"})],
        )

        with mock.patch("threading.Thread"):
            ed = TrackEditor(DummyApp(), src_media)
        ed.output_name = out
        with mock.patch.object(MediaProbe, "probe_cached", return_value=out_media):
            ed._recognize_existing_output()

        # Local editor enables convert_audio, but session default stays False
        self.assertTrue(ed.convert_audio)
        self.assertFalse(DummyApp.settings.convert_audio)

        # Explicit [C] toggle updates both local and session setting
        ed.handle_input(KEY_C_LOWER)
        self.assertFalse(ed.convert_audio)
        self.assertFalse(DummyApp.settings.convert_audio)

    def test_file_explorer_incremental_slash_search(self):
        scr = RecordingStdscr()

        class DummyApp:
            stdscr = scr
            mouse_enabled = False
            scanner = mock.Mock()
            donor_cache = None
            queue_manager = mock.Mock(get_tasks=lambda: [])

        with mock.patch("curses.color_pair", return_value=0), mock.patch("threading.Thread"):
            exp = FileExplorer(DummyApp(), self.tmpdir)
        exp.loading = False
        exp.dirs = ["Action"]
        exp.files = ["Inception (2010).mkv", "Dune (2021).mkv", "Interstellar (2014).mkv"]

        exp.handle_input(ord("/"))
        self.assertTrue(exp.searching)
        for ch in "inc":
            exp.handle_input(ord(ch))
        self.assertEqual(exp._get_filtered_items(), ["Inception (2010).mkv"])

        exp.handle_input(curses.KEY_BACKSPACE)
        exp.handle_input(curses.KEY_BACKSPACE)
        self.assertEqual(exp.search_query, "i")
        self.assertEqual(
            exp._get_filtered_items(),
            ["Action", "Inception (2010).mkv", "Interstellar (2014).mkv"],
        )

        with mock.patch("curses.color_pair", return_value=0):
            exp.draw()
        self.assertTrue(any("Filter: /i_" in ln for ln in scr.lines))

        exp.handle_input(KEY_ENTER)
        self.assertFalse(exp.searching)
        exp.handle_input(KEY_ESC)
        self.assertEqual(exp.search_query, "")

    # Issue #14: history log rotation & do_cleanup broken symlink tolerance
    def test_history_rotation_and_cleanup_broken_symlink(self):
        xdg_data = os.path.join(self.tmpdir, "xdg_data")
        log_dir = os.path.join(xdg_data, "trackremux")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "history.log")
        with open(log_path, "wb") as fh:
            fh.write(b"x" * 128)

        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": xdg_data}), mock.patch.object(
            history, "MAX_HISTORY_BYTES", 64
        ):
            history.save_command(["ffmpeg", "-version"], "a.mkv", "b.mkv")

        self.assertTrue(os.path.exists(log_path + ".1"))
        self.assertTrue(os.path.exists(log_path))

        # Broken symlink inside .trackremux_trash must not crash do_cleanup()
        trash_dir = os.path.join(self.tmpdir, ".trackremux_trash")
        os.makedirs(trash_dir, exist_ok=True)
        os.symlink(os.path.join(self.tmpdir, "missing_target"), os.path.join(trash_dir, "dangling.mkv"))
        do_cleanup(self.tmpdir, assume_yes=True)
        self.assertFalse(os.path.exists(trash_dir))


if __name__ == "__main__":
    unittest.main()
