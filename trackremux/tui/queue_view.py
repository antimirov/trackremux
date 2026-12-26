import curses
import os

from ..core.library import format_remux_summary_parts, summarize_remux_plan
from ..core.queue import QueuedTask
from .constants import KEY_ESC, KEY_H_LOWER, KEY_H_UPPER, KEY_HELP, KEY_Q_LOWER, KEY_Q_UPPER
from .help import HelpView
from .ui_helpers import safe_addstr


class QueueView:
    def __init__(self, app, back_view):
        self.app = app
        self.back_view = back_view
        self.qm = self.app.queue_manager
        self.worker = self.app.queue_worker
        self.tasks = []
        self.selected_idx = 0
        self.scroll_idx = 0
        self.status_message = ""
        self._refresh_tasks()

    def _refresh_tasks(self, force: bool = False):
        # Reload from disk only when queue.json changed (avoids 200ms polling I/O)
        if force:
            self.qm.load()
        else:
            self.qm.reload_if_changed()
        self.tasks = self.qm.get_tasks()
        if not self.tasks:
            self.selected_idx = 0
            self.scroll_idx = 0
        else:
            if self.selected_idx < 0:
                self.selected_idx = 0
            elif self.selected_idx >= len(self.tasks):
                self.selected_idx = len(self.tasks) - 1
            if self.scroll_idx < 0:
                self.scroll_idx = 0
            elif self.scroll_idx >= len(self.tasks):
                self.scroll_idx = max(0, len(self.tasks) - 1)

    def _format_row_parts(self, task, *, include_size: bool) -> dict[str, str]:
        try:
            media_file = task.get_media_file()
            summary = summarize_remux_plan(
                media_file,
                convert_audio=task.convert_audio,
                output_mode=task.output_mode,
            )
            return format_remux_summary_parts(summary, include_size=include_size)
        except Exception:
            return {"tag": "", "v": "", "a": "", "langs": "", "s": "", "size": ""}

    def draw(self):
        self.app.stdscr.erase()
        height, width = self.app.stdscr.getmaxyx()
        self._refresh_tasks()

        # Header
        self.app.stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        safe_addstr(self.app.stdscr, 0, 0, " " * width)
        safe_addstr(self.app.stdscr, 0, 1, "[Q/ESC] BACK", curses.color_pair(5))

        title = " Task Queue "
        if width > len(title) + 20:
            safe_addstr(self.app.stdscr, 0, (width - len(title)) // 2, title)
        self.app.stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        # Worker Status (place progress bar dynamically after status text so it never clips)
        if not self.worker.is_running():
            worker_status = "PAUSED"
        elif self.worker.current_task:
            worker_status = "PROCESSING"
        else:
            worker_status = "IDLE"
        worker_label = f" Queue Worker: {worker_status} "
        safe_addstr(self.app.stdscr, 2, 1, worker_label, curses.A_BOLD)

        if self.worker.is_running() and self.worker.current_task:
            pct = self.worker.percent
            bar_x = 1 + len(worker_label) + 1
            bar_width = min(40, width - bar_x - 9)
            if bar_width > 10 and width > bar_x + 20:
                filled = int(bar_width * pct / 100)
                bar = "[" + "=" * filled + " " * (bar_width - filled) + "]"
                safe_addstr(self.app.stdscr, 2, bar_x, f" {bar} {pct}% ", curses.color_pair(3))

        # Status / error row (y = 3) for the selected task or reorder feedback
        selected_err = (
            self.tasks[self.selected_idx].error_message
            if self.tasks and 0 <= self.selected_idx < len(self.tasks)
            else None
        )
        if selected_err:
            err_msg = f" Error: {selected_err} "
            if len(err_msg) > width - 2:
                err_msg = err_msg[: max(1, width - 5)] + "..."
            safe_addstr(self.app.stdscr, 3, 1, err_msg, curses.color_pair(4))
        elif self.status_message:
            msg = self.status_message[: max(1, width - 2)]
            safe_addstr(self.app.stdscr, 3, 1, msg, curses.color_pair(3))

        # List
        list_height = max(1, height - 6)
        if not self.tasks:
            safe_addstr(self.app.stdscr, 4, 2, "Queue is empty.", curses.A_DIM)
        else:
            include_size = width >= 115
            compact_status = width < 80
            visible_rows: list[tuple[int, QueuedTask, dict[str, str]]] = []
            for i in range(list_height):
                idx = self.scroll_idx + i
                if idx >= len(self.tasks):
                    break
                task = self.tasks[idx]
                visible_rows.append((idx, task, self._format_row_parts(task, include_size=include_size)))

            # Compute column widths across visible rows so stats stay vertically aligned
            w_tag = max((len(p["tag"]) for _, _, p in visible_rows), default=0)
            w_v = max((len(p["v"]) for _, _, p in visible_rows), default=0)
            w_a = max((len(p["a"]) for _, _, p in visible_rows), default=0)
            w_langs = max((len(p["langs"]) for _, _, p in visible_rows), default=0)
            w_s = max((len(p["s"]) for _, _, p in visible_rows), default=0)
            w_size = max((len(p["size"]) for _, _, p in visible_rows), default=0) if include_size else 0

            my_pid = os.getpid()
            for row_offset, (idx, task, parts) in enumerate(visible_rows):
                y = 4 + row_offset
                if y >= height - 1:
                    break

                fname = os.path.basename(task.media_file_dict.get("path", "Unknown"))
                status = task.status.upper()

                owner_str = ""
                if task.owner_pid and task.owner_pid != my_pid:
                    owner_str = f" [PID:{task.owner_pid}]"

                if parts["tag"]:
                    segments = [
                        parts["tag"].ljust(w_tag),
                        parts["v"].ljust(w_v),
                        parts["a"].ljust(w_a),
                        parts["langs"].ljust(w_langs),
                        parts["s"].ljust(w_s),
                    ]
                    if w_size:
                        segments.append(parts["size"].rjust(w_size))
                    stats = " ".join(segments)
                else:
                    stats = ""

                prefix = " > " if idx == self.selected_idx else "   "
                attr = curses.A_NORMAL
                if idx == self.selected_idx:
                    attr |= curses.A_REVERSE

                if status == "FAILED":
                    color = curses.color_pair(4)
                elif status == "COMPLETED":
                    color = curses.color_pair(2)
                elif status == "RUNNING":
                    color = curses.color_pair(3)
                else:
                    color = curses.color_pair(1)

                status_badge = f"[{status[:4]}]" if compact_status else f"[{status:<9}]"
                stats_len = len(stats)
                lead = f"{prefix}{status_badge} "
                max_fname_len = width - len(lead) - len(owner_str) - stats_len - 2
                if max_fname_len > 5 and len(fname) > max_fname_len:
                    fname = fname[: max_fname_len - 3] + "..."

                line = f"{lead}{fname}{owner_str}"
                padding = " " * max(1, width - len(line) - stats_len - 1)
                line = f"{line}{padding}{stats} "

                safe_addstr(self.app.stdscr, y, 0, line[:width].ljust(width), attr | color)

        # Footer
        footer = (
            " [Shift+↑/↓] Move | [SPACE] Pause/Resume | [D] Delete | [C] Clear | [?] Help | [Q/ESC] Back "
        )
        if width < len(footer):
            footer = " [S+↑/↓] Move | [SPC] Pause | [D] Del | [C] Clear | [?] | [Q] Back "
        safe_addstr(
            self.app.stdscr,
            height - 1,
            0,
            footer.center(max(1, width - 1)),
            curses.color_pair(3),
        )
        self.app.stdscr.refresh()

    def _move_selected(self, direction: str) -> None:
        if not self.tasks or not (0 <= self.selected_idx < len(self.tasks)):
            return
        task = self.tasks[self.selected_idx]
        if task.status != "pending":
            self.status_message = " Only pending tasks can be reordered. "
            return
        moved = self.qm.move_task(task.id, direction)
        self._refresh_tasks(force=True)
        for new_idx, t in enumerate(self.tasks):
            if t.id == task.id:
                self.selected_idx = new_idx
                break
        list_height = max(1, self.app.stdscr.getmaxyx()[0] - 6)
        if self.selected_idx < self.scroll_idx:
            self.scroll_idx = self.selected_idx
        elif self.selected_idx >= self.scroll_idx + list_height:
            self.scroll_idx = self.selected_idx - list_height + 1
        self.status_message = "" if moved else " Already at pending queue boundary. "

    def handle_input(self, key):
        if key in (KEY_Q_LOWER, KEY_Q_UPPER, KEY_ESC):
            self.app.switch_view(self.back_view)
        elif key in (KEY_HELP, KEY_H_LOWER, KEY_H_UPPER):
            self.app.switch_view(HelpView(self.app, "QueueView", back_view=self))
        elif key == curses.KEY_UP:
            self.status_message = ""
            if self.selected_idx > 0:
                self.selected_idx -= 1
                if self.selected_idx < self.scroll_idx:
                    self.scroll_idx = self.selected_idx
        elif key == curses.KEY_DOWN:
            self.status_message = ""
            if self.selected_idx < len(self.tasks) - 1:
                self.selected_idx += 1
                list_height = max(1, self.app.stdscr.getmaxyx()[0] - 6)
                if self.selected_idx >= self.scroll_idx + list_height:
                    self.scroll_idx += 1
        elif key == curses.KEY_SR:  # Shift+Up
            self._move_selected("up")
        elif key == curses.KEY_SF:  # Shift+Down
            self._move_selected("down")
        elif key == curses.KEY_PPAGE:
            self.status_message = ""
            list_height = max(1, self.app.stdscr.getmaxyx()[0] - 6)
            self.selected_idx = max(0, self.selected_idx - list_height)
            self.scroll_idx = max(0, self.scroll_idx - list_height)
        elif key == curses.KEY_NPAGE:
            self.status_message = ""
            if not self.tasks:
                self.selected_idx = 0
                self.scroll_idx = 0
            else:
                list_height = max(1, self.app.stdscr.getmaxyx()[0] - 6)
                self.selected_idx = max(0, min(len(self.tasks) - 1, self.selected_idx + list_height))
                self.scroll_idx = min(max(0, len(self.tasks) - list_height), self.scroll_idx + list_height)
        elif key == ord(' '):
            self.status_message = ""
            if self.worker.is_running():
                self.worker.stop()
            else:
                self.worker.start()
        elif key in (ord('d'), ord('D')):
            self.status_message = ""
            if 0 <= self.selected_idx < len(self.tasks):
                task = self.tasks[self.selected_idx]
                if task.status != "running":
                    self.qm.remove_task(task.id)
                    self._refresh_tasks(force=True)
        elif key in (ord('c'), ord('C')):
            self.status_message = ""
            self.qm.clear_completed()
            self._refresh_tasks(force=True)
            self.selected_idx = 0
            self.scroll_idx = 0
