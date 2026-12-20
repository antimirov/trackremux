"""
AppConfig — persistent language profile and preference storage.

File location: ~/.config/trackremux/config.toml (XDG Base Directory compliant).
A missing file means defaults (first run); callers that explicitly asked
for a profile pass ``require_exists=True`` so a missing file is an error
instead of silently doing nothing. A malformed file — unknown keys,
invalid values, invalid languages — sets ``load_error`` naming the key,
and ``save()`` refuses to overwrite it. Saving merges into the existing
file, preserving comments and unrelated content.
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

from .languages import normalize_language_tag, validate_language_values

if TYPE_CHECKING:
    from .models import MediaFile, Track


def _xdg_config_home(env: Optional[dict] = None) -> str:
    """Absolute XDG config home. Per the XDG spec, a relative or empty
    XDG_CONFIG_HOME is invalid and must be ignored — honouring it would
    write config into whatever the current working directory happens
    to be."""
    environ = os.environ if env is None else env
    raw = environ.get("XDG_CONFIG_HOME", "")
    if raw and os.path.isabs(raw):
        return raw
    return os.path.expanduser("~/.config")


CONFIG_DIR = os.path.join(_xdg_config_home(), "trackremux")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.toml")

_KNOWN_KEYS = {
    "keep_langs",
    "discard_langs",
    "prefer_ac3_over_hd",
    "prefer_ac3_over_dts",  # legacy alias
    "discard_commentaries",
    "discard_descriptions",
    "discard_sdh",
}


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
    source_exists: bool = field(default=False, repr=False, compare=False)

    # ------------------------------------------------------------------ #
    # Persistence                                                          #
    # ------------------------------------------------------------------ #

    @classmethod
    def load(
        cls, path: Optional[str] = None, *, require_exists: bool = False
    ) -> "AppConfig":
        """Load config from disk.

        Missing file → defaults, unless ``require_exists`` (the user
        explicitly asked for this profile), in which case ``load_error``
        names the missing path instead of silently applying nothing.
        Parse/validation failures set ``load_error``.
        """
        target = path or CONFIG_PATH
        if not os.path.exists(target):
            cfg = cls()
            if require_exists:
                cfg.load_error = f"Config file not found: {target}"
            return cfg
        try:
            cfg = cls._parse_toml(target)
            cfg.source_exists = True
            return cfg
        except Exception as exc:
            cfg = cls()
            cfg.load_error = str(exc)
            cfg.source_exists = True
            return cfg

    def validate(self) -> None:
        """Normalize + validate language lists in place.

        Raises ValueError naming the field and value, so an invalid
        keep list can never silently mean "drop every track".
        """
        self.keep_langs = validate_language_values(self.keep_langs, "keep_langs")
        self.discard_langs = validate_language_values(
            self.discard_langs, "discard_langs"
        )

    def save(self, path: Optional[str] = None) -> None:
        """Write config atomically to disk (creates parent dirs as needed).

        If a config file already exists it is merged into: comments,
        unknown sections, and unrelated lines are preserved, and only
        the known preference values are updated in place. An existing
        file that does not parse/validate is never overwritten — fix
        or remove it first (the error names the problem).
        """
        target = path or CONFIG_PATH
        self.validate()
        values = [
            ("keep_langs", _fmt_list(self.keep_langs)),
            ("discard_langs", _fmt_list(self.discard_langs)),
            ("prefer_ac3_over_hd", str(self.prefer_ac3_over_hd).lower()),
            ("discard_commentaries", str(self.discard_commentaries).lower()),
            ("discard_descriptions", str(self.discard_descriptions).lower()),
            ("discard_sdh", str(self.discard_sdh).lower()),
        ]
        if os.path.exists(target):
            try:
                self._parse_toml(target)
            except Exception as exc:
                raise ValueError(
                    f"Refusing to overwrite config '{target}': {exc} "
                    "Fix or remove the file first."
                ) from exc
            with open(target, encoding="utf-8") as fh:
                lines = _merge_config_lines(fh.read(), values)
        else:
            lines = ["[preferences]\n"] + [f"{k} = {v}\n" for k, v in values]
        parent = os.path.dirname(os.path.abspath(target))
        if parent:
            os.makedirs(parent, exist_ok=True)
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
        self.source_exists = True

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
        audio_tracks = [t for t in media_file.tracks if t.codec_type == "audio"]
        discard = {self._normalize_lang(x) for x in self.discard_langs if x.strip()}
        for t in media_file.tracks:
            if t.codec_type == "video":
                continue

            lang = self._normalize_lang(t.display_language)
            decision = self._should_keep(lang)
            target_enabled = decision if decision is not None else t.enabled

            # Never let a keep list silently drop the sole/main audio
            # track just because its language is unknown ("und"): that
            # produces a silent file. Explicitly discarding "und", or
            # the commentary/description rules below, still applies.
            if (
                not target_enabled
                and lang == "und"
                and t.codec_type == "audio"
                and "und" not in discard
                and (len(audio_tracks) == 1 or t.is_default)
            ):
                target_enabled = True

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
            for _lang, tracks in enabled_audio_by_lang.items():
                has_default_ac3 = any(
                    t.codec_name.lower() == "ac3" and t.is_default for t in tracks
                )
                if has_default_ac3:
                    for t in tracks:
                        if t.codec_name.lower() in MediaConverter.HD_CODECS:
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
        return normalize_language_tag(lang or "")

    def _should_keep(self, lang: str) -> Optional[bool]:
        """Return True/False if the lang is covered by a rule, None otherwise.

        Discard wins over keep: an explicit discard (e.g. CLI
        ``--discard-langs`` layered over a profile that keeps the
        language) must not be silently overridden by the keep list.
        """
        norm_lang = self._normalize_lang(lang)
        keep = {self._normalize_lang(x) for x in self.keep_langs if x.strip()}
        discard = {self._normalize_lang(x) for x in self.discard_langs if x.strip()}
        if discard and norm_lang in discard:
            return False
        if keep and norm_lang in keep:
            return True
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
            if "preferences" in data:
                unknown_top = sorted(set(data) - {"preferences"})
                if unknown_top:
                    raise ValueError(
                        f"Unknown key(s) in config.toml: {', '.join(unknown_top)} "
                        "(preferences belong under [preferences])"
                    )
                prefs = data["preferences"]
            else:
                prefs = data
            if not isinstance(prefs, dict):
                raise ValueError("Invalid [preferences] section in config.toml")
            unknown = sorted(set(prefs) - _KNOWN_KEYS)
            if unknown:
                raise ValueError(
                    f"Unknown key(s) in config.toml [preferences]: "
                    f"{', '.join(unknown)} (known: {', '.join(sorted(_KNOWN_KEYS))})"
                )

            def _req_list(key: str) -> List[str]:
                val = prefs.get(key, [])
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    raise ValueError(f"Expected list of strings for '{key}' in config.toml")
                return validate_language_values(val, key)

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
        with open(path, encoding="utf-8") as tf:
            for raw_line in tf:
                line = _strip_toml_comment(raw_line).strip()
                if not line:
                    continue
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1].strip()
                    if section != "preferences":
                        raise ValueError(
                            f"Unknown section '[{section}]' in config.toml "
                            "(only [preferences] is supported)"
                        )
                    continue
                if "=" not in line:
                    raise ValueError(f"Invalid line in config.toml: {line!r}")
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip()
                if key not in _KNOWN_KEYS:
                    raise ValueError(
                        f"Unknown key '{key}' in config.toml [preferences] "
                        f"(known: {', '.join(sorted(_KNOWN_KEYS))})"
                    )
                if key in ("keep_langs", "discard_langs"):
                    setattr(
                        cfg, key,
                        validate_language_values(_parse_string_list(val), key),
                    )
                else:
                    if val.lower() not in ("true", "false"):
                        raise ValueError(
                            f"Expected boolean for '{key}' in config.toml, got: {val}"
                        )
                    attr = (
                        "prefer_ac3_over_hd"
                        if key in ("prefer_ac3_over_hd", "prefer_ac3_over_dts")
                        else key
                    )
                    setattr(cfg, attr, val.lower() == "true")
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


def _comment_suffix(line: str) -> str:
    """Return the trailing ``# comment`` of a TOML line, or ''."""
    stripped = _strip_toml_comment(line)
    if len(stripped) < len(line):
        return " " + line[len(stripped):].strip()
    return ""


def _merge_config_lines(text: str, values: list) -> List[str]:
    """Update known preference values in existing config text in place.

    Comments, blank lines, and unrelated lines are preserved verbatim;
    missing keys are appended at the end of the [preferences] section
    (or of the file for section-less legacy configs). Multi-line array
    values are replaced as a unit.
    """
    pending = dict(values)
    out: List[str] = []
    lines = text.splitlines(keepends=True)
    in_preferences = True  # section-less legacy config
    seen_section = False
    prefs_end_idx: Optional[int] = None  # insertion point for missing keys
    i = 0
    while i < len(lines):
        raw = lines[i]
        line = _strip_toml_comment(raw).strip()
        if line.startswith("[") and line.endswith("]"):
            if in_preferences and prefs_end_idx is None and seen_section:
                prefs_end_idx = len(out)
            seen_section = True
            in_preferences = line[1:-1].strip() == "preferences"
            out.append(raw)
            i += 1
            continue
        key = line.partition("=")[0].strip() if "=" in line else ""
        # Legacy alias is rewritten under its canonical name.
        canonical = "prefer_ac3_over_hd" if key == "prefer_ac3_over_dts" else key
        if in_preferences and canonical in pending:
            # Consume a multi-line array value as one unit.
            comment = _comment_suffix(raw)
            depth = line.count("[") - line.count("]")
            i += 1
            while depth > 0 and i < len(lines):
                cont = _strip_toml_comment(lines[i])
                depth += cont.count("[") - cont.count("]")
                comment = comment or _comment_suffix(lines[i])
                i += 1
            out.append(f"{canonical} = {pending.pop(canonical)}{comment}\n")
            continue
        out.append(raw)
        i += 1

    if pending:
        missing = [f"{k} = {v}\n" for k, v in values if k in pending]
        if not seen_section:
            # Section-less legacy config: keys live at top level.
            if out and not out[-1].endswith("\n"):
                out[-1] += "\n"
            out.extend(missing)
        elif prefs_end_idx is not None:
            out[prefs_end_idx:prefs_end_idx] = missing
        else:
            if out and not out[-1].endswith("\n"):
                out[-1] += "\n"
            out.extend(missing)
    return out
