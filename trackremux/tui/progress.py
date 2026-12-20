"""Output-path resolution and atomic finalize helpers.

The old ProgressView/BatchProgressView screens were removed in #60: the
background queue (QueueView + QueueWorker) replaced them and nothing in the
app instantiated them anymore.
"""

import errno
import os
import shutil
import time
from uuid import uuid4

from ..core.models import OutputMode

# Hidden directory names used for staging and trash
STAGING_DIR = ".trackremux_staging"
TRASH_DIR = ".trackremux_trash"


def resolve_output_path(media_file, output_mode: OutputMode) -> str:
    """
    Determine the final destination path for the converted file,
    based on the chosen output mode.

    LOCAL     → <cwd>/converted_<name>.mkv
    REMOTE    → <source_dir>/converted_<name>.mkv
    OVERWRITE → <source_dir>/<original_name>  (same path, same name)
    """
    base_name = os.path.splitext(media_file.filename)[0]
    source_dir = os.path.dirname(os.path.abspath(media_file.path))

    if output_mode == OutputMode.LOCAL:
        return os.path.join(os.getcwd(), f"converted_{base_name}.mkv")
    elif output_mode == OutputMode.REMOTE:
        return os.path.join(source_dir, f"converted_{base_name}.mkv")
    elif output_mode == OutputMode.OVERWRITE:
        return str(media_file.path)  # Will be replaced atomically
    return os.path.join(os.getcwd(), f"converted_{base_name}.mkv")


def resolve_batch_output_path(
    media_file,
    output_mode: OutputMode,
    batch_source_dir: str,
    create_dir: bool = True,
) -> str:
    """
    Determine the output path for a file in a batch conversion.

    Instead of prefixing each file with converted_, batch operations create
    a converted_<dir_name>/ directory and keep original filenames inside.

    LOCAL     → <cwd>/converted_<dir_name>/<original_name>.mkv
    REMOTE    → <source_parent>/converted_<dir_name>/<original_name>.mkv
    OVERWRITE → <source_dir>/<original_name>  (same path, same name)
    """
    if output_mode == OutputMode.OVERWRITE:
        return str(media_file.path)

    dir_name = os.path.basename(os.path.normpath(batch_source_dir))
    base_name = os.path.splitext(media_file.filename)[0]
    out_filename = f"{base_name}.mkv"

    if output_mode == OutputMode.LOCAL:
        out_dir = os.path.join(os.getcwd(), f"converted_{dir_name}")
    else:  # REMOTE
        parent_dir = os.path.dirname(os.path.normpath(batch_source_dir))
        out_dir = os.path.join(parent_dir, f"converted_{dir_name}")

    if create_dir:
        os.makedirs(out_dir, exist_ok=True)
    return os.path.join(out_dir, out_filename)


def resolve_staging_path(output_path: str) -> str:
    """Return a unique path inside the hidden staging dir next to the output file."""
    output_dir = os.path.dirname(os.path.abspath(output_path))
    staging_dir = os.path.join(output_dir, STAGING_DIR)
    os.makedirs(staging_dir, exist_ok=True)
    unique_suffix = f".{os.getpid()}.{uuid4().hex[:8]}"
    base_name = os.path.basename(output_path)
    stem, ext = os.path.splitext(base_name)
    return os.path.join(staging_dir, f"{stem}{unique_suffix}{ext}")


def atomic_finalize(staging_path: str, final_path: str, output_mode: OutputMode) -> None:
    """
    Move the staged file to its final destination atomically.

    OVERWRITE mode: move original to .trackremux_trash/, then rename staged.
    Other modes: simply rename staged → final.

    On EXDEV (cross-volume), copies into a temp file in the destination directory
    and atomically replaces final_path, avoiding partial overwrites.
    """
    if os.path.isdir(final_path) and not os.path.islink(final_path):
        raise IsADirectoryError(f"Output path is a directory: {final_path}")
    if os.path.realpath(staging_path) == os.path.realpath(final_path):
        raise ValueError(f"Staging path and final path are identical: {final_path}")

    def robust_move(src: str, dst: str) -> None:
        """Try to move src to dst with retries for busy/locked files."""
        max_tries = 5
        for i in range(max_tries):
            try:
                os.rename(src, dst)
                return
            except OSError as e:
                if e.errno in (errno.EINVAL, errno.EBUSY) and i < max_tries - 1:
                    time.sleep(1.0 * (i + 1))
                    continue
                if e.errno == errno.EXDEV:
                    dst_dir = os.path.dirname(os.path.abspath(dst))
                    tmp_dst = os.path.join(
                        dst_dir, f".{os.path.basename(dst)}.{os.getpid()}.{uuid4().hex[:8]}.part"
                    )
                    replaced = False
                    try:
                        shutil.copy2(src, tmp_dst)
                        os.replace(tmp_dst, dst)
                        replaced = True
                        try:
                            os.remove(src)
                        except OSError:
                            pass
                        return
                    finally:
                        if not replaced and os.path.exists(tmp_dst):
                            try:
                                os.remove(tmp_dst)
                            except OSError:
                                pass
                raise

    trash_path = None
    if output_mode == OutputMode.OVERWRITE and os.path.lexists(final_path):
        # Move original to trash temporarily with unique name (same volume → instant rename)
        trash_dir = os.path.join(os.path.dirname(final_path), TRASH_DIR)
        os.makedirs(trash_dir, exist_ok=True)
        unique_suffix = f".{os.getpid()}.{uuid4().hex[:8]}.bak"
        trash_path = os.path.join(trash_dir, os.path.basename(final_path) + unique_suffix)
        robust_move(final_path, trash_path)

    try:
        robust_move(staging_path, final_path)
    except Exception:
        # Roll back original from trash if final move fails so user never loses source file
        if trash_path and os.path.lexists(trash_path):
            if os.path.lexists(final_path):
                try:
                    os.remove(final_path)
                except OSError:
                    pass
            if not os.path.lexists(final_path):
                try:
                    robust_move(trash_path, final_path)
                except Exception:
                    pass
        raise

    # Auto-delete trash — the swap succeeded so the original is no longer needed
    if trash_path and os.path.exists(trash_path):
        try:
            os.remove(trash_path)
        except OSError:
            pass
    # Remove trash dir if now empty
    if trash_path:
        trash_dir = os.path.dirname(trash_path)
        try:
            if os.path.isdir(trash_dir) and not os.listdir(trash_dir):
                os.rmdir(trash_dir)
        except OSError:
            pass

    # Clean up empty staging directory
    staging_dir = os.path.dirname(staging_path)
    try:
        if os.path.isdir(staging_dir) and not os.listdir(staging_dir):
            os.rmdir(staging_dir)
    except OSError:
        pass
