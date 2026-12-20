import os
import re
import subprocess
from typing import Callable, Optional

from .models import MediaFile


class MediaConverter:
    # Codec set of high-res audio variants that we transcode when convert_audio is on
    HD_CODECS = {
        "dts",
        "dts-hd",
        "truehd",
        "flac",
        "pcm_bluray",
        "pcm_s16le",
        "pcm_s24le",
        "pcm_s32le",
        "pcm_s16be",
        "pcm_s24be",
        "pcm_s32be",
        "pcm_f32le",
        "pcm_f32be",
        "pcm_u8",
    }

    # Channel-layout name → channel count
    LAYOUT_CHANNELS = {
        "mono": 1, "stereo": 2,
        "2.1": 3, "3.0": 3, "3.0(back)": 3,
        "4.0": 4, "quad": 4, "quad(side)": 4,
        "4.1": 5, "5.0": 5, "5.0(side)": 5,
        "5.1": 6, "5.1(side)": 6,
        "6.0": 6, "6.0(front)": 6, "hexagonal": 6,
        "6.1": 7, "6.1(back)": 7, "6.1(front)": 7,
        "7.0": 7, "7.0(front)": 7,
        "7.1": 8, "7.1(wide)": 8, "7.1(wide-side)": 8, "octagonal": 8,
    }

    @staticmethod
    def get_channel_count(track) -> int:
        """Return channel count for a Track, resolving from layout name if needed."""
        if track.channels:
            return int(track.channels)
        if track.channel_layout:
            c = MediaConverter.LAYOUT_CHANNELS.get(track.channel_layout.lower())
            if c:
                return c
        return 6  # safe default

    @staticmethod
    def get_audio_fallback_chain(track) -> list:
        """
        Returns an ordered list of codec attempt descriptors for this track.
        Each entry is a dict with keys: codec, bitrate, ac, strict_experimental, label.
        The caller should try them in order, falling back on ffmpeg failure.
        """
        channels = MediaConverter.get_channel_count(track)

        if channels <= 2:
            return [{"codec": "ac3", "bitrate": "192k", "ac": channels,
                     "strict_experimental": False,
                     "label": f"AC3 {track.channel_layout or f'{channels}ch'}"}]
        elif track.is_dts_hd_ma or channels > 6:
            # DTS-HD MA or plain 7.1 DTS: best we can do in MKV is EAC3 5.1.
            # TrueHD would be ideal but ffmpeg's matroska muxer rejects it (EINVAL).
            # EAC3 at 1024k provides higher quality than AC3 at the same channel count.
            return [
                {"codec": "eac3", "bitrate": "1024k", "ac": 6,
                 "strict_experimental": False,
                 "label": "EAC3 5.1"},
                {"codec": "ac3", "bitrate": "640k", "ac": 6,
                 "strict_experimental": False,
                 "label": "AC3 5.1"},
            ]
        else:
            ch_out = min(channels, 6)
            return [{"codec": "ac3", "bitrate": "640k", "ac": ch_out,
                     "strict_experimental": False,
                     "label": f"AC3 {track.channel_layout or f'{ch_out}ch'}"}]

    @staticmethod
    def build_ffmpeg_command(
        media_file: MediaFile,
        output_path: str,
        convert_audio: bool = False,
        codec_overrides: Optional[dict] = None,
    ) -> list:
        """
        Builds the ffmpeg command to keep only enabled tracks and set languages.

        codec_overrides: maps audio output index → codec attempt dict from
                         get_audio_fallback_chain(), e.g. {0: {"codec": "eac3", ...}}.
                         When None, the first (preferred) entry from the chain is used.
        convert_audio: when True, DTS audio tracks get transcoded per the fallback chain.
        """
        if not any(t.enabled for t in media_file.tracks):
            raise ValueError("No enabled tracks to remux.")

        # 1. Identify all unique (source_path, offset) pairs.
        # The main file with zero offset is always index 0.
        main_path = os.path.abspath(media_file.path)
        input_files: list[tuple[str, float]] = [(main_path, 0.0)]

        def get_input_index(path, offset: float = 0.0):
            if path is None:
                norm_offset = 0.0 if abs(offset) <= 0.001 else round(offset, 6)
                abs_path = main_path
            else:
                abs_path = os.path.abspath(path)
                norm_offset = 0.0 if abs(offset) <= 0.001 else round(offset, 6)
            if abs_path == main_path and norm_offset == 0.0:
                return 0
            for idx, (p, existing_off) in enumerate(input_files):
                if p == abs_path and existing_off == norm_offset:
                    return idx
            input_files.append((abs_path, norm_offset))
            return len(input_files) - 1

        # 2. Build inputs part of the command.
        cmd = ["ffmpeg", "-nostdin", "-fflags", "+genpts", "-y"]
        # Pre-scan enabled tracks to register all necessary inputs.
        for track in media_file.tracks:
            if track.enabled and track.source_path:
                get_input_index(track.source_path, track.offset_seconds)

        for path, offset in input_files:
            if abs(offset) > 0.001:
                cmd.extend(["-itsoffset", f"{offset:.6f}"])
            cmd.extend(["-i", path])

        # 3. Map tracks
        # Metadata indices in the output file
        audio_idx = 0
        subtitle_idx = 0
        video_idx = 0

        # Track which audio output indices need transcoding
        dts_audio_indices: list = []  # output audio indices that are DTS
        # mov_text subtitles cannot be stream-copied into Matroska; convert to SRT.
        mov_text_subtitle_indices: list = []

        for track in media_file.tracks:
            if not track.enabled:
                continue

            # Determine input index and stream index
            input_idx = get_input_index(track.source_path, track.offset_seconds)

            # Construct map: input_idx:stream_idx
            cmd.extend(["-map", f"{input_idx}:{track.index}"])

            # Set metadata for output stream
            if track.codec_type == "video":
                # Set disposition for attached pictures (cover art)
                if track.is_attached_pic:
                    cmd.extend([f"-disposition:v:{video_idx}", "attached_pic"])
                tr_id = track.trackremux_id if track.trackremux_id is not None else track.index
                cmd.extend([f"-metadata:s:v:{video_idx}", f"trackremux_id={tr_id}"])
                video_idx += 1
            elif track.codec_type == "audio":
                if track.language:
                    cmd.extend([f"-metadata:s:a:{audio_idx}", f"language={track.language}"])

                # Persistence fallback: containers like AVI don't support language tags well.
                # We ensure the title contains the language so our smart inference picks it up on re-probe.
                title = track.tags.get("title", "")
                if track.language and track.language != "und":
                    lang_label = track.language.upper()
                    if lang_label not in title.upper():
                        if title:
                            title = f"{title} ({lang_label})"
                        else:
                            # Map codes to Names for better title readability
                            names = {"jpn": "Japanese", "rus": "Russian", "eng": "English"}
                            title = names.get(track.language, lang_label)

                # Handling HD/Lossless audio transcoding metadata
                if convert_audio and track.codec_name.lower() in MediaConverter.HD_CODECS:
                    dts_audio_indices.append((audio_idx, track, title))
                    # Title rewrite is handled below after selecting the exact attempt from fallback chain

                elif title:
                    # Pass through original or synced title
                    cmd.extend([f"-metadata:s:a:{audio_idx}", f"title={title}"])

                tr_id = track.trackremux_id if track.trackremux_id is not None else track.index
                cmd.extend([f"-metadata:s:a:{audio_idx}", f"trackremux_id={tr_id}"])
                audio_idx += 1
            elif track.codec_type == "subtitle":
                if track.codec_name.lower() in ("mov_text", "tx3g"):
                    mov_text_subtitle_indices.append(subtitle_idx)
                if track.language:
                    cmd.extend([f"-metadata:s:s:{subtitle_idx}", f"language={track.language}"])

                # Persistence fallback for subtitles
                title = track.tags.get("title", "")
                if track.language and track.language != "und":
                    lang_label = track.language.upper()
                    if lang_label not in title.upper():
                        if title:
                            title = f"{title} ({lang_label})"
                        else:
                            names = {"jpn": "Japanese", "rus": "Russian", "eng": "English"}
                            title = names.get(track.language, lang_label)

                if title:
                    cmd.extend([f"-metadata:s:s:{subtitle_idx}", f"title={title}"])

                tr_id = track.trackremux_id if track.trackremux_id is not None else track.index
                cmd.extend([f"-metadata:s:s:{subtitle_idx}", f"trackremux_id={tr_id}"])
                subtitle_idx += 1

        # 4. Codec selection
        cmd.extend(["-c", "copy"])
        for s_idx in mov_text_subtitle_indices:
            cmd.extend([f"-c:s:{s_idx}", "srt"])
        for a_idx, track, fallback_title in dts_audio_indices:
            # Determine which codec attempt to use
            chain = MediaConverter.get_audio_fallback_chain(track)
            if codec_overrides and a_idx in codec_overrides:
                attempt = codec_overrides[a_idx]
            else:
                attempt = chain[0]  # preferred (first) codec

            codec = attempt["codec"]
            bitrate = attempt.get("bitrate")
            ac = attempt.get("ac")

            cmd.extend([f"-c:a:{a_idx}", codec])
            if bitrate:
                cmd.extend([f"-b:a:{a_idx}", bitrate])
            if ac:
                cmd.extend([f"-ac:a:{a_idx}", str(ac)])
            if attempt.get("strict_experimental"):
                cmd.extend(["-strict", "experimental"])

            # Rewrite track title to reflect new codec while keeping language-persistence suffix
            raw_title = track.tags.get("title", "")
            base_title = fallback_title or raw_title
            if raw_title:
                new_title = re.sub(
                    r"(?i)\b(?:dts(?:-hd(?:\s*ma)?)?|flac|truehd|pcm)\b",
                    attempt["label"],
                    base_title,
                )
                new_title = re.sub(
                    r"\b(?:1536|768)\s*kbps\b",
                    f"{bitrate or ''}",
                    new_title,
                    flags=re.IGNORECASE,
                )
                cmd.extend([f"-metadata:s:a:{a_idx}", f"title={new_title}"])
            elif fallback_title:
                cmd.extend([f"-metadata:s:a:{a_idx}", f"title={fallback_title} ({attempt['label']})"])

        cmd.append(output_path)

        return cmd

    @staticmethod
    def estimate_output_size(media_file: MediaFile, convert_audio: bool = False) -> int:
        """
        Estimates the output file size based on enabled tracks and audio conversion.
        """
        total_size = media_file.size_bytes
        if total_size <= 0:
            # Fallback to bitrate * duration if size unknown
            total_bitrate = 0
            for t in media_file.tracks:
                if t.enabled:
                    if convert_audio and t.codec_type == "audio" and t.codec_name.lower() in MediaConverter.HD_CODECS:
                        chain = MediaConverter.get_audio_fallback_chain(t)
                        tg_br = chain[0].get("bitrate", "640k")
                        total_bitrate += int(tg_br.replace("k", "000"))
                    elif t.bit_rate:
                        total_bitrate += t.bit_rate
            return int((total_bitrate * media_file.duration) / 8)

        size_diff = 0
        for track in media_file.tracks:
            is_external = track.source_path is not None
            if not track.enabled:
                if not is_external and track.bit_rate:
                    size_diff -= int((track.bit_rate * media_file.duration) / 8)
            elif (
                convert_audio
                and track.codec_type == "audio"
                and track.codec_name.lower() in MediaConverter.HD_CODECS
            ):
                target_chain = MediaConverter.get_audio_fallback_chain(track)
                target_bitrate_str = target_chain[0].get("bitrate", "640k")
                target_bitrate = int(target_bitrate_str.replace("k", "000"))
                if is_external:
                    size_diff += int((target_bitrate * media_file.duration) / 8)
                else:
                    orig_bitrate = track.bit_rate
                    if not orig_bitrate:
                        c_name = track.codec_name.lower()
                        ch = track.channels or 2
                        if c_name == "flac":
                            orig_bitrate = 350000 * ch
                        elif c_name == "truehd":
                            orig_bitrate = 3000000 if ch <= 6 else 5000000
                        elif "pcm" in c_name:
                            orig_bitrate = 768000 * ch
                        elif track.is_dts_hd_ma:
                            orig_bitrate = 3500000
                        else:
                            orig_bitrate = 1536000
                    size_diff -= int((orig_bitrate * media_file.duration) / 8)
                    size_diff += int((target_bitrate * media_file.duration) / 8)
            elif is_external and track.bit_rate:
                size_diff += int((track.bit_rate * media_file.duration) / 8)

        return max(0, total_size + size_diff)

    @staticmethod
    def build_fallback_chains(media_file: MediaFile, convert_audio: bool) -> dict[int, list[dict]]:
        """Map enabled HD audio output indices to their ordered fallback codec chains."""
        chains: dict[int, list[dict]] = {}
        if not convert_audio:
            return chains
        a_out_idx = 0
        for track in media_file.tracks:
            if not track.enabled:
                continue
            if track.codec_type == "audio":
                if track.codec_name.lower() in MediaConverter.HD_CODECS:
                    chains[a_out_idx] = MediaConverter.get_audio_fallback_chain(track)
                a_out_idx += 1
        return chains

    # Failures where trying another audio codec cannot help: storage/network/
    # permission problems must surface as themselves, not be masked by (or
    # retried as) a codec fallback.
    _NON_CODEC_FAILURE_MARKERS = (
        "no space left",
        "permission denied",
        "read-only file system",
        "input/output error",
        "resource temporarily unavailable",
        "stale file handle",
        "stale nfs",
        "host is down",
        "broken pipe",
        "connection reset",
        "connection timed out",
        "network is down",
        "network unreachable",
        "disk quota exceeded",
        "file too large",
        "no such file or directory",
        "is a directory",
    )

    @staticmethod
    def is_codec_fallback_worthy(returncode: int, output_lines) -> bool:
        """True when an ffmpeg failure might be fixed by the next codec attempt.

        I/O, permission, and capacity failures (including SMB EIO, rc 251/-5)
        are never codec problems. Anything else (encoder/muxer rejection,
        unknown failure) may advance the fallback chain.
        """
        if returncode in (251, -5):
            return False
        text = "\n".join(output_lines).lower()
        return not any(marker in text for marker in MediaConverter._NON_CODEC_FAILURE_MARKERS)

    @staticmethod
    def track_warnings(media_file: MediaFile) -> list:
        """Warnings for enabled tracks that cannot be carried into MKV as-is."""
        warnings = []
        for track in media_file.tracks:
            if not track.enabled:
                continue
            if track.codec_type == "subtitle" and track.codec_name.lower() in (
                "mov_text",
                "tx3g",
            ):
                warnings.append(
                    f"Subtitle track {track.index} ({track.codec_name}) cannot be "
                    "stream-copied into MKV; it will be converted to SRT."
                )
            elif track.codec_type not in ("video", "audio", "subtitle"):
                warnings.append(
                    f"Track {track.index} ({track.codec_type}/{track.codec_name}) "
                    "is not a video/audio/subtitle stream; it may not be carried "
                    "into the MKV output."
                )
        return warnings

    @staticmethod
    def convert(
        media_file: MediaFile,
        output_path: str,
        convert_audio: bool = False,
        codec_overrides: Optional[dict] = None,
        progress_callback=None,
    ):
        """
        Executes the conversion. Returns the process object so it can be managed.
        codec_overrides: see build_ffmpeg_command.
        """
        cmd = MediaConverter.build_ffmpeg_command(
            media_file, output_path, convert_audio=convert_audio,
            codec_overrides=codec_overrides
        )
        cmd.insert(1, "-progress")
        cmd.insert(2, "-")

        process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,  # Line buffered
        )
        return process

    @staticmethod
    def run_with_fallback(
        media_file: MediaFile,
        staging_path: str,
        convert_audio: bool = False,
        is_cancelled: Optional[Callable[[], bool]] = None,
        on_attempt_start: Optional[Callable[[Optional[dict], list, str], None]] = None,
        on_process_started: Optional[Callable[[subprocess.Popen], None]] = None,
        on_line: Optional[Callable[[str], None]] = None,
        on_attempt_failed: Optional[Callable[[str, int, Optional[str]], None]] = None,
        on_attempt_succeeded: Optional[Callable[[str], None]] = None,
    ) -> tuple[bool, int, list, bool]:
        """
        Run conversion with automatic HD audio codec fallback and staging cleanup.

        Returns (success, returncode, last_cmd, cancelled).
        """
        chains = MediaConverter.build_fallback_chains(media_file, convert_audio)
        chain_pos = {idx: 0 for idx in chains}
        last_cmd: list = []

        def _cleanup_staging() -> None:
            if os.path.exists(staging_path):
                try:
                    os.remove(staging_path)
                except OSError:
                    pass

        def _stop_process(proc: Optional[subprocess.Popen]) -> None:
            if proc is None:
                return
            try:
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        try:
                            proc.wait(timeout=2.0)
                        except Exception:
                            pass
            finally:
                close_fn = getattr(proc.stdout, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except OSError:
                        pass

        active_process: Optional[subprocess.Popen] = None
        try:
            while True:
                if is_cancelled and is_cancelled():
                    _cleanup_staging()
                    return False, -1, last_cmd, True

                codec_overrides = (
                    {idx: chains[idx][chain_pos[idx]] for idx in chain_pos} if chain_pos else None
                )
                if codec_overrides:
                    labels = [v["label"] for v in codec_overrides.values()]
                    label = " + ".join(dict.fromkeys(labels))
                else:
                    label = "copy"

                last_cmd = MediaConverter.build_ffmpeg_command(
                    media_file,
                    staging_path,
                    convert_audio=convert_audio,
                    codec_overrides=codec_overrides,
                )

                if on_attempt_start:
                    on_attempt_start(codec_overrides, last_cmd, label)

                active_process = MediaConverter.convert(
                    media_file,
                    staging_path,
                    convert_audio=convert_audio,
                    codec_overrides=codec_overrides,
                )
                if on_process_started:
                    on_process_started(active_process)

                attempt_lines: list[str] = []
                max_out_time_us = 0.0
                if active_process.stdout is not None:
                    for line in active_process.stdout:
                        if is_cancelled and is_cancelled():
                            break
                        attempt_lines.append(line)
                        if len(attempt_lines) > 200:
                            attempt_lines = attempt_lines[-200:]
                        stripped = line.strip()
                        for prefix in ("out_time_us=", "out_time_ms="):
                            if stripped.startswith(prefix):
                                try:
                                    max_out_time_us = max(
                                        max_out_time_us, float(stripped[len(prefix):])
                                    )
                                except ValueError:
                                    pass
                        if on_line:
                            on_line(line)

                if is_cancelled and is_cancelled():
                    _stop_process(active_process)
                    active_process = None
                    _cleanup_staging()
                    return False, -1, last_cmd, True

                active_process.wait()
                returncode = active_process.returncode
                close_fn = getattr(active_process.stdout, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except OSError:
                        pass
                active_process = None

                if returncode == 0:
                    # Defence in depth: rc=0 is not proof of a complete output
                    # (e.g. ffmpeg stopped early). Never hand a missing, empty,
                    # or obviously truncated staging file to finalize/overwrite.
                    sanity_error = None
                    try:
                        staging_size = os.path.getsize(staging_path)
                    except OSError:
                        staging_size = 0
                    if staging_size <= 0:
                        sanity_error = "ffmpeg exited 0 but produced no output"
                    elif (
                        media_file.duration >= 30.0
                        and max_out_time_us > 0
                        and max_out_time_us / 1_000_000.0 < media_file.duration * 0.5
                    ):
                        sanity_error = (
                            "ffmpeg exited 0 but output appears truncated "
                            f"({max_out_time_us / 1_000_000.0:.1f}s of "
                            f"{media_file.duration:.1f}s)"
                        )
                    if sanity_error is None:
                        if on_attempt_succeeded:
                            on_attempt_succeeded(label)
                        return True, 0, last_cmd, False
                    if on_line:
                        on_line(f"Error: {sanity_error}; refusing to finalize.\n")
                    if on_attempt_failed:
                        on_attempt_failed(label, returncode, None)
                    _cleanup_staging()
                    return False, 1, last_cmd, False

                advanced = False
                if not MediaConverter.is_codec_fallback_worthy(returncode, attempt_lines):
                    if on_attempt_failed:
                        on_attempt_failed(label, returncode, None)
                    _cleanup_staging()
                    return False, returncode, last_cmd, False
                next_labels: list[str] = []
                for idx in list(chain_pos.keys()):
                    chain = chains[idx]
                    if chain_pos[idx] + 1 < len(chain):
                        chain_pos[idx] += 1
                        advanced = True
                        next_labels.append(chain[chain_pos[idx]]["label"])

                next_label = " + ".join(dict.fromkeys(next_labels)) if next_labels else None
                if on_attempt_failed:
                    on_attempt_failed(label, returncode, next_label)

                _cleanup_staging()
                if not advanced:
                    return False, returncode, last_cmd, False
        except BaseException:
            _stop_process(active_process)
            _cleanup_staging()
            raise
