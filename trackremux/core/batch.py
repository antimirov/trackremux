import copy
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .models import MediaFile


@dataclass
class BatchGroup:
    name: str  # e.g. "Series S01"
    files: List[MediaFile] = field(default_factory=list)
    fingerprint: str = ""

    @property
    def count(self) -> int:
        return len(self.files)

    @property
    def display_fingerprint(self) -> str:
        """Extracts the language summary from the fingerprint."""
        # Signature: V:1|A:4(rus,rus,eng,jpn)|S:0()
        import re
        m = re.findall(r"\((.*?)\)", self.fingerprint)
        if m:
            # Result: (rus,rus,eng,jpn), ()
            # Join non-empty ones
            langs = [x for x in m if x]
            if langs:
                return f"({', '.join(langs)})"
        return ""


class BatchDetector:
    # Regex patterns to detect series/season info
    # 1. S01E01 style
    # 2. 01x01 style
    # 3. Ep01 style
    # 4. Anime-style bare episode number (Name 02)
    PATTERNS = [
        re.compile(r"(?:(.*?)[ ._-]+)?S(\d+)[ ._-]*E(\d+)", re.IGNORECASE),  # Name S01E01 / S01.E01
        re.compile(
            r"(.*?)[ ._-]+(\d{1,2})x(\d{1,2})(?!\d)", re.IGNORECASE
        ),  # Name 01x01 (max 2 digits to avoid 1920x1080)
        re.compile(r"(.*?)[ ._-]+Ep?(\d+)", re.IGNORECASE),  # Name Ep01
        # Anime-style: Name 02 / Name 105 (2-3 digit number, excluding 4-digit years and 720p)
        re.compile(
            r"(.*?)[ ._-]+(\d{2,3})(?!\d|p\b)(?:[ ._\[v]|Dir|$)", re.IGNORECASE
        ),  # Name 02 / Name 105
    ]

    @staticmethod
    def get_fingerprint(media: MediaFile) -> str:
        """
        Generates a unique signature for the file's structure.
        Format: "V:1|A:3(eng,jpn,und)|S:2(eng,rus)"
        """
        # Count tracks by type
        v_tracks = media.video_tracks
        a_tracks = media.audio_tracks
        s_tracks = media.subtitle_tracks

        # Language order is preserved for strict mapping.
        # Changing order would break batch logic for mismatched files.

        a_parts = []
        for t in a_tracks:
            ch = t.channels if t.channels is not None else "?"
            a_parts.append(f"{t.display_language}:{t.codec_name}:{ch}")
        a_langs = ",".join(a_parts)

        s_langs = ",".join([f"{t.display_language}:{t.codec_name}" for t in s_tracks])

        # Fingerprint consists of track count and detailed stream attributes.
        return f"V:{len(v_tracks)}|A:{len(a_tracks)}({a_langs})|S:{len(s_tracks)}({s_langs})"

    @classmethod
    def detect_groups(cls, files: List[MediaFile]) -> List[BatchGroup]:
        """
        Scans a list of files and returns valid batches.
        A valid batch must:
        1. Have >= 2 files
        2. Share the same structural fingerprint
        3. Match a series regex pattern OR be very similar in naming (TODO?)
           Grouping relies on regex patterns for the batch name.
        """
        if len(files) < 2:
            return []

        # Group by Fingerprint first
        by_fingerprint: Dict[str, List[MediaFile]] = defaultdict(list)
        for f in files:
            fp = cls.get_fingerprint(f)
            by_fingerprint[fp].append(f)

        batches = []

        # Now analyze naming within each fingerprint group
        for fp, group_files in by_fingerprint.items():

            # Fallback: group files within the same folder if structure matches.
            # Implication: The Scanner usually passes files from one folder.
            # So if they have same fingerprint in one folder, they are likely a batch.

            # Attempt to find common prefix or regex match.
            series_groups: Dict[str, BatchGroup] = {}
            fallback_group = BatchGroup(name="Misc Batch", fingerprint=fp)

            for f in group_files:
                matched = False
                for pat_idx, pat in enumerate(cls.PATTERNS):
                    m = pat.search(f.filename)
                    if m:
                        # Normalize series name (collapse dots, underscores, hyphens, and spaces)
                        raw_series = m.group(1) or ""
                        series_name = re.sub(r"[\s._-]+", " ", raw_series).strip().title()
                        # Only patterns 0-1 (S01E01, 01x01) have season in group(2)
                        # Pattern 2 (Ep01) and 3 (anime) have episode number in group(2)
                        if len(m.groups()) >= 2 and pat_idx <= 1:
                            # Pattern 0 (S01E01) or Pattern 1 (01x01) - group(2) is season
                            season = m.group(2)
                            try:
                                season_num = int(season)
                                key = (
                                    f"{series_name} - Season {season_num}"
                                    if series_name
                                    else f"Season {season_num}"
                                )
                            except Exception:
                                key = series_name or "Series"
                        else:
                            # Pattern 2 (Ep01) or Pattern 3 (anime) - no season, just series name
                            key = series_name or "Series"

                        if key not in series_groups:
                            series_groups[key] = BatchGroup(name=key, fingerprint=fp)
                        series_groups[key].files.append(f)
                        matched = True
                        break

                if not matched:
                    # Fallback logic for unmatched files.
                    # We might fail regex if it's just "01.mkv"
                    fallback_group.files.append(f)

            # Add valid groups (>= 2 files only, matching contract)
            for bg in series_groups.values():
                if bg.count >= 2:
                    batches.append(bg)

            # Evaluate remaining files for generic batching if >= 2 share a structure.
            if fallback_group.count >= 2:
                fallback_group.name = f"Generic Batch ({fallback_group.count})"
                batches.append(fallback_group)

        return batches

    @staticmethod
    def apply_template(
        template_media: MediaFile,
        target_file: MediaFile,
        *,
        copy_titles: bool = False,
        copy_title_positions: Optional[set[tuple[str, int]]] = None,
        copy_external: bool = True,
    ) -> None:
        """
        Apply track selection, ordering, language edits, and external/donor tracks
        from template_media onto target_file without clobbering target stream stats tags.
        """
        tmpl_internal = [t for t in template_media.tracks if t.source_path is None]
        tmpl_external = (
            [t for t in template_media.tracks if t.source_path is not None and t.enabled]
            if copy_external
            else []
        )
        target_internal = [t for t in target_file.tracks if t.source_path is None]
        target_existing_external = [t for t in target_file.tracks if t.source_path is not None]

        tmpl_by_type = {
            "video": [t for t in tmpl_internal if t.codec_type == "video"],
            "audio": [t for t in tmpl_internal if t.codec_type == "audio"],
            "subtitle": [t for t in tmpl_internal if t.codec_type == "subtitle"],
        }
        target_by_type = {
            "video": [t for t in target_internal if t.codec_type == "video"],
            "audio": [t for t in target_internal if t.codec_type == "audio"],
            "subtitle": [t for t in target_internal if t.codec_type == "subtitle"],
        }

        # Map each internal track to its ORIGINAL logical position (sorted by stream index),
        # so reordering tmpl_internal actually reorders target_file.tracks to match.
        tmpl_logical_pos = {}
        for ctype, tracks in tmpl_by_type.items():
            for orig_pos, t in enumerate(sorted(tracks, key=lambda tr: tr.index)):
                tmpl_logical_pos[id(t)] = (ctype, orig_pos)

        reordered = []
        used_target_ids = set()
        for tmpl in tmpl_internal:
            ctype, pos = tmpl_logical_pos[id(tmpl)]
            target_typed_list = target_by_type.get(ctype, [])
            if pos < len(target_typed_list):
                t_track = target_typed_list[pos]
                t_track.enabled = tmpl.enabled
                t_track.language = tmpl.language
                should_copy_title = (
                    (ctype, pos) in copy_title_positions
                    if copy_title_positions is not None
                    else copy_titles
                )
                if should_copy_title and "title" in tmpl.tags:
                    t_track.tags = dict(t_track.tags)
                    t_track.tags["title"] = tmpl.tags["title"]
                reordered.append(t_track)
                used_target_ids.add(id(t_track))

        # Preserve any unmatched internal target tracks without cross-type clobbering
        for t_track in target_internal:
            if id(t_track) not in used_target_ids:
                reordered.append(t_track)

        # Preserve pre-existing external tracks on target_file (unless copying template externals
        # would duplicate the same source_path/index)
        existing_ext_keys = {(t.source_path, t.index) for t in tmpl_external}
        for ext_existing in target_existing_external:
            if (ext_existing.source_path, ext_existing.index) not in existing_ext_keys:
                reordered.append(ext_existing)

        for ext_tmpl in tmpl_external:
            reordered.append(copy.deepcopy(ext_tmpl))

        target_file.tracks = reordered
