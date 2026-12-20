"""
Command history management.

Records ffmpeg commands to $XDG_DATA_HOME/trackremux/history.log
(falls back to ~/.local/share/trackremux/history.log).
"""

import datetime
import os
import shlex
import subprocess


def _history_dir() -> str:
    xdg = os.environ.get("XDG_DATA_HOME", os.path.join(os.path.expanduser("~"), ".local", "share"))
    d = os.path.join(xdg, "trackremux")
    os.makedirs(d, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


MAX_HISTORY_BYTES = 1024 * 1024  # Rotate history.log after 1 MB


def save_command(cmd: list, source_file: str, output_file: str) -> None:
    """Append a command entry to the history log (with 1 MB rotation)."""
    try:
        log_path = os.path.join(_history_dir(), "history.log")
        if os.path.exists(log_path) and os.path.getsize(log_path) >= MAX_HISTORY_BYTES:
            os.replace(log_path, log_path + ".1")
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cmd_str = shlex.join(str(part) for part in cmd)
        entry = f"[{timestamp}] {source_file} → {output_file}\n{cmd_str}\n\n"
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.chmod(log_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(entry)
    except Exception:
        pass  # Never crash the UI over logging


CLIPBOARD_TIMEOUT_SECONDS = 2.0


def _try_clipboard(argv: list, text: str) -> bool:
    try:
        p = subprocess.Popen(
            argv, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (FileNotFoundError, OSError):
        return False
    try:
        p.communicate(input=text.encode("utf-8"), timeout=CLIPBOARD_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        # A wedged clipboard tool must not hang the UI.
        try:
            p.kill()
            p.wait(timeout=1.0)
        except Exception:
            pass
        return False
    return p.returncode == 0


def copy_to_clipboard(text: str) -> bool:
    """
    Copy text to clipboard. Returns True on success.
    Supports macOS (pbcopy) and Linux (wl-copy / xclip / xsel).
    Each tool gets a short timeout so a hung helper cannot freeze the UI.
    """
    for argv in (
        ["pbcopy"],
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    ):
        if _try_clipboard(argv, text):
            return True
    return False
