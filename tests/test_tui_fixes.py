import curses
import os
import shutil
import tempfile
import unicodedata
import unittest
from unittest import mock

from trackremux.core.library import find_converted_output, find_converted_outputs
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.scanner import GlobalScanner
from trackremux.tui.batch_progress import BatchProgressView
from trackremux.tui.explorer import FileExplorer, get_display_name
from trackremux.tui.help import HelpView
from trackremux.tui.progress import ProgressView
from trackremux.tui.ui_helpers import safe_addstr


class _TinyStdscr:
    def __init__(self, h: int, w: int):
        self.h = h
        self.w = w

    def getmaxyx(self):
        return (self.h, self.w)

    def erase(self):
        pass

    def refresh(self):
        pass

    def addstr(self, _y, _x, text, _attr=0):
        text.encode("utf-8")  # raises UnicodeEncodeError on lone surrogates


class TUIFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_tfix_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_converted_detection_finds_mkv_for_non_mkv_source(self):
        mp4 = os.path.join(self.tmpdir, "clip.mp4")
        conv_mkv = os.path.join(self.tmpdir, "converted_clip.mkv")
        for p in (mp4, conv_mkv):
            with open(p, "wb") as fh:
                fh.write(b"x")
        self.assertEqual(find_converted_output(mp4, cwd=self.tmpdir), conv_mkv)
        bulk = find_converted_outputs([mp4], cwd=self.tmpdir)
        self.assertEqual(bulk[mp4], conv_mkv)

    def test_safe_addstr_handles_surrogates_and_cjk_width(self):
        scr = _TinyStdscr(10, 20)
        safe_addstr(scr, 0, 0, "bad\udcffname.mkv", 0)
        truncated = get_display_name("日本語のとても長い映画タイトル.mkv", 12)
        self.assertTrue(truncated.rstrip().endswith("..."))
        self.assertEqual(
            sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in truncated),
            12,
        )

    def test_help_view_handles_tiny_terminal(self):
        class DummyApp:
            stdscr = _TinyStdscr(3, 10)

            def switch_view(self, _v):
                pass

        with mock.patch("curses.color_pair", return_value=0):
            hv = HelpView(DummyApp(), "FileExplorer", back_view=None)
            hv.draw()
            hv.handle_input(curses.KEY_DOWN)

    def test_explorer_hd_filter_and_scoped_refresh_and_priority_preservation(self):
        class DummyApp:
            stdscr = _TinyStdscr(24, 80)
            scanner = GlobalScanner()
            donor_cache = None

        try:
            with mock.patch("threading.Thread"):
                exp = FileExplorer(DummyApp(), self.tmpdir)
            exp.files = ["truehd.mkv", "aac.mkv"]
            m_thd = MediaFile(
                path=os.path.join(self.tmpdir, "truehd.mkv"),
                filename="truehd.mkv",
                tracks=[Track(index=0, codec_name="truehd", codec_type="audio")],
            )
            setattr(m_thd, "probed", True)  # noqa: B010
            m_aac = MediaFile(
                path=os.path.join(self.tmpdir, "aac.mkv"),
                filename="aac.mkv",
                tracks=[Track(index=0, codec_name="aac", codec_type="audio")],
            )
            setattr(m_aac, "probed", True)  # noqa: B010
            exp.metadata = {"truehd.mkv": m_thd, "aac.mkv": m_aac}
            exp.dts_filter = True
            self.assertEqual(exp._get_sorted_files(), ["truehd.mkv"])

            # refresh_metadata ignores paths from another directory
            with mock.patch.object(exp.app.scanner, "add_priority_items") as mock_add:
                exp.refresh_metadata(["/other/dir/truehd.mkv"])
                mock_add.assert_not_called()
        finally:
            DummyApp.scanner.stop()

        # GlobalScanner preserves force=True refreshes when clear_priority=True
        sc = GlobalScanner()
        try:
            sc.running = False
            sc.add_priority_items([("/a.mkv", None)], force=True)
            sc.add_priority_items([("/b.mkv", None)], clear_priority=True, force=False)
            queued = [item[0] for item in sc.priority_queue]
            self.assertIn("/a.mkv", queued)
            self.assertIn("/b.mkv", queued)
        finally:
            sc.stop()

    def test_progress_view_and_batch_progress_guards(self):
        class DummyApp:
            stdscr = _TinyStdscr(24, 80)
            mouse_enabled = False

            def switch_view(self, _v):
                pass

        pv = object.__new__(ProgressView)
        pv.app = DummyApp()
        pv.done = True
        pv.success = False
        pv.cancelled = False
        pv.process = None
        pv.status = "Done"
        pv.back_view = mock.Mock()
        pv.media_file = MediaFile(path="/a.mkv", filename="a.mkv")
        pv.handle_input(curses.ERR)
        self.assertTrue(pv.done)
        pv.cancel()
        self.assertTrue(pv.cancelled)

        bpv = object.__new__(BatchProgressView)
        bpv.total_frames = 100
        bpv.percent = 0
        bpv.frame_status = ""
        bpv.logs_lock = mock.MagicMock()
        bpv.logs = []
        bpv._update_status("frame=150", MediaFile(path="/a.mkv", filename="a.mkv", duration=10.0))
        self.assertEqual(bpv.percent, 99)
        _ = OutputMode.LOCAL


if __name__ == "__main__":
    unittest.main()
