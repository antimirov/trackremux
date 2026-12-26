"""
AppConfig — persistent language profile and preference storage.

File location: ~/.config/trackremux/config.toml (XDG Base Directory compliant).
Falls back gracefully if the file is missing or malformed.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, List, Optional

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 fallback
    tomllib: Any = None

from .languages import LANGUAGE_MAP

if TYPE_CHECKING:
    from .models import MediaFile, Track

CONFIG_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "trackremux",
)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.toml")


@dataclass
class AppConfig:
    """Persistent user preferences loaded from TOML config file."""

    keep_langs: List[str] = field(default_factory=list)
    discard_langs: List[str] = field(default_factory=list)
    prefer_ac3_over_hd: bool = False
    discard_commentaries: bool = False
    discard_descriptions: bool = False
    discard_sdh: bool = False
    load_error: Optional[str] = field(default=None, repr=False, compare=False)

    # ------------------------------------------------------------------ #
    # Persistence                                                          #
    # ------------------------------------------------------------------ #

    @classmethod
    def load(cls, path: Optional[str] = None) -> "AppConfig":
        """Load config from disk. Returns defaults (with load_error set on parse failure)."""
        target = path or CONFIG_PATH
        if not os.path.exists(target):
            return cls()
        try:
            return cls._parse_toml(target)
        except Exception as exc:
            cfg = cls()
            cfg.load_error = str(exc)
            return cfg

    def save(self, path: Optional[str] = None) -> None:
        """Write config atomically to disk (creates parent dirs as needed)."""
        target = path or CONFIG_PATH
        parent = os.path.dirname(os.path.abspath(target))
        if parent:
            os.makedirs(parent, exist_ok=True)
        lines = [
            "[preferences]\n",
            f"keep_langs = {_fmt_list(self.keep_langs)}\n",
            f"discard_langs = {_fmt_list(self.discard_langs)}\n",
            f"prefer_ac3_over_hd = {str(self.prefer_ac3_over_hd).lower()}\n",
            f"discard_commentaries = {str(self.discard_commentaries).lower()}\n",
            f"discard_descriptions = {str(self.discard_descriptions).lower()}\n",
            f"discard_sdh = {str(self.discard_sdh).lower()}\n",
        ]
        temp_path = ""
        replaced = False
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent or ".",
                prefix=".config_",
                suffix=".tmp",
                delete=False,
            ) as fh:
                temp_path = fh.name
                fh.writelines(lines)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_path, target)
            replaced = True
        finally:
            if not replaced and temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
        self.load_error = None

    @property
    def exists(self) -> bool:
        """True if a config file already lives on disk."""
        return os.path.exists(CONFIG_PATH)

    # ------------------------------------------------------------------ #
    # Profile application                                                  #
    # ------------------------------------------------------------------ #

    def get_target_states_by_id(self, media_file: "MediaFile") -> dict[int, bool]:
        """Calculate desired enabled state keyed by track object identity (id(track))."""
        states: dict[int, bool] = {}
        for t in media_file.tracks:
            if t.codec_type == "video":
                continue

            lang = self._normalize_lang(t.display_language)
            decision = self._should_keep(lang)
            target_enabled = decision if decision is not None else t.enabled

            if self.discard_commentaries and t.is_commentary:
                target_enabled = False
            if self.discard_descriptions and t.codec_type == "audio" and t.is_description:
                target_enabled = False
            if self.discard_sdh and t.codec_type == "subtitle" and t.is_sdh:
                target_enabled = False

            states[id(t)] = target_enabled

        if self.prefer_ac3_over_hd:
            from collections import defaultdict
            enabled_audio_by_lang: dict[str, list[Track]] = defaultdict(list)
            for t in media_file.tracks:
                if t.codec_type == "audio" and states.get(id(t), t.enabled):
                    norm_lang = self._normalize_lang(t.display_language)
                    enabled_audio_by_lang[norm_lang].append(t)

            from .converter import MediaConverter
            for lang_code, tracks in enabled_audio_by_lang.items():
                if lang_code == "und":
                    continue
                has_ac3_compat = any(
                    t.codec_name.lower() in ("ac3", "eac3")
                    and not t.is_commentary
                    and not t.is_description
                    for t in tracks
                )
                if has_ac3_compat:
                    for t in tracks:
                        if (
                            t.codec_name.lower() in MediaConverter.HD_CODECS
                            and not t.is_commentary
                            and not t.is_description
                        ):
                            states[id(t)] = False
        return states

    def get_target_states(self, media_file: "MediaFile") -> dict[int, bool]:
        """Calculate desired enabled state keyed by stream index (internal tracks take priority)."""
        by_id = self.get_target_states_by_id(media_file)
        states: dict[int, bool] = {}
        for t in media_file.tracks:
            if id(t) in by_id and (t.source_path is None or t.index not in states):
                states[t.index] = by_id[id(t)]
        return states

    def matches(self, media_file: "MediaFile") -> List["Track"]:
        """
        Returns non-video tracks whose enabled state would *change* if the
        profile were applied. Empty list → profile has nothing to do here.
        """
        candidates = []
        states = self.get_target_states_by_id(media_file)
        for t in media_file.tracks:
            if id(t) in states and t.enabled != states[id(t)]:
                candidates.append(t)
        return candidates

    def apply_to(self, media_file: "MediaFile") -> None:
        """Toggle tracks on/off according to saved preferences."""
        states = self.get_target_states_by_id(media_file)
        for t in media_file.tracks:
            if id(t) in states:
                t.enabled = states[id(t)]

    @staticmethod
    def _normalize_lang(lang: str) -> str:
        norm = (lang or "").strip().lower()
        return LANGUAGE_MAP.get(norm, norm)

    def _should_keep(self, lang: str) -> Optional[bool]:
        """Return True/False if the lang is covered by a rule, None otherwise."""
        norm_lang = self._normalize_lang(lang)
        keep = {self._normalize_lang(x) for x in self.keep_langs if x.strip()}
        discard = {self._normalize_lang(x) for x in self.discard_langs if x.strip()}
        if keep and norm_lang in keep:
            return True
        if discard and norm_lang in discard:
            return False
        # If keep list has entries and this lang is NOT in it → discard
        if keep:
            return False
        return None

    # ------------------------------------------------------------------ #
    # TOML parsing                                                         #
    # ------------------------------------------------------------------ #

    @classmethod
    def _parse_toml(cls, path: str) -> "AppConfig":
        if tomllib is not None:
            with open(path, "rb") as fh:
                data = tomllib.load(fh)
            prefs = data.get("preferences", data)
            if not isinstance(prefs, dict):
                raise ValueError("Invalid [preferences] section in config.toml")

            def _req_list(key: str) -> List[str]:
                val = prefs.get(key, [])
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    raise ValueError(f"Expected list of strings for '{key}' in config.toml")
                return list(val)

            def _req_bool(key: str, fallback_key: Optional[str] = None) -> bool:
                val = prefs.get(key, prefs.get(fallback_key, False) if fallback_key else False)
                if not isinstance(val, bool):
                    raise ValueError(f"Expected boolean for '{key}' in config.toml")
                return val

            return cls(
                keep_langs=_req_list("keep_langs"),
                discard_langs=_req_list("discard_langs"),
                prefer_ac3_over_hd=_req_bool("prefer_ac3_over_hd", "prefer_ac3_over_dts"),
                discard_commentaries=_req_bool("discard_commentaries"),
                discard_descriptions=_req_bool("discard_descriptions"),
                discard_sdh=_req_bool("discard_sdh"),
            )

        cfg = cls()
        in_preferences = True
        with open(path, encoding="utf-8") as tf:
            for raw_line in tf:
                line = _strip_toml_comment(raw_line).strip()
                if not line:
                    continue
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1].strip()
                    in_preferences = section == "preferences"
                    continue
                if not in_preferences or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip()
                if key == "keep_langs":
                    cfg.keep_langs = _parse_string_list(val)
                elif key == "discard_langs":
                    cfg.discard_langs = _parse_string_list(val)
                elif key in ("prefer_ac3_over_hd", "prefer_ac3_over_dts"):
                    cfg.prefer_ac3_over_hd = val.lower() == "true"
                elif key == "discard_commentaries":
                    cfg.discard_commentaries = val.lower() == "true"
                elif key == "discard_descriptions":
                    cfg.discard_descriptions = val.lower() == "true"
                elif key == "discard_sdh":
                    cfg.discard_sdh = val.lower() == "true"
        return cfg


# ------------------------------------------------------------------ #
# TOML helpers                                                         #
# ------------------------------------------------------------------ #


def _strip_toml_comment(line: str) -> str:
    in_quote: Optional[str] = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote == '"':
            escaped = True
            continue
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == "#" and in_quote is None:
            return line[:idx]
    return line


def _parse_string_list(val: str) -> List[str]:
    """Parse a TOML inline array of strings like [\"eng\", \"nld\"]."""
    val = val.strip()
    if not (val.startswith("[") and val.endswith("]")):
        raise ValueError(f"Expected TOML array, got: {val}")
    try:
        parsed = json.loads(val)
        if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
            return list(parsed)
    except json.JSONDecodeError:
        pass
    inner = val[1:-1]
    result: List[str] = []
    i = 0
    n = len(inner)
    while i < n:
        while i < n and inner[i] in " \t,":
            i += 1
        if i >= n:
            break
        quote = inner[i]
        if quote in ('"', "'"):
            i += 1
            buf: List[str] = []
            while i < n and inner[i] != quote:
                if inner[i] == "\\" and quote == '"' and i + 1 < n:
                    i += 1
                buf.append(inner[i])
                i += 1
            i += 1
            item = "".join(buf)
            if item:
                result.append(item)
        else:
            start = i
            while i < n and inner[i] != ",":
                i += 1
            item = inner[start:i].strip()
            if item:
                result.append(item)
    return result


def _fmt_list(lst: List[str]) -> str:
    """Format a Python list as a TOML inline array with proper escaping."""
    inner = ", ".join(json.dumps(str(s), ensure_ascii=False) for s in lst)
    return f"[{inner}]"
