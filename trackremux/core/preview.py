import atexit
import os
import shutil
import subprocess
import tempfile
from typing import Optional


class MediaPreview:
    _current_process: Optional[subprocess.Popen] = None
    _temp_dir: Optional[str] = None
    _current_wav_path: Optional[str] = None

    @classmethod
    def _ensure_temp_dir(cls) -> str:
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
    def cleanup(cls) -> None:
        """Stop active playback and delete any private preview temp directory."""
        cls.stop()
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
            return None  # We only support audio previews for now

        temp_dir = MediaPreview._ensure_temp_dir()
        fd, output_path = tempfile.mkstemp(
            dir=temp_dir,
            prefix=f"preview_track_{track_index_in_type}_",
            suffix=".wav",
        )
        os.close(fd)

        # ffmpeg -ss START -i input -map 0:a:N -t 30 -ac 2 -f wav output.wav
        # Using -ss before -i for fast seeking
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
            "2",  # Force stereo for better compatibility
            "-f",
            "wav",
            output_path,
        ]

        result = subprocess.run(cmd)
        if result.returncode == 0:
            return output_path

        MediaPreview._remove_file(output_path)
        return None

    @staticmethod
    def play_snippet(wav_path: str) -> None:
        """
        Plays the WAV file using afplay (Mac) or ffplay -nodisp.
        """
        MediaPreview.stop()
        MediaPreview._current_wav_path = wav_path

        # Use afplay on Mac for zero-window experience
        cmd = ["afplay", wav_path]

        # Fallback to ffplay -nodisp if afplay is not available
        try:
            MediaPreview._current_process = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except FileNotFoundError:
            # Fallback for non-Mac or missing afplay
            cmd = ["ffplay", "-nodisp", "-autoexit", "-v", "quiet", wav_path]
            MediaPreview._current_process = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )

    @staticmethod
    def stop() -> None:
        if MediaPreview._current_process and MediaPreview._current_process.poll() is None:
            MediaPreview._current_process.terminate()
            try:
                MediaPreview._current_process.wait(timeout=1.0)
            except Exception:
                pass
        MediaPreview._current_process = None
        MediaPreview._remove_file(MediaPreview._current_wav_path)
        MediaPreview._current_wav_path = None


atexit.register(MediaPreview.cleanup)
