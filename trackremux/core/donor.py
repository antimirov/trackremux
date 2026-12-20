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
    # Auto-aligned donor imports below this confidence are refused (#51).
    # An explicit manual offset bypasses the gate.
    MIN_CONFIDENCE = 0.5
    # Half-vs-half offset disagreement beyond this (seconds) indicates
    # speed drift; confidence is scaled down so the gate can refuse it.
    MAX_DRIFT_SECONDS = 0.25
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
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            with cls._proc_lock:
                cls._active_procs.add(proc)
            _, output = proc.communicate(timeout=60)
            if proc.returncode != 0:
                # A failed ffmpeg run may still emit partial ebur128 lines;
                # aligning on a truncated envelope is worse than no result.
                return []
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

    @classmethod
    def _shift_maes(cls, ref, query, hz, window):
        """Return [(shift_samples, mae), ...] for every valid shift."""
        max_shift = int(window * hz)
        min_overlap = max(20, min(300, int(0.5 * min(len(ref), len(query)))))
        results = []
        # Evaluate shifts ordered by distance from 0 so exact ties prefer smaller offset
        shifts = sorted(range(-max_shift, max_shift + 1), key=lambda s: (abs(s), s))
        for shift in shifts:
            if shift >= 0:
                ref_start, query_start = shift, 0
            else:
                ref_start, query_start = 0, -shift
            overlap = min(len(ref) - ref_start, len(query) - query_start)
            if overlap < min_overlap:
                continue
            r_sub = ref[ref_start : ref_start + overlap]
            q_sub = query[query_start : query_start + overlap]
            mean_r = sum(r_sub) / overlap
            mean_q = sum(q_sub) / overlap
            var_r = sum((v - mean_r) ** 2 for v in r_sub) / overlap
            var_q = sum((v - mean_q) ** 2 for v in q_sub) / overlap
            if var_r < cls.MIN_STD_DB ** 2 or var_q < cls.MIN_STD_DB ** 2:
                continue
            mae = sum(abs((r_sub[i] - mean_r) - (q_sub[i] - mean_q)) for i in range(overlap)) / overlap
            results.append((shift, mae))
        return results

    @classmethod
    def _best_shift(cls, ref, query, hz, window):
        """Return (best_shift, best_mae, second_best_far_mae) or None.

        The second-best MAE is taken at least 2 seconds away from the best
        shift, so it measures how distinctive the winning alignment is
        versus the best unrelated alignment.
        """
        maes = cls._shift_maes(ref, query, hz, window)
        if not maes:
            return None
        best_shift, best_mae = min(maes, key=lambda item: (item[1], abs(item[0]), item[0]))
        far = [mae for shift, mae in maes if abs(shift - best_shift) > 2 * hz]
        second_best = min(far) if far else best_mae
        return best_shift, best_mae, second_best

    @classmethod
    def _sliding_mae(cls, ref: list[float], query: list[float], hz: int, window: float) -> tuple[float, float]:
        """
        Slide `query` against `ref` in ±window seconds over the full overlapping envelope.
        Rejects flat/silent overlaps so silent logos cannot produce fake confidence=1.0.
        Returns (best_offset_seconds, confidence_0_to_1).

        Confidence is calibrated by distinctiveness — best MAE versus the
        best MAE at an unrelated shift — not just the absolute best MAE:
        unrelated or out-of-window envelopes have many shifts with a similar
        MAE, so they score low even when that MAE is small in absolute terms
        (previously a smooth unrelated pair scored ~0.94). A best shift at
        the edge of the search window is capped below MIN_CONFIDENCE because
        the true optimum may lie outside the window. When the first and
        second halves disagree on the offset (speed drift), confidence is
        scaled down proportionally to the disagreement.
        """
        found = cls._best_shift(ref, query, hz, window)
        if found is None:
            return 0.0, 0.0
        best_shift, best_mae, second_best_mae = found

        if second_best_mae > 0:
            distinctiveness = max(0.0, 1.0 - best_mae / second_best_mae)
        else:
            distinctiveness = 1.0 if best_mae == 0 else 0.0
        absolute = max(0.0, min(1.0, 1.0 - best_mae / 12.0))
        confidence = max(0.0, min(1.0, distinctiveness * 1.4)) * absolute

        max_shift = int(window * hz)
        if abs(best_shift) >= max_shift:
            confidence = min(confidence, cls.MIN_CONFIDENCE - 0.01)

        # Drift check: a constant offset must fit both halves. Only worth
        # the extra passes when the match would otherwise be trusted.
        if confidence >= cls.MIN_CONFIDENCE and min(len(ref), len(query)) >= 400:
            half = min(len(ref), len(query)) // 2
            first = cls._best_shift(ref[:half], query[:half], hz, window)
            second = cls._best_shift(ref[half:], query[half:], hz, window)
            if first is not None and second is not None:
                drift = abs(first[0] - second[0]) / hz
                if drift > cls.MAX_DRIFT_SECONDS:
                    confidence *= max(0.0, 1.0 - (drift - cls.MAX_DRIFT_SECONDS))

        return best_shift / hz, confidence

    @classmethod
    def align_best_track(
        cls,
        file_a: str,
        stream_a: int,
        file_b: str,
        tracks_b: list,
        env_a: Optional[list[float]] = None,
        track_indexes: Optional[list[int]] = None,
    ) -> tuple[float, float]:
        """
        Compute the offset between stream_a in file_a and audio tracks in
        file_b, returning the (offset, confidence) of the best match.
        Optionally accepts a pre-computed `env_a` to speed up bulk scans.

        When `track_indexes` is given, only those donor tracks are aligned
        (the tracks actually being imported); otherwise every audio track
        is tried, which is what candidate ranking wants.
        """
        if env_a is None:
            env_a = cls._extract_envelope(file_a, stream_a)

        if not env_a:
            return 0.0, 0.0

        best_offset = 0.0
        best_conf = -1.0

        audio_b = [t for t in tracks_b if t.codec_type == "audio"]
        if track_indexes is not None:
            wanted = set(track_indexes)
            audio_b = [t for t in audio_b if t.index in wanted]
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
