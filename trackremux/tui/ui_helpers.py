"""Shared curses drawing and layout bounds helpers."""

import curses
from typing import Tuple


def safe_addstr(stdscr, y: int, x: int, text: str, attr: int = 0) -> None:
    """
    Write text safely within terminal bounds, clipping to width and avoiding
    writing into the bottom-right corner cell (which raises curses.error).
    """
    try:
        height, width = stdscr.getmaxyx()
    except Exception:
        return

    if y < 0 or y >= height or x >= width:
        return

    if x < 0:
        text = text[-x:]
        x = 0

    max_len = (width - x - 1) if y == height - 1 else (width - x)
    if max_len <= 0:
        return

    try:
        stdscr.addstr(y, x, text[:max_len], attr)
    except UnicodeEncodeError:
        try:
            safe_text = text[:max_len].encode("utf-8", errors="replace").decode("utf-8")
            stdscr.addstr(y, x, safe_text, attr)
        except (curses.error, UnicodeEncodeError):
            pass
    except curses.error:
        pass


def clamp_modal(
    height: int,
    width: int,
    desired_w: int,
    desired_h: int,
    min_w: int = 20,
    min_h: int = 5,
) -> Tuple[int, int, int, int]:
    """Return clamped (mw, mh, my, mx) guaranteed to fit inside the terminal."""
    mw = min(desired_w, max(1, width - 2))
    if width >= min_w + 2:
        mw = max(min_w, mw)
    mh = min(desired_h, max(1, height - 2))
    if height >= min_h + 2:
        mh = max(min_h, mh)
    my = max(0, (height - mh) // 2)
    mx = max(0, (width - mw) // 2)
    return mw, mh, my, mx
