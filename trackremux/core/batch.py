import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List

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
        re.compile(r"(.*?)[ ._-]+S(\d+)E(\d+)", re.IGNORECASE),  # Name S01E01
        re.compile(
            r"(.*?)[ ._-]+(\d{1,2})x(\d{1,2})(?!\d)", re.IGNORECASE
        ),  # Name 01x01 (max 2 digits to avoid 1920x1080)
        re.compile(r"(.*?)[ ._-]+Ep?(\d+)", re.IGNORECASE),  # Name Ep01
        # Anime-style: Name 02 (2-digit number followed by space, bracket, 'Dir', 'v', or end)
        re.compile(r"(.*?)[ ._-]+(\d{2})(?:[ ._\[v]|Dir|$)", re.IGNORECASE),  # Name 02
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
                        # Normalize series name
                        series_name = m.group(1).strip().replace(".", " ").replace("_", " ").title()
                        # Only patterns 0-1 (S01E01, 01x01) have season in group(2)
                        # Pattern 2 (Ep01) and 3 (anime) have episode number in group(2)
                        if len(m.groups()) >= 2 and pat_idx <= 1:
                            # Pattern 0 (S01E01) or Pattern 1 (01x01) - group(2) is season
                            season = m.group(2)
                            try:
                                season_num = int(season)
                                key = f"{series_name} - Season {season_num}"
                            except Exception:
                                key = series_name
                        else:
                            # Pattern 2 (Ep01) or Pattern 3 (anime) - no season, just series name
                            key = series_name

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
    def _match_score(template_track, target_track) -> int:
        """Stable-identity score for pairing a template track with a target track.

        Language is the strongest signal (it survives stream reordering
        between episodes), then codec/channels, then stream index as a
        tie-breaker for otherwise identical tracks. A language *edit* on
        the template still matches via codec+channels+index when no target
        track carries the edited language.
        """
        if template_track.codec_type != target_track.codec_type:
            return -1
        score = 0
        if template_track.display_language.lower() == target_track.display_language.lower():
            score += 4
        if template_track.codec_name.lower() == target_track.codec_name.lower():
            score += 2
        if template_track.channels is not None and template_track.channels == target_track.channels:
            score += 1
        if template_track.index == target_track.index:
            score += 1
        if template_track.is_commentary == target_track.is_commentary:
            score += 1
        if template_track.is_sdh == target_track.is_sdh:
            score += 1
        return score

    @classmethod
    def _pair_tracks(cls, template_tracks, target_tracks, *, require_language=False):
        """Greedily pair template tracks to unused target tracks by identity.

        Returns (pairs, unmatched_template, unmatched_target) where pairs
        preserves template order.
        """
        pairs = []
        unmatched_template = []
        used = set()
        for tmpl in template_tracks:
            best = None
            best_score = -1
            for cand in target_tracks:
                if id(cand) in used:
                    continue
                if require_language and (
                    tmpl.display_language.lower() != cand.display_language.lower()
                ):
                    continue
                score = cls._match_score(tmpl, cand)
                if score > best_score:
                    best, best_score = cand, score
            if best is None or best_score < 0:
                unmatched_template.append(tmpl)
            else:
                used.add(id(best))
                pairs.append((tmpl, best))
        unmatched_target = [t for t in target_tracks if id(t) not in used]
        return pairs, unmatched_template, unmatched_target

    @classmethod
    def apply_template(
        cls,
        template_media: MediaFile,
        target_file: MediaFile,
        *,
        copy_titles: bool = False,
        copy_external: bool = True,
    ) -> list:
        """
        Apply track selection, ordering, and language edits from
        template_media onto target_file without clobbering target stream
        stats tags.

        Internal tracks are paired by stable identity (language/codec/
        channels, index as tie-breaker), not by list position, so a target
        whose streams are not in template order still gets the right
        settings. Target tracks with no template counterpart are disabled
        (never silently left enabled), unless the template has no tracks
        of that type at all.

        External/donor tracks are never copied verbatim to another episode
        (episode 1's subtitle/donor file is wrong content for episode 2).
        Instead, when copy_external is set, the template external tracks'
        enabled/language state is transferred onto the target's *own*
        external tracks (discovered per episode) paired by identity.
        Returns the template external tracks that had no counterpart on
        the target, so callers can warn instead of silently dropping them.
        """
        tmpl_internal = [t for t in template_media.tracks if t.source_path is None]
        tmpl_external = (
            [t for t in template_media.tracks if t.source_path is not None]
            if copy_external
            else []
        )
        target_internal = [t for t in target_file.tracks if t.source_path is None]
        target_external = [t for t in target_file.tracks if t.source_path is not None]

        pairs, _unmatched_tmpl, extra_target = cls._pair_tracks(tmpl_internal, target_internal)
        reordered = []
        for tmpl, t_track in pairs:
            t_track.enabled = tmpl.enabled
            t_track.language = tmpl.language
            if copy_titles and "title" in tmpl.tags:
                t_track.tags = dict(t_track.tags)
                t_track.tags["title"] = tmpl.tags["title"]
            reordered.append(t_track)

        tmpl_types = {t.codec_type for t in tmpl_internal}
        for t_track in sorted(extra_target, key=lambda tr: tr.index):
            if t_track.codec_type in tmpl_types:
                t_track.enabled = False
            reordered.append(t_track)

        dropped_external = []
        if tmpl_external:
            # External state only transfers to a same-language counterpart:
            # enabling episode 2's English subtitle because episode 1's
            # Ukrainian one was enabled would be wrong content, wrong state.
            ext_pairs, dropped_external, extra_external = cls._pair_tracks(
                tmpl_external, target_external, require_language=True
            )
            for tmpl, t_track in ext_pairs:
                t_track.enabled = tmpl.enabled
                t_track.language = tmpl.language
                if copy_titles and "title" in tmpl.tags:
                    t_track.tags = dict(t_track.tags)
                    t_track.tags["title"] = tmpl.tags["title"]
                reordered.append(t_track)
            # Target externals with no template counterpart keep their
            # current state (discovered disabled, or explicitly enabled by
            # the caller before applying the template).
            reordered.extend(extra_external)
        else:
            reordered.extend(target_external)

        target_file.tracks = reordered
        return dropped_external
