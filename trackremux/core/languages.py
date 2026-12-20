"""Language codes, aliases, and tag normalization.

Canonical codes are ISO 639-2 (bibliographic where that is what existing
profiles already store, e.g. ``fre``/``ger``/``chi``). Every alias — ISO
639-1, ISO 639-2/T, ISO 639-2/B, macrolanguage members (``nob``/``nno``
-> ``nor``), and English/native names — maps to the canonical code, so
keep/discard matching never depends on which form a file or user used.

Use :func:`normalize_language_tag` for any language value coming from a
file tag, config, or CLI flag: it case-folds, strips BCP-47 region/script
subtags (``en-US`` -> ``eng``, ``pt-BR`` -> ``por``, ``zh-Hans`` ->
``chi``), and resolves aliases. Unknown code-shaped values pass through
lowercased (``xyz`` -> ``xyz``) so unlisted-but-valid codes still match
themselves; use :func:`is_valid_language_value` to reject values that are
neither a known alias nor code-shaped (e.g. the typo ``enlish``).
"""

import re

# Format: "canonical_code": ["alias1", "alias2", ...]
LANGUAGES = {
    # European
    "alb": ["sq", "albanian", "sqi", "alb"],
    "arm": ["hy", "armenian", "hye", "arm"],
    "aze": ["az", "azerbaijani", "aze"],
    "baq": ["eu", "basque", "eus", "baq"],
    "bel": ["be", "belarusian", "bel"],
    "bos": ["bs", "bosnian", "bos"],
    "bre": ["br", "breton", "bre"],
    "bul": ["bg", "bulgarian", "bul"],
    "cat": ["ca", "catalan", "cat"],
    "cze": ["cs", "czech", "ces", "cze"],
    "dan": ["da", "danish", "dan"],
    "eng": ["en", "english", "eng"],
    "est": ["et", "estonian", "est"],
    "fao": ["fo", "faroese", "fao"],
    "fin": ["fi", "finnish", "fin"],
    "fre": ["fr", "french", "fra", "fre"],
    "geo": ["ka", "georgian", "kat", "geo"],
    "ger": ["de", "german", "deu", "ger"],
    "gle": ["ga", "irish", "gle"],
    "glg": ["gl", "galician", "glg"],
    "gre": ["el", "greek", "ell", "gre"],
    "hrv": ["hr", "croatian", "scr", "hrv"],
    "hun": ["hu", "hungarian", "hun"],
    "isl": ["is", "ice", "icelandic", "isl"],
    "ita": ["it", "italian", "ita"],
    "kaz": ["kk", "kazakh", "kaz"],
    "kir": ["ky", "kyrgyz", "kir"],
    "lat": ["la", "latin", "lat"],
    "lav": ["lv", "latvian", "lav"],
    "lit": ["lt", "lithuanian", "lit"],
    "mac": ["mk", "macedonian", "mkd", "mac"],
    "mlt": ["mt", "maltese", "mlt"],
    "nld": ["nl", "dutch", "dut", "nld", "flemish"],
    "nor": ["no", "nb", "nn", "norwegian", "nob", "nno", "nor",
            "norwegian bokmal", "norwegian nynorsk"],
    "pol": ["pl", "polish", "pol"],
    "por": ["pt", "portuguese", "por"],
    "rum": ["ro", "romanian", "ron", "rum", "moldavian"],
    "rus": ["ru", "russian", "rus", "русский"],
    "slv": ["sl", "slovenian", "slv", "slovene"],
    "spa": ["es", "spanish", "spa", "castilian"],
    "srp": ["sr", "serbian", "scc", "srp"],
    "svk": ["sk", "slo", "slovak", "svk"],
    "swe": ["sv", "swedish", "swe"],
    "tat": ["tt", "tatar", "tat"],
    "tur": ["tr", "turkish", "tur"],
    "ukr": ["uk", "ukrainian", "ukr", "українська"],
    "wel": ["cy", "welsh", "cym", "wel"],
    # Middle East / Central Asia
    "ara": ["ar", "arabic", "ara"],
    "heb": ["he", "iw", "hebrew", "heb"],
    "per": ["fa", "persian", "farsi", "fas", "per"],
    "pus": ["ps", "pashto", "pus"],
    "tgk": ["tg", "tajik", "tgk"],
    "urd": ["ur", "urdu", "urd"],
    "uzb": ["uz", "uzbek", "uzb"],
    # Asian
    "asm": ["as", "assamese", "asm"],
    "ben": ["bn", "bengali", "ben"],
    "bur": ["my", "burmese", "mya", "bur"],
    "chi": ["zh", "chinese", "zho", "chi", "cmn", "mandarin", "yue", "cantonese"],
    "div": ["dv", "divehi", "div"],
    "fil": ["fil", "filipino"],
    "guj": ["gu", "gujarati", "guj"],
    "hin": ["hi", "hindi", "hin"],
    "ind": ["id", "in", "indonesian", "ind"],
    "jav": ["jv", "javanese", "jav"],
    "jpn": ["ja", "jp", "japanese", "jpn"],
    "kan": ["kn", "kannada", "kan"],
    "khm": ["km", "khmer", "khm", "cambodian"],
    "kor": ["ko", "korean", "kor"],
    "lao": ["lo", "lao", "laotian"],
    "mal": ["ml", "malayalam", "mal"],
    "mar": ["mr", "marathi", "mar"],
    "may": ["ms", "malay", "msa", "may"],
    "mon": ["mn", "mongolian", "mon"],
    "nep": ["ne", "nepali", "nep"],
    "ori": ["or", "oriya", "ory", "ori"],
    "pan": ["pa", "punjabi", "panjabi", "pan"],
    "sin": ["si", "sinhala", "sin"],
    "sun": ["su", "sundanese", "sun"],
    "tam": ["ta", "tamil", "tam"],
    "tel": ["te", "telugu", "tel"],
    "tha": ["th", "thai", "tha"],
    "tib": ["bo", "tibetan", "bod", "tib"],
    "vie": ["vi", "vietnamese", "vie"],
    # African
    "afr": ["af", "afrikaans", "afr"],
    "amh": ["am", "amharic", "amh"],
    "hau": ["ha", "hausa", "hau"],
    "ibo": ["ig", "igbo", "ibo"],
    "som": ["so", "somali", "som"],
    "swa": ["sw", "swahili", "swa"],
    "yor": ["yo", "yoruba", "yor"],
    "zul": ["zu", "zulu", "zul"],
    # Americas / other
    "aym": ["ay", "aymara", "aym"],
    "grn": ["gn", "guarani", "grn"],
    "hat": ["ht", "haitian", "hat"],
    "hmn": ["hmn", "hmong"],
    "mao": ["mi", "maori", "mri", "mao"],
    "que": ["qu", "quechua", "que"],
    "tlh": ["tlh", "klingon"],
    # Special codes
    "und": ["und", "undefined", "unknown"],
    "zxx": ["zxx"],
    "mis": ["mis"],
    "mul": ["mul", "multiple"],
}

# Quick lookup map (alias -> canonical code)
LANGUAGE_MAP = {}
for _code, _aliases in LANGUAGES.items():
    for _alias in _aliases:
        LANGUAGE_MAP[_alias] = _code

# Full language names (safe to match as whole words in track titles;
# short codes like "cat"/"may" are ordinary English words and must not
# be inferred from free text).
LANGUAGE_NAMES = {
    alias for aliases in LANGUAGES.values() for alias in aliases
    if len(alias) >= 4 and alias != "unknown"
}

_CODE_SHAPE_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")


def normalize_language_tag(raw: str) -> str:
    """Normalize any language tag/alias/name to its canonical code.

    ``en-US`` -> ``eng``, ``pt_BR`` -> ``por``, ``UND`` -> ``und``,
    ``nob``/``alb`` -> ``nor``/``alb``, ``Dutch`` -> ``nld``.
    Unknown code-shaped values pass through as their primary subtag
    (``xyz-AB`` -> ``xyz``); empty input returns ``""``.
    """
    cleaned = (raw or "").strip().lower().replace("_", "-")
    if not cleaned:
        return ""
    mapped = LANGUAGE_MAP.get(cleaned)
    if mapped:
        return mapped
    primary = cleaned.split("-", 1)[0]
    return LANGUAGE_MAP.get(primary, primary)


def is_valid_language_value(raw: str) -> bool:
    """True if *raw* is a known alias/name or a code-shaped tag.

    Rejects typos like ``enlish`` or ``englishh`` that would otherwise
    silently match nothing (and, in a keep list, drop every track).
    A wrong-but-code-shaped value (``enf``) cannot be distinguished
    from a valid unlisted ISO code and is accepted.
    """
    cleaned = (raw or "").strip().lower().replace("_", "-")
    if not cleaned:
        return False
    if cleaned in LANGUAGE_MAP:
        return True
    return bool(_CODE_SHAPE_RE.match(cleaned))


def validate_language_values(values, key: str) -> list:
    """Validate + normalize a configured language list.

    Raises ValueError naming *key* and the offending value. Returns the
    canonical codes, de-duplicated in first-seen order.
    """
    result = []
    for value in values:
        if not isinstance(value, str) or not is_valid_language_value(value):
            raise ValueError(
                f"Invalid language {value!r} for '{key}': use a language code "
                "(e.g. eng, en, en-US, rus, nld) or a known language name."
            )
        code = normalize_language_tag(value)
        if code not in result:
            result.append(code)
    return result


def guess_language_from_filename(filename: str) -> str | None:
    """
    Attempts to guess language from filename parts (e.g. 'movie.eng.mkv' -> 'eng').
    Scans tokens right-to-left (suffix-first) and skips 'und'.
    BCP-47 suffixes work because '-' is a separator: 'movie.pt-BR.srt'
    scans 'br' (no match) then 'pt' -> 'por'.
    """
    normalized = re.sub(r"[\s_\-\[\]\(\)]+", ".", filename.lower())
    parts = [p for p in normalized.split(".") if p]

    for part in reversed(parts):
        code = LANGUAGE_MAP.get(part)
        if code and code != "und":
            return code

    return None


def infer_language_from_title(title: str) -> str | None:
    """Infer a canonical language code from a track title.

    Only strong signals count, to avoid false positives from ordinary
    words that happen to be codes ("The Cat Returns" is not Catalan):
    bracketed codes/names (``(NLD)``, ``[pt-BR]``), full language names
    as whole words (``English SDH``, ``Русский дубляж``), a title that
    is exactly a code (``NLD``), or an uppercase code token (``Dub RUS``).
    """
    if not title:
        return None

    for token in re.findall(r"[\(\[]\s*([^\)\]\s]+)\s*[\)\]]", title):
        code = normalize_language_tag(token)
        if code in LANGUAGES and code != "und":
            return code

    lowered = title.lower()
    for token in re.findall(r"[^\W\d_]+", lowered, flags=re.UNICODE):
        if token in LANGUAGE_NAMES:
            mapped = LANGUAGE_MAP[token]
            if mapped != "und":
                return mapped

    stripped = title.strip()
    if re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z]{2,8})?", stripped):
        normalized = normalize_language_tag(stripped)
        if normalized in LANGUAGES and normalized != "und":
            return normalized

    for token in re.findall(r"\b[A-Z]{2,3}\b", title):
        mapped_code = LANGUAGE_MAP.get(token.lower())
        if mapped_code and mapped_code != "und":
            return mapped_code

    return None
