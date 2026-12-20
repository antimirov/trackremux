"""
Donor Audio Track Support
=========================
DonorCache  — instantaneous lookup: files in the same library that are likely alternative
              versions of the same film (matched by normalized title + ±2% duration).
DonorAligner — computes the sync offset between two files using FFmpeg ebur128 loudness
               envelopes and a pure-Python sliding MAE search. No extra dependencies.
"""

import os
import re
import subprocess
import threading
from typing import Optional

# ---------------------------------------------------------------------------
# DonorCache
# ---------------------------------------------------------------------------


class DonorCache:
    """
    Thread-safe in-memory registry of all scanned files.
    Populated by the Explorer as files are probed. Zero I/O on lookup.
    """

    def __init__(self):
        # [(real_path, duration), ...]
        self._lock = threading.Lock()
        self._registry: list[tuple[str, float]] = []

    def register(self, path: str, duration: float) -> None:
        """Register or update a file's duration in the donor registry."""
        real_path = os.path.realpath(path)
        with self._lock:
            for idx, (existing, _) in enumerate(self._registry):
                if existing == real_path:
                    self._registry[idx] = (real_path, duration)
                    return
            self._registry.append((real_path, duration))

    def get_donors(self, path: str, duration: float) -> list[tuple[str, float]]:
        """
        Returns a list of (donor_path, duration_match_pct) for ANY file in the
        entire library that is within ±1.5% of the given duration.
        The query file itself (resolved via realpath) is excluded.
        """
        target_real = os.path.realpath(path)
        result = []
        with self._lock:
            snapshot = list(self._registry)
        for candidate_path, candidate_dur in snapshot:
            if candidate_path == target_real:
                continue
            if duration <= 0 or candidate_dur <= 0:
                continue

            ratio = candidate_dur / duration
            if 0.985 <= ratio <= 1.015:
                match_pct = (1.0 - abs(1.0 - ratio)) * 100.0
                result.append((candidate_path, round(match_pct, 1)))

        result.sort(key=lambda x: -x[1])
        return result


# ---------------------------------------------------------------------------
# DonorAligner
# ---------------------------------------------------------------------------

_EBUR_LINE_RE = re.compile(r"\bt:\s*(-?\d+(?:\.\d+)?)\b.*\bM:\s*(-?\d+(?:\.\d+)?|inf|-inf)\b")


class DonorAligner:
    """
    Compute the sync offset between two audio tracks using FFmpeg ebur128
    loudness envelopes and a sliding MAE search.
    """

    SAMPLE_HZ = 10  # ebur128 outputs ~10 values/second (100ms windows)
    PROBE_SECS = 120  # how many seconds to analyse
    SEARCH_WINDOW = 15.0  # ± seconds to search
    SILENCE_FLOOR = -70.0
    MIN_STD_DB = 1.5  # reject flat/silent intros that falsely score MAE=0.0
    _proc_lock = threading.Lock()
    _active_procs: set[subprocess.Popen] = set()

    @classmethod
    def cancel_active(cls) -> None:
        """Terminate any in-flight ebur128 alignment ffmpeg subprocesses."""
        with cls._proc_lock:
            procs = list(cls._active_procs)
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                except OSError:
                    pass

    @classmethod
    def _extract_envelope(cls, file_path: str, stream_index: int) -> list[float]:
        """
        Extract Momentary Loudness (LUFS) values via FFmpeg ebur128 on a uniform 10 Hz grid.
        Returns an empty list on failure.
        """
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-hide_banner", "-nostats", "-v", "info",
            "-ss", "0",
            "-t", str(cls.PROBE_SECS),
            "-i", os.path.abspath(file_path),
            "-map", f"0:{stream_index}",
            "-af", "ebur128",
            "-f", "null",
            "-",
        ]
        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            with cls._proc_lock:
                cls._active_procs.add(proc)
            _, output = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    proc.kill()
                    proc.communicate(timeout=2)
                except Exception:
                    pass
            return []
        except Exception:
            return []
        finally:
            if proc is not None:
                with cls._proc_lock:
                    cls._active_procs.discard(proc)

        samples: dict[int, float] = {}
        max_bin = -1
        for line in output.splitlines():
            if "M:" not in line or "S:" not in line or "LUFS" not in line:
                continue
            m = _EBUR_LINE_RE.search(line)
            if not m:
                continue
            try:
                t_val = float(m.group(1))
                m_val = float(m.group(2))
            except ValueError:
                continue
            if t_val < 0:
                continue
            if m_val < cls.SILENCE_FLOOR or m_val != m_val:
                m_val = cls.SILENCE_FLOOR
            bin_idx = int(round(t_val * cls.SAMPLE_HZ))
            if bin_idx > cls.PROBE_SECS * cls.SAMPLE_HZ + cls.SAMPLE_HZ:
                continue
            samples[bin_idx] = m_val
            if bin_idx > max_bin:
                max_bin = bin_idx

        if max_bin < 0:
            return []
        return [samples.get(i, cls.SILENCE_FLOOR) for i in range(max_bin + 1)]

    @staticmethod
    def _sliding_mae(ref: list[float], query: list[float], hz: int, window: float) -> tuple[float, float]:
        """
        Slide `query` against `ref` in ±window seconds over the full overlapping envelope.
        Rejects flat/silent overlaps so silent logos cannot produce fake confidence=1.0.
        Returns (best_offset_seconds, confidence_0_to_1).
        """
        max_shift = int(window * hz)
        best_offset = 0
        best_mae = float("inf")
        found_valid = False

        # Evaluate shifts ordered by distance from 0 so exact ties prefer smaller offset
        shifts = sorted(range(-max_shift, max_shift + 1), key=lambda s: (abs(s), s))
        for shift in shifts:
            if shift >= 0:
                ref_start, query_start = shift, 0
            else:
                ref_start, query_start = 0, -shift

            overlap = min(len(ref) - ref_start, len(query) - query_start)
            if overlap < 20:
                continue

            r_sub = ref[ref_start : ref_start + overlap]
            q_sub = query[query_start : query_start + overlap]

            mean_r = sum(r_sub) / overlap
            mean_q = sum(q_sub) / overlap
            var_r = sum((v - mean_r) ** 2 for v in r_sub) / overlap
            var_q = sum((v - mean_q) ** 2 for v in q_sub) / overlap
            if var_r < DonorAligner.MIN_STD_DB ** 2 or var_q < DonorAligner.MIN_STD_DB ** 2:
                continue

            mae = sum(abs((r_sub[i] - mean_r) - (q_sub[i] - mean_q)) for i in range(overlap)) / overlap
            found_valid = True
            if mae < best_mae:
                best_mae = mae
                best_offset = shift

        if not found_valid:
            return 0.0, 0.0

        offset_seconds = best_offset / hz
        confidence = max(0.0, min(1.0, 1.0 - best_mae / 15.0))
        return offset_seconds, confidence

    @classmethod
    def align_best_track(
        cls,
        file_a: str,
        stream_a: int,
        file_b: str,
        tracks_b: list,
        env_a: Optional[list[float]] = None,
    ) -> tuple[float, float]:
        """
        Compute the offset between stream_a in file_a and ALL audio tracks in file_b,
        returning the (offset, confidence) of the best match.
        Optionally accepts a pre-computed `env_a` to speed up bulk scans.
        """
        if env_a is None:
            env_a = cls._extract_envelope(file_a, stream_a)

        if not env_a:
            return 0.0, 0.0

        best_offset = 0.0
        best_conf = -1.0

        audio_b = [t for t in tracks_b if t.codec_type == "audio"]
        for t_b in audio_b:
            env_b = cls._extract_envelope(file_b, t_b.index)
            if not env_b:
                continue
            off, conf = cls._sliding_mae(env_a, env_b, cls.SAMPLE_HZ, cls.SEARCH_WINDOW)
            if conf > best_conf:
                best_conf = conf
                best_offset = off

        if best_conf < 0:
            return 0.0, 0.0

        return best_offset, best_conf
