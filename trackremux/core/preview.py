import atexit
import os
import shutil
import subprocess
import tempfile
import threading
from typing import Optional


class MediaPreview:
    _lock = threading.Lock()
    _current_process: Optional[subprocess.Popen] = None
    _extract_process: Optional[subprocess.Popen] = None
    _temp_dir: Optional[str] = None
    _current_wav_path: Optional[str] = None
    _extracted_paths: set = set()  # extracted snippets not yet played/removed
    _generation: int = 0  # bumped by stop() to invalidate in-flight work

    @classmethod
    def _ensure_temp_dir(cls) -> str:
        with cls._lock:
            if cls._temp_dir and os.path.isdir(cls._temp_dir):
                return cls._temp_dir
            cls._temp_dir = tempfile.mkdtemp(prefix="trackremux_preview_")
            os.chmod(cls._temp_dir, 0o700)
            return cls._temp_dir

    @classmethod
    def _remove_file(cls, path: Optional[str]) -> None:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    @classmethod
    def _terminate_proc(cls, proc: Optional[subprocess.Popen]) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        except Exception:
            pass

    @classmethod
    def cleanup(cls) -> None:
        """Stop active playback/extraction and delete any private preview temp directory."""
        cls.stop()
        with cls._lock:
            if cls._temp_dir and os.path.isdir(cls._temp_dir):
                shutil.rmtree(cls._temp_dir, ignore_errors=True)
                cls._temp_dir = None

    @staticmethod
    def extract_snippet(
        file_path: str, codec_type: str, track_index_in_type: int, start_time: float = 0.0
    ) -> Optional[str]:
        """
        Extracts a 30-second WAV snippet of a specific track starting at start_time.
        Returns the path to the temporary WAV file inside a private 0700 directory.
        """
        if codec_type != "audio":
            return None

        with MediaPreview._lock:
            generation = MediaPreview._generation
        temp_dir = MediaPreview._ensure_temp_dir()
        fd, output_path = tempfile.mkstemp(
            dir=temp_dir,
            prefix=f"preview_track_{track_index_in_type}_",
            suffix=".wav",
        )
        os.close(fd)

        cmd = [
            "ffmpeg",
            "-v",
            "quiet",
            "-y",
            "-ss",
            str(start_time),
            "-i",
            os.path.abspath(file_path),
            "-map",
            f"0:a:{track_index_in_type}",
            "-t",
            "30",
            "-ac",
            "2",
            "-f",
            "wav",
            output_path,
        ]

        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            with MediaPreview._lock:
                stale = generation != MediaPreview._generation
                if not stale:
                    MediaPreview._extract_process = proc
            if stale:
                # stop() ran while ffmpeg was starting and could not see
                # this process yet; do not leak it or the snippet.
                MediaPreview._terminate_proc(proc)
                MediaPreview._remove_file(output_path)
                return None
            returncode = proc.wait(timeout=60)
            if returncode == 0 and os.path.exists(output_path):
                with MediaPreview._lock:
                    if generation == MediaPreview._generation:
                        MediaPreview._extracted_paths.add(output_path)
                        return output_path
                MediaPreview._remove_file(output_path)
                return None
        except subprocess.TimeoutExpired:
            MediaPreview._terminate_proc(proc)
        except OSError:
            pass
        finally:
            if proc is not None:
                with MediaPreview._lock:
                    if MediaPreview._extract_process is proc:
                        MediaPreview._extract_process = None

        MediaPreview._remove_file(output_path)
        return None

    @staticmethod
    def play_snippet(wav_path: str) -> None:
        """
        Plays the WAV file using afplay (Mac) or ffplay -nodisp.
        """
        with MediaPreview._lock:
            # Claim our snippet so stop() below does not delete it.
            MediaPreview._extracted_paths.discard(wav_path)
        MediaPreview.stop()
        with MediaPreview._lock:
            generation = MediaPreview._generation
        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(
                ["afplay", wav_path], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            try:
                proc = subprocess.Popen(
                    ["ffplay", "-nodisp", "-autoexit", "-v", "quiet", wav_path],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                MediaPreview._remove_file(wav_path)
                return

        with MediaPreview._lock:
            stale = generation != MediaPreview._generation
            if not stale:
                MediaPreview._current_wav_path = wav_path
                MediaPreview._current_process = proc
        if stale:
            MediaPreview._terminate_proc(proc)
            MediaPreview._remove_file(wav_path)

    @staticmethod
    def stop() -> None:
        with MediaPreview._lock:
            MediaPreview._generation += 1
            play_proc = MediaPreview._current_process
            extract_proc = MediaPreview._extract_process
            wav_path = MediaPreview._current_wav_path
            extracted = list(MediaPreview._extracted_paths)
            MediaPreview._extracted_paths.clear()
            MediaPreview._current_process = None
            MediaPreview._extract_process = None
            MediaPreview._current_wav_path = None
        MediaPreview._terminate_proc(extract_proc)
        MediaPreview._terminate_proc(play_proc)
        MediaPreview._remove_file(wav_path)
        for path in extracted:
            if path != wav_path:
                MediaPreview._remove_file(path)


atexit.register(MediaPreview.cleanup)
