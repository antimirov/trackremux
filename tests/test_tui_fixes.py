import curses
import os
import shutil
import tempfile
import unicodedata
import unittest
from unittest import mock

from trackremux.core.config import AppConfig
from trackremux.core.library import find_converted_output, find_converted_outputs
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.probe import MediaProbe
from trackremux.core.scanner import GlobalScanner
from trackremux.tui.batch_progress import BatchProgressView
from trackremux.tui.constants import KEY_ENTER, KEY_O_LOWER
from trackremux.tui.editor import TrackEditor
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

    def attron(self, _attr):
        pass

    def attroff(self, _attr):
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

    def test_explorer_and_editor_avoid_blocking_main_thread_io(self):
        class DummyApp:
            stdscr = _TinyStdscr(30, 120)
            mouse_enabled = False
            config = AppConfig()
            queue_manager = mock.Mock(has_pending_task=lambda _p: False, get_tasks=lambda: [])
            queue_worker = mock.Mock(is_running=lambda: False, current_task=None, percent=0)
            switched = []

            class settings:
                convert_audio = False
                output_mode = OutputMode.REMOTE
                output_mode_chosen = False
                profile_hint_dismissed = False

            def switch_view(self, view):
                self.switched.append(view)

        app = DummyApp()
        with mock.patch("threading.Thread"):
            exp = FileExplorer(app, self.tmpdir)
        exp.loading = False
        exp.dirs = ["SubDir"]
        exp.files = ["Movie.mkv"]
        exp.selected_idx = 0

        with (
            mock.patch("threading.Thread"),
            mock.patch("os.path.isdir", side_effect=AssertionError("must not stat")),
        ):
            exp.handle_input(KEY_ENTER)
        self.assertIsInstance(app.switched[-1], FileExplorer)

        media = MediaFile(
            path=os.path.join(self.tmpdir, "Event Horizon (1997).mkv"),
            filename="Event Horizon (1997).mkv",
            duration=100.0,
            tracks=[Track(index=0, codec_name="hevc", codec_type="video", enabled=True)],
        )
        with (
            mock.patch("threading.Thread"),
            mock.patch.object(MediaProbe, "ensure_verified", side_effect=AssertionError("blocking verify")),
            mock.patch("os.path.exists", side_effect=AssertionError("blocking exists")),
            mock.patch("os.access", side_effect=AssertionError("blocking access")),
            mock.patch("curses.color_pair", return_value=0),
        ):
            ed = TrackEditor(app, media)
            ed.draw()
            ed.showing_output_dialog = True
            ed.draw()
            ed._handle_output_dialog(KEY_O_LOWER)

        self.assertEqual(app.settings.output_mode, OutputMode.OVERWRITE)

        # Verify background init runs verification, writability, and existing-output detection
        out_path = os.path.join(self.tmpdir, "converted_Event Horizon (1997).mkv")
        with open(out_path, "wb") as fh:
            fh.write(b"x")
        refreshed_media = MediaFile(
            path=media.path,
            filename=media.filename,
            duration=100.0,
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video", enabled=True),
                Track(index=1, codec_name="ac3", codec_type="audio", language="eng", enabled=True),
            ],
        )
        with mock.patch("threading.Thread"):
            ed2 = TrackEditor(app, media)
        with (
            mock.patch.object(MediaProbe, "ensure_verified", return_value=refreshed_media),
            mock.patch.object(ed2, "_scan_external_tracks"),
            mock.patch.object(ed2, "_recognize_existing_output"),
        ):
            ed2._background_init()
        self.assertEqual(ed2._detected_existing_output, out_path)
        self.assertEqual(ed2.output_name, out_path)
        self.assertEqual(len(ed2.media_file.tracks), 2)
        self.assertTrue(ed2._fs_writable)

    def test_external_dir_pruning(self):
        base = "event horizon (1997)"
        self.assertTrue(TrackEditor._is_relevant_external_dir("Subs", base))
        self.assertTrue(TrackEditor._is_relevant_external_dir("Russian Audio", base))
        self.assertTrue(TrackEditor._is_relevant_external_dir("Event Horizon (1997) Extras", base))
        self.assertFalse(TrackEditor._is_relevant_external_dir("Dirty Harry", base))
        self.assertFalse(TrackEditor._is_relevant_external_dir(".trackremux_staging", base))
        self.assertFalse(TrackEditor._is_relevant_external_dir("converted_Movies", base))

    def test_volume_key_and_explorer_snapshot_and_loading_banner(self):
        from trackremux.core.cache import ProbeCache
        from trackremux.tui.app import TrackRemuxApp, _volume_key

        self.assertEqual(_volume_key("/Volumes/Media/Movies/a.mkv"), "/Volumes/Media")
        self.assertEqual(_volume_key("/Volumes/Backup/b.mkv"), "/Volumes/Backup")
        self.assertEqual(_volume_key("/Users/alice/Movies/c.mkv"), "/Users")

        fake_app = object.__new__(TrackRemuxApp)
        active = mock.Mock(media_file_dict={"path": "/Volumes/Media/Movies/hero.mkv", "filename": "hero.mkv"})
        fake_app.queue_worker = mock.Mock(current_task=active, percent=42)
        self.assertTrue(fake_app._should_pause_background_scan("/Volumes/Media/TV/ep.mkv"))
        self.assertFalse(fake_app._should_pause_background_scan("/Volumes/Backup/ep.mkv"))
        self.assertFalse(fake_app._should_pause_background_scan("/Users/alice/ep.mkv"))

        # Snapshot preserved when live scan fails, and loading screen renders queue status
        lines: list[str] = []

        class RecordingScr(_TinyStdscr):
            def addstr(self, _y, _x, text, _attr=0):
                lines.append(text)

        cache = ProbeCache(db_path=os.path.join(self.tmpdir, "cache.db"))
        try:
            cache.put_dir_snapshot(
                self.tmpdir,
                dirs=["Extras"],
                files=["CachedFilm.mkv"],
                file_stats={"CachedFilm.mkv": (500, 100)},
                local_converted=set(),
            )

            class DummyApp:
                stdscr = RecordingScr(24, 100)
                mouse_enabled = False
                scanner = None
                donor_cache = None
                queue_manager = mock.Mock(get_tasks=lambda: [])
                queue_worker = mock.Mock(current_task=active, percent=42)

            with (
                mock.patch("threading.Thread"),
                mock.patch("curses.color_pair", return_value=0),
                mock.patch("trackremux.tui.explorer.get_probe_cache", return_value=cache),
            ):
                exp = FileExplorer(DummyApp(), self.tmpdir)
                exp.load_start_time = 0.0  # bypass 200ms debounce
                exp.load_status = "Scanning directory... (1 dirs, 2 videos)"
                exp.draw()
                rendered_loading = "\n".join(lines)
                self.assertIn("Scanning directory... (1 dirs, 2 videos)", rendered_loading)
                self.assertIn("Queue busy: hero.mkv (42%)", rendered_loading)

                with mock.patch.object(exp, "_scan_directory", return_value=([], [], {}, set(), False)):
                    exp._async_load()
                self.assertTrue(exp.initial_load_done.is_set())
                self.assertFalse(exp.loading)
                self.assertFalse(exp.syncing)
                self.assertEqual(exp.dirs, ["Extras"])
                self.assertEqual(exp.files, ["CachedFilm.mkv"])
        finally:
            cache.close()

    def test_queue_view_before_after_summary_progress_bar_and_reorder(self):
        from trackremux.core.queue import QueueManager
        from trackremux.tui.queue_view import QueueView

        qpath = os.path.join(self.tmpdir, "queue.json")
        qm = QueueManager(queue_file_path=qpath)
        m1 = MediaFile(
            path=os.path.join(self.tmpdir, "IronMan.mkv"),
            filename="IronMan.mkv",
            size_bytes=10 * 1024**3,
            duration=3600.0,
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video", enabled=True),
                Track(index=1, codec_name="dts", codec_type="audio", language="eng", bit_rate=1_536_000, enabled=True),
                Track(index=2, codec_name="ac3", codec_type="audio", language="rus", bit_rate=448_000, enabled=False),
                Track(index=3, codec_name="subrip", codec_type="subtitle", language="eng", enabled=True),
                Track(index=4, codec_name="subrip", codec_type="subtitle", language="rus", enabled=False),
            ],
        )
        m2 = MediaFile(
            path=os.path.join(self.tmpdir, "Dune.mkv"),
            filename="Dune.mkv",
            size_bytes=8 * 1024**3,
            duration=3600.0,
            tracks=[
                Track(index=0, codec_name="hevc", codec_type="video", enabled=True),
                Track(index=1, codec_name="ac3", codec_type="audio", language="eng", enabled=True),
            ],
        )
        t1 = qm.add_task(m1, OutputMode.OVERWRITE, True)
        t2 = qm.add_task(m2, OutputMode.LOCAL, True)  # no HD audio -> COPY, not AC3
        qm.update_task_status(t1.id, "failed", "disk offline")

        # A third, distinct file: re-adding m2 while t2 is pending is now
        # deduplicated by add_task (#48) and would return t2.
        import copy

        m3 = copy.deepcopy(m2)
        m3.path = os.path.join(self.tmpdir, "Dune2.mkv")
        m3.filename = "Dune2.mkv"
        t3 = qm.add_task(m3, OutputMode.REMOTE, False)
        drawn: list[tuple[int, int, str]] = []

        class RecordingScr(_TinyStdscr):
            def addstr(self, _y, _x, text, _attr=0):
                drawn.append((_y, _x, text))

        class DummyApp:
            stdscr = RecordingScr(24, 130)
            queue_manager = qm
            queue_worker = mock.Mock(is_running=lambda: True, current_task=t2, percent=25)

        with mock.patch("curses.color_pair", return_value=0):
            qv = QueueView(DummyApp(), back_view=None)
            qv.draw()

        # Worker label must not be overwritten by progress bar
        worker_rows = [(x, txt) for y, x, txt in drawn if y == 2]
        self.assertIn("PROCESSING", worker_rows[0][1])
        self.assertGreater(worker_rows[1][0], worker_rows[0][0] + len(worker_rows[0][1]))

        joined = "\n".join(txt for _, _, txt in drawn)
        self.assertIn("[FAILED   ]", joined)
        self.assertIn("[OVR|AC3 ]", joined)
        self.assertIn("[LOC|COPY]", joined)
        self.assertIn("a:2→1", joined)
        self.assertIn("s:2→1", joined)
        self.assertIn("Error: disk offline", joined)

        # Shift+Down on failed task shows hint; Shift+Up on pending t3 swaps it above t2
        qv.selected_idx = 0
        qv.handle_input(curses.KEY_SF)
        self.assertIn("pending", qv.status_message.lower())

        qv.selected_idx = 2  # t3
        qv.handle_input(curses.KEY_SR)
        self.assertEqual([t.id for t in qm.get_tasks()], [t1.id, t3.id, t2.id])
        self.assertEqual(qv.selected_idx, 1)


if __name__ == "__main__":
    unittest.main()
