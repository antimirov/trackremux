import json
import math
import os
import subprocess
from typing import Optional

from .cache import ProbeCache, get_probe_cache
from .models import MediaFile, Track


class MediaProbe:
    @staticmethod
    def probe(file_path: str) -> MediaFile:
        file_path = os.path.abspath(file_path)
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")

        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            file_path,
        ]

        result = subprocess.run(cmd, capture_output=True, timeout=60)
        if result.returncode != 0:
            err_msg = result.stderr.decode("utf-8", errors="replace").strip()
            raise Exception(f"ffprobe failed: {err_msg}")

        try:
            text_data = result.stdout.decode("utf-8")
        except UnicodeDecodeError:
            try:
                # Fallback to CP1251 for legacy Windows Cyrillic tags
                text_data = result.stdout.decode("cp1251")
            except UnicodeDecodeError:
                text_data = result.stdout.decode("utf-8", errors="replace")

        data = json.loads(text_data)
        if not isinstance(data, dict):
            raise ValueError("ffprobe returned non-object JSON")

        format_data = data.get("format")
        if not isinstance(format_data, dict):
            format_data = {}
        streams_data = data.get("streams")
        if not isinstance(streams_data, list):
            streams_data = []

        def _safe_float(val, default: float = 0.0) -> float:
            if isinstance(val, bool):
                return default
            try:
                out = float(val)
            except (TypeError, ValueError):
                return default
            return out if math.isfinite(out) and out >= 0 else default

        def _safe_int(val, default: int = 0) -> int:
            if isinstance(val, bool):
                return default
            try:
                out = int(val) if not isinstance(val, float) else (
                    int(val) if math.isfinite(val) and val.is_integer() else default
                )
            except (TypeError, ValueError):
                return default
            return out if out >= 0 else default

        def _opt_int(val):
            if val is None:
                return None
            out = _safe_int(val, -1)
            return out if out > 0 else None

        def _opt_str(val):
            return val if isinstance(val, str) and val else None

        try:
            fallback_size = os.path.getsize(file_path)
        except OSError:
            fallback_size = 0

        media_file = MediaFile(
            path=file_path,
            filename=os.path.basename(file_path),
            duration=_safe_float(format_data.get("duration"), 0.0),
            size_bytes=_safe_int(format_data.get("size"), fallback_size),
        )

        for s in streams_data:
            if not isinstance(s, dict):
                continue
            codec_type = s.get("codec_type") or "unknown"
            if codec_type not in ("video", "audio", "subtitle"):
                continue

            tags = s.get("tags") or {}
            if not isinstance(tags, dict):
                tags = {}
            tags_lower = {str(k).lower(): v for k, v in tags.items()}
            disposition = s.get("disposition")
            if not isinstance(disposition, dict):
                disposition = {}

            track = Track(
                index=_safe_int(s.get("index"), 0),
                codec_name=_opt_str(s.get("codec_name")) or "unknown",
                codec_type=codec_type,
                language=_opt_str(tags_lower.get("language")),
                tags=tags,
                profile=_opt_str(s.get("profile")),
                channels=_opt_int(s.get("channels")),
                channel_layout=_opt_str(s.get("channel_layout")),
                pix_fmt=_opt_str(s.get("pix_fmt")),
                color_space=_opt_str(s.get("color_space")),
                width=_opt_int(s.get("width")),
                height=_opt_int(s.get("height")),
                bit_rate=None,
                nb_frames=_opt_int(s.get("nb_frames")),
                is_attached_pic=disposition.get("attached_pic", 0) == 1,
                is_default=disposition.get("default", 0) == 1,
                is_forced=disposition.get("forced", 0) == 1,
                is_commentary_disposition=disposition.get("comment", 0) == 1,
                is_description_disposition=(
                    disposition.get("descriptions", 0) == 1
                    or disposition.get("visual_impaired", 0) == 1
                ),
                is_sdh_disposition=(
                    disposition.get("hearing_impaired", 0) == 1
                    or disposition.get("captions", 0) == 1
                ),
            )

            # Try all candidate bitrate fields until one parses as > 1000 bps
            for br in (
                s.get("bit_rate"),
                tags_lower.get("bps"),
                tags_lower.get("bit_rate"),
                tags_lower.get("bitrate"),
            ):
                if not br:
                    continue
                try:
                    val = int(br)
                    if val > 1000:
                        track.bit_rate = val
                        break
                except (TypeError, ValueError):
                    continue

            # Fallback: Estimate bitrate for audio if missing
            if track.codec_type == "audio" and not track.bit_rate:
                est = MediaProbe._estimate_bit_rate(track)
                if est:
                    track.bit_rate = est
                    track.bit_rate_is_estimated = True

            # Fallback for nb_frames if missing in container
            if track.codec_type == "video" and not track.nb_frames:
                fps_str = s.get("avg_frame_rate", "0/1")
                try:
                    num, den = map(int, str(fps_str).split("/"))
                    if den > 0 and num > 0:
                        fps = num / den
                        if math.isfinite(fps) and media_file.duration > 0:
                            track.nb_frames = int(media_file.duration * fps)
                except Exception:
                    pass

            media_file.tracks.append(track)

        return media_file

    @staticmethod
    def probe_cached(
        file_path: str,
        force: bool = False,
        verify_hash: bool = True,
        cache: Optional[ProbeCache] = None,
    ) -> MediaFile:
        """
        Probe a media file with persistent SQLite caching.
        If force=True, bypasses the cache and updates it with fresh ffprobe data.
        Cache hits are mini-hash verified by default so a replaced file with
        the same size/mtime cannot inherit the old track layout; pass
        verify_hash=False only for listing paths that verify before use.
        """
        file_path = os.path.abspath(file_path)
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")

        probe_cache = cache or get_probe_cache()
        if not force:
            cached = probe_cache.get(file_path, verify_hash=verify_hash)
            if cached is not None:
                return cached

        pre_size: Optional[int] = None
        pre_mtime: Optional[int] = None
        pre_identity = None
        pre_hash: Optional[str] = None
        try:
            st_before = os.stat(file_path)
            pre_size = st_before.st_size
            pre_mtime = st_before.st_mtime_ns
            pre_identity = (st_before.st_dev, st_before.st_ino)
            from .cache import compute_mini_hash

            pre_hash = compute_mini_hash(file_path, pre_size)
        except OSError:
            pass

        media_file = MediaProbe.probe(file_path)

        # Only cache if the file did not change while ffprobe was running (prevents TOCTOU poisoning)
        try:
            st_after = os.stat(file_path)
            if (
                pre_size is not None
                and pre_mtime is not None
                and st_after.st_size == pre_size
                and st_after.st_mtime_ns == pre_mtime
                and (st_after.st_dev, st_after.st_ino) == pre_identity
            ):
                probe_cache.put(
                    file_path,
                    media_file,
                    size_bytes=pre_size,
                    mtime_ns=pre_mtime,
                    mini_hash=pre_hash,
                )
        except OSError:
            pass
        return media_file

    @staticmethod
    def ensure_verified(
        media_file: MediaFile,
        cache: Optional[ProbeCache] = None,
    ) -> MediaFile:
        """
        Verify a MediaFile that was loaded via fast stat-only cache lookup.
        Re-probes automatically if its mini_hash does not match disk.
        """
        if not getattr(media_file, "_from_disk_cache", False):
            return media_file

        probe_cache = cache or get_probe_cache()
        if probe_cache.verify_cached_entry(media_file):
            setattr(media_file, "_from_disk_cache", False)  # noqa: B010
            return media_file

        return MediaProbe.probe_cached(media_file.path, force=True, cache=probe_cache)

    @staticmethod
    def _estimate_bit_rate(track: Track) -> Optional[int]:
        """Provide a conservative bitrate estimate for common codecs when missing."""
        if track.codec_type != "audio":
            return None

        name = track.codec_name.lower()
        ch = track.channels or 2

        if name == "aac":
            # HE-AAC vs LC detection via profile
            if track.profile and "HE-AAC" in track.profile:
                return 48000 * ch if ch <= 2 else 192000  # HE-AAC 5.1 ~192k
            return 64000 * ch  # LC-AAC 2ch ~128k, 5.1 ~384k
        elif name == "ac3":
            return 192000 if ch <= 2 else 448000
        elif name == "eac3":
            return 256000 if ch <= 2 else 640000
        elif name == "dts":
            if track.profile and "DTS-HD MA" in track.profile:
                return 3500000 if ch <= 6 else 5500000
            return 768000 if ch <= 2 else 1536000
        elif name == "mp3":
            return int(128000 * (ch / 2))
        elif name == "opus":
            return 64000 * ch if ch <= 2 else 256000  # Opus is very efficient
        elif name == "vorbis":
            return 64000 * ch if ch <= 2 else 384000
        elif name == "truehd":
            return 3000000 if ch <= 6 else 5000000  # High VBR
        elif name == "alac":
            return 400000 * ch
        elif "pcm" in name:
            return 768000 * ch  # Conservative estimate (1ch 48k 16bit)
        elif name == "flac":
            return 350000 * ch  # Rough estimate for compressed lossless

        return None
