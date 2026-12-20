"""Persistent TUI state (sort/filter) and crash-log location.

UI state lives in ``$XDG_STATE_HOME/trackremux/ui_state.json`` (falling back
to ``~/.local/state/trackremux/``), deliberately separate from the user-edited
``config.toml`` so toggling a sort order never rewrites user configuration.
Crash logs go to the same state directory with unique names instead of
overwriting ``trackremux_error.log`` in the current working directory.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Any, Optional

# curses.KEY_ENTER on ncurses; terminals also send CR (13) or LF (10).
_KEY_ENTER_VARIANTS = {13, 343}
_KEY_ENTER = 10


def state_dir() -> str:
    """Return the per-user state directory for trackremux."""
    xdg = os.environ.get("XDG_STATE_HOME", "")
    # Per the XDG spec, relative paths must be ignored.
    base = xdg if os.path.isabs(xdg) else os.path.expanduser("~/.local/state")
    return os.path.join(base, "trackremux")


def ui_state_path() -> str:
    return os.path.join(state_dir(), "ui_state.json")


def load_ui_state(path: Optional[str] = None) -> dict[str, Any]:
    """Load persisted UI state; any problem means 'no saved state'."""
    target = path or ui_state_path()
    try:
        with open(target, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_ui_state(updates: dict[str, Any], path: Optional[str] = None) -> None:
    """Merge *updates* into the persisted UI state, atomically. Best-effort."""
    target = path or ui_state_path()
    state = load_ui_state(target)
    state.update(updates)
    parent = os.path.dirname(os.path.abspath(target))
    temp_path = ""
    try:
        os.makedirs(parent, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=".ui_state_",
            suffix=".tmp",
            delete=False,
        ) as fh:
            temp_path = fh.name
            json.dump(state, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, target)
        temp_path = ""
    except OSError:
        pass  # Persisting UI state must never break the TUI.
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def write_crash_log(text: str, directory: Optional[str] = None) -> Optional[str]:
    """Write *text* to a uniquely named crash log in the state dir.

    Returns the log path, or None if it could not be written. Never
    overwrites an existing file (including anything in the CWD).
    """
    target_dir = directory or state_dir()
    try:
        os.makedirs(target_dir, exist_ok=True)
    except OSError:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for attempt in range(100):
        suffix = "" if attempt == 0 else f"-{attempt}"
        path = os.path.join(
            target_dir, f"trackremux-crash-{stamp}-{os.getpid()}{suffix}.log"
        )
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        except OSError:
            return None
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            return None
        return path
    return None


def normalize_key(key: Any) -> int:
    """Normalize a ``get_wch()`` result to the int codes views expect.

    ``get_wch()`` returns a one-character ``str`` for printable input
    (including non-ASCII such as Cyrillic) and an ``int`` for special keys.
    Enter arrives as LF (10), CR (13), or ``curses.KEY_ENTER`` (343)
    depending on the terminal; views only check for LF.
    """
    if isinstance(key, str):
        if len(key) == 1:
            code = ord(key)
            return _KEY_ENTER if code in _KEY_ENTER_VARIANTS else code
        return -1
    if isinstance(key, int) and key in _KEY_ENTER_VARIANTS:
        return _KEY_ENTER
    return key if isinstance(key, int) else -1
