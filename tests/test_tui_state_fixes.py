"""Tests for #57 (TUI safety/UX) and #60 (docs/dead code) fixes."""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from trackremux import __main__ as entrypoint
from trackremux.tui import state as tui_state
from trackremux.tui.explorer import FileExplorer
from trackremux.tui.queue_view import QueueView


class FakeStdscr:
    def getmaxyx(self):
        return (24, 80)

    def erase(self):
        pass

    def refresh(self):
        pass


class UiStateTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_state_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_ui_state_roundtrip_and_merge(self):
        path = os.path.join(self.tmpdir, "ui_state.json")
        self.assertEqual(tui_state.load_ui_state(path), {})
        tui_state.save_ui_state({"sort_mode": "size", "sort_reverse": True}, path)
        tui_state.save_ui_state({"dts_filter": True}, path)
        self.assertEqual(
            tui_state.load_ui_state(path),
            {"sort_mode": "size", "sort_reverse": True, "dts_filter": True},
        )

    def test_ui_state_corrupt_file_is_ignored(self):
        path = os.path.join(self.tmpdir, "ui_state.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertEqual(tui_state.load_ui_state(path), {})

    def test_relative_xdg_state_home_is_ignored(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "relative/path"}):
            self.assertTrue(os.path.isabs(tui_state.state_dir()))
            self.assertNotIn("relative", tui_state.state_dir())

    def test_crash_log_unique_and_not_in_cwd(self):
        first = tui_state.write_crash_log("boom", directory=self.tmpdir)
        second = tui_state.write_crash_log("boom again", directory=self.tmpdir)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        assert first is not None  # narrow for type checkers
        self.assertNotEqual(first, second)
        with open(first, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "boom")

    def test_normalize_key_enter_variants_and_unicode(self):
        self.assertEqual(tui_state.normalize_key("\n"), 10)
        self.assertEqual(tui_state.normalize_key("\r"), 10)
        self.assertEqual(tui_state.normalize_key(13), 10)
        self.assertEqual(tui_state.normalize_key(343), 10)  # curses.KEY_ENTER
        self.assertEqual(tui_state.normalize_key("ф"), ord("ф"))
        self.assertEqual(tui_state.normalize_key(259), 259)  # KEY_UP untouched
        self.assertEqual(tui_state.normalize_key(-1), -1)


class ExitCodeTests(unittest.TestCase):
    def test_main_propagates_tui_exit_code(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                mock.patch.object(entrypoint, "is_interactive_terminal", return_value=True),
                mock.patch.object(entrypoint, "start_tui", return_value=130),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    entrypoint.main([tmpdir])
            self.assertEqual(ctx.exception.code, 130)

    def test_single_file_open_failure_returns_1(self):
        from trackremux.tui import app as app_module

        app = object.__new__(app_module.TrackRemuxApp)
        app.stdscr = FakeStdscr()
        app.start_path = "/nonexistent/movie.mkv"
        app.single_file = True
        app.current_view = None
        app.mouse_enabled = False
        app.queue_manager = mock.Mock(get_tasks=lambda status=None: [])
        app.queue_worker = mock.Mock(is_running=lambda: False, current_task=None)
        app.scanner = mock.Mock()
        with (
            mock.patch.object(app_module.curses, "mousemask"),
            mock.patch.object(app_module.curses, "curs_set"),
            mock.patch.object(
                app_module, "TrackEditor", side_effect=RuntimeError("bad file")
            ),
            mock.patch.object(app_module.MediaPreview, "stop"),
            mock.patch("trackremux.core.cache.get_probe_cache", return_value=mock.Mock()),
        ):
            self.assertEqual(app.run(), 1)


class QueueConfirmTests(unittest.TestCase):
    def _make_view(self, tasks):
        app = SimpleNamespace(
            stdscr=FakeStdscr(),
            queue_manager=mock.Mock(),
            queue_worker=mock.Mock(is_running=lambda: True),
        )
        app.queue_manager.get_tasks.return_value = tasks
        app.queue_manager.reload_if_changed.return_value = False
        view = object.__new__(QueueView)
        view.app = app
        view.back_view = None
        view.qm = app.queue_manager
        view.worker = app.queue_worker
        view.tasks = tasks
        view.selected_idx = 0
        view.scroll_idx = 0
        view.status_message = ""
        view._pending_confirm = None
        return view

    @staticmethod
    def _task(task_id, status):
        return SimpleNamespace(
            id=task_id, status=status, media_file_dict={"path": f"/m/{task_id}.mkv"}
        )

    def test_delete_requires_confirmation(self):
        view = self._make_view([self._task("a", "pending")])
        view.handle_input(ord("d"))
        view.qm.remove_task.assert_not_called()
        view.handle_input(ord("n"))  # cancel
        view.qm.remove_task.assert_not_called()
        view.handle_input(ord("d"))
        view.handle_input(ord("y"))  # confirm
        view.qm.remove_task.assert_called_once_with("a")

    def test_clear_requires_confirmation_and_counts(self):
        view = self._make_view(
            [self._task("a", "completed"), self._task("b", "failed"),
             self._task("c", "pending")]
        )
        view.handle_input(ord("c"))
        view.qm.clear_completed.assert_not_called()
        self.assertIn("2", view._pending_confirm[2])
        view.handle_input(27)  # ESC cancels
        view.qm.clear_completed.assert_not_called()
        view.handle_input(ord("c"))
        view.handle_input(10)  # Enter confirms
        view.qm.clear_completed.assert_called_once_with()

    def test_space_is_honest_stop_not_pause(self):
        view = self._make_view([])
        view.handle_input(ord(" "))
        view.worker.stop.assert_called_once_with()
        self.assertIn("restart from 0%", view.status_message)


class ExplorerStateSearchRescanTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="trackremux_explorer_")
        self.state_home = os.path.join(self.tmpdir, "state")
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.state_home})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_explorer(self):
        app = SimpleNamespace(
            stdscr=FakeStdscr(),
            mouse_enabled=False,
            scanner=mock.Mock(),
            donor_cache=None,
            queue_manager=mock.Mock(get_tasks=lambda: []),
        )
        with mock.patch("threading.Thread"):
            exp = FileExplorer(app, self.tmpdir)
        exp.loading = False
        return exp

    def test_sort_and_filter_persist_across_sessions(self):
        exp = self._make_explorer()
        exp.handle_input(ord("s"))  # sort by size
        exp.handle_input(ord("d"))  # HD filter on
        exp2 = self._make_explorer()
        self.assertEqual(exp2.sort_mode, "size")
        self.assertTrue(exp2.sort_reverse)
        self.assertTrue(exp2.dts_filter)

    def test_cyrillic_search_input_and_matching(self):
        exp = self._make_explorer()
        exp.dirs = []
        exp.files = ["Фильм (2020).mkv", "Movie (2020).mkv"]
        exp.handle_input(ord("/"))
        for ch in "ФИЛЬМ":  # uppercase query, mixed-case filename
            exp.handle_input(ord(ch))
        self.assertEqual(exp.search_query, "ФИЛЬМ")
        self.assertEqual(exp._get_filtered_items(), ["Фильм (2020).mkv"])

    def test_rescan_listing_adds_new_and_drops_vanished(self):
        exp = self._make_explorer()
        exp.dirs = []
        exp.files = ["old.mkv", "gone.mkv"]
        exp.metadata = {
            "old.mkv": SimpleNamespace(probed=True, size_bytes=1, tracks=[]),
            "gone.mkv": SimpleNamespace(probed=True, size_bytes=1, tracks=[]),
        }
        exp._apply_directory_listing(
            ["NewDir"], ["old.mkv", "new.mkv"], {"new.mkv": (123, 456)}
        )
        self.assertEqual(exp.dirs, ["NewDir"])
        self.assertEqual(exp.files, ["old.mkv", "new.mkv"])
        self.assertNotIn("gone.mkv", exp.metadata)
        self.assertFalse(exp.metadata["new.mkv"].probed)
        self.assertFalse(exp.metadata["old.mkv"].probed)  # forced re-probe


if __name__ == "__main__":
    unittest.main()
