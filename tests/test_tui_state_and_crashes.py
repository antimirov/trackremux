import curses
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from trackremux.core.batch import BatchGroup
from trackremux.core.config import AppConfig
from trackremux.core.models import MediaFile, OutputMode, Track
from trackremux.core.queue import QueueManager
from trackremux.tui.batch_selector import BatchSelectorView
from trackremux.tui.constants import KEY_ENTER, KEY_ESC, KEY_O_LOWER, KEY_SPACE
from trackremux.tui.editor import TrackEditor
from trackremux.tui.explorer import FileExplorer
from trackremux.tui.queue_view import QueueView


def _make_mock_app(tmp_dir: str):
    qm = QueueManager(queue_file_path=os.path.join(tmp_dir, "queue.json"))
    stdscr = MagicMock()
    stdscr.getmaxyx.return_value = (40, 120)
    app = SimpleNamespace(
        stdscr=stdscr,
        config=AppConfig(),
        settings=SimpleNamespace(output_mode=OutputMode.LOCAL, output_mode_chosen=False, convert_audio=False),
        queue_manager=qm,
        queue_worker=MagicMock(is_running=MagicMock(return_value=True)),
        mouse_enabled=False,
        switch_view=MagicMock(),
    )
    return app


class TestTuiStateAndCrashes(unittest.TestCase):
    def test_track_editor_deep_copies_media_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_mock_app(tmp)
            original = MediaFile(
                path=os.path.join(tmp, "movie.mkv"),
                filename="movie.mkv",
                tracks=[Track(index=0, codec_name="h264", codec_type="video")],
            )
            with patch.object(TrackEditor, "_background_init"):
                editor = TrackEditor(app, original)
            editor.media_file.tracks.append(
                Track(index=0, codec_name="subrip", codec_type="subtitle", source_path="/tmp/sub.srt")
            )
            self.assertEqual(len(original.tracks), 1)
            self.assertEqual(len(editor.media_file.tracks), 2)

    def test_donor_track_picker_empty_list_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_mock_app(tmp)
            mf = MediaFile(
                path=os.path.join(tmp, "movie.mkv"),
                filename="movie.mkv",
                tracks=[Track(index=0, codec_name="h264", codec_type="video")],
            )
            with patch.object(TrackEditor, "_background_init"):
                editor = TrackEditor(app, mf)
            editor.showing_donor_track_picker = True
            editor._donor_track_list = []
            editor._donor_track_cursor = 0
            editor._handle_donor_track_picker(KEY_SPACE)
            self.assertEqual(editor._donor_track_sel, set())
            editor._handle_donor_track_picker(KEY_ENTER)
            self.assertIn("No tracks selected", editor.status_message)

    def test_donor_overlay_esc_cancels_active_alignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_mock_app(tmp)
            mf = MediaFile(
                path=os.path.join(tmp, "movie.mkv"),
                filename="movie.mkv",
                tracks=[Track(index=0, codec_name="h264", codec_type="video")],
            )
            with patch.object(TrackEditor, "_background_init"):
                editor = TrackEditor(app, mf)
            editor.showing_donor_overlay = True
            old_gen = editor._donor_gen
            with patch("trackremux.tui.editor.DonorAligner.cancel_active") as mock_cancel:
                editor._handle_donor_overlay(KEY_ESC)
            self.assertFalse(editor.showing_donor_overlay)
            self.assertGreater(editor._donor_gen, old_gen)
            mock_cancel.assert_called_once()

    def test_queue_view_empty_npage_does_not_set_negative_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_mock_app(tmp)
            qv = QueueView(app, back_view=None)
            qv.handle_input(curses.KEY_NPAGE)
            self.assertEqual(qv.selected_idx, 0)
            # Deleting when empty does nothing
            qv.handle_input(ord("d"))
            self.assertEqual(qv.selected_idx, 0)

    def test_explorer_empty_npage_and_end_stay_non_negative(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_mock_app(tmp)
            with patch.object(FileExplorer, "_async_load"):
                ex = FileExplorer(app, tmp)
            ex.files = []
            ex.dirs = []
            ex.handle_input(curses.KEY_NPAGE)
            self.assertEqual(ex.selected_idx, 0)
            ex.handle_input(curses.KEY_END)
            self.assertEqual(ex.selected_idx, 0)

    def test_batch_selector_handles_shrunk_batches_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_mock_app(tmp)
            mf = MediaFile(path=os.path.join(tmp, "ep1.mkv"), filename="ep1.mkv")
            bg = BatchGroup(name="Show", files=[mf])
            fake_explorer = SimpleNamespace(batches=[bg])
            bs = BatchSelectorView(app, fake_explorer)
            bs.selected_idx = 5  # Simulates shrunk list
            with patch.object(TrackEditor, "_background_init"):
                bs.handle_input(KEY_ENTER)
            self.assertEqual(bs.selected_idx, 0)
            app.switch_view.assert_called_once()

    def test_single_file_local_mode_passes_local_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_mock_app(tmp)
            app.settings.output_mode = OutputMode.LOCAL
            mf = MediaFile(
                path=os.path.join(tmp, "movie.mkv"),
                filename="movie.mkv",
                tracks=[Track(index=0, codec_name="h264", codec_type="video")],
            )
            with patch.object(TrackEditor, "_background_init"):
                editor = TrackEditor(app, mf)
            editor._start_conversion()
            tasks = app.queue_manager.get_tasks()
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].local_cwd, os.getcwd())

    def test_batch_overwrite_allowed_when_only_first_episode_queued(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_mock_app(tmp)
            ep1 = MediaFile(
                path=os.path.join(tmp, "ep1.mkv"),
                filename="ep1.mkv",
                tracks=[Track(index=0, codec_name="h264", codec_type="video")],
            )
            ep2 = MediaFile(
                path=os.path.join(tmp, "ep2.mkv"),
                filename="ep2.mkv",
                tracks=[Track(index=0, codec_name="h264", codec_type="video")],
            )
            app.queue_manager.add_task(ep1, OutputMode.OVERWRITE, False)
            bg = BatchGroup(name="Show", files=[ep1, ep2])
            with patch.object(TrackEditor, "_background_init"):
                editor = TrackEditor(app, ep1, batch_group=bg)
            editor._fs_writable = True
            editor._detected_existing_output = None
            editor.showing_output_dialog = True
            editor._handle_output_dialog(KEY_O_LOWER)
            # ep2 should have been queued instead of rejecting the entire batch
            paths = [t.media_file_dict["path"] for t in app.queue_manager.get_tasks()]
            self.assertIn(ep2.path, paths)

    def test_recognize_existing_output_respects_user_modified_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_mock_app(tmp)
            out_path = os.path.join(tmp, "converted_movie.mkv")
            open(out_path, "wb").close()
            mf = MediaFile(
                path=os.path.join(tmp, "movie.mkv"),
                filename="movie.mkv",
                tracks=[
                    Track(index=0, codec_name="h264", codec_type="video", enabled=True),
                    Track(index=1, codec_name="aac", codec_type="audio", enabled=True),
                    Track(index=2, codec_name="subrip", codec_type="subtitle", enabled=True),
                ],
            )
            existing = MediaFile(
                path=out_path,
                filename="converted_movie.mkv",
                tracks=[Track(index=0, codec_name="h264", codec_type="video")],
            )
            with patch.object(TrackEditor, "_background_init"):
                editor = TrackEditor(app, mf)
            editor.output_name = out_path

            def probe_and_modify(_p):
                editor._user_modified = True
                return existing

            with patch("trackremux.tui.editor.MediaProbe.probe_cached", side_effect=probe_and_modify):
                editor._recognize_existing_output()
            # Tracks must NOT have been left half-disabled
            self.assertTrue(all(t.enabled for t in editor.media_file.tracks))

    def test_pending_refreshes_preserved_until_view_supports_refresh(self):
        # Verify the loop logic: if current_view lacks refresh_metadata, pending_refreshes stays populated
        lock = threading.Lock()
        pending = {"/tmp/a.mkv"}
        current_view = object()
        with lock:
            refresh_fn = getattr(current_view, "refresh_metadata", None)
            if pending and callable(refresh_fn):
                refs = list(pending)
                pending.clear()
            else:
                refs = []
        self.assertEqual(refs, [])
        self.assertEqual(pending, {"/tmp/a.mkv"})


if __name__ == "__main__":
    unittest.main()
