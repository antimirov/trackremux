# ISO 639-2/B (Bibliographic) code definitions
# Format: "3_letter_code": ["alias1", "alias2", ...]
import re

LANGUAGES = {
    # European
    "bul": ["bg", "bulgarian", "bul"],
    "cat": ["ca", "catalan", "cat"],
    "cze": ["cs", "czech", "ces", "cze"],
    "dan": ["da", "danish", "dan"],
    "eng": ["en", "english", "eng"],
    "fin": ["fi", "finnish", "fin"],
    "fre": ["fr", "french", "fra", "fre"],
    "ger": ["de", "german", "deu", "ger"],
    "gre": ["el", "greek", "ell", "gre"],
    "hrv": ["hr", "croatian", "scr", "hrv"],
    "hun": ["hu", "hungarian", "hun"],
    "isl": ["is", "ice", "icelandic", "isl"],
    "ita": ["it", "italian", "ita"],
    "nld": ["nl", "dutch", "dut", "nld"],
    "nor": ["no", "norwegian", "nor"],
    "pol": ["pl", "polish", "pol"],
    "por": ["pt", "portuguese", "por"],
    "rum": ["ro", "romanian", "ron", "rum"],
    "rus": ["ru", "russian", "rus", "русский"],
    "slv": ["sl", "slovenian", "slv"],
    "spa": ["es", "spanish", "spa"],
    "srp": ["sr", "serbian", "scc", "srp"],
    "svk": ["sk", "slo", "slovak", "svk"],
    "swe": ["sv", "swedish", "swe"],
    "tur": ["tr", "turkish", "tur"],
    "ukr": ["uk", "ukrainian", "ukr"],
    # Asian
    "ara": ["ar", "arabic", "ara"],
    "chi": ["zh", "chinese", "zho", "chi"],
    "heb": ["he", "hebrew", "heb"],
    "hin": ["hi", "hindi", "hin"],
    "ind": ["id", "indonesian", "ind"],
    "jpn": ["ja", "jp", "japanese", "jpn"],
    "kor": ["ko", "korean", "kor"],
    "may": ["ms", "malay", "msa", "may"],
    "tha": ["th", "thai", "tha"],
    "vie": ["vi", "vietnamese", "vie"],
    # African
    "afr": ["af", "afrikaans", "afr"],
    "amh": ["am", "amharic", "amh"],
    "swa": ["sw", "swahili", "swa"],
    "zul": ["zu", "zulu", "zul"],
    # Other
    "und": ["und", "undefined", "unknown"],
}

# Generate quick lookup map (alias -> 3_letter_code)
# This allows O(1) matching for any known alias
LANGUAGE_MAP = {}
for code, aliases in LANGUAGES.items():
    for alias in aliases:
        LANGUAGE_MAP[alias] = code


def guess_language_from_filename(filename: str) -> str | None:
    """
    Attempts to guess language from filename parts (e.g. 'movie.eng.mkv' -> 'eng').
    Scans tokens right-to-left (suffix-first) and skips 'und'.
    """
    normalized = re.sub(r"[\s_\-\[\]\(\)]+", ".", filename.lower())
    parts = [p for p in normalized.split(".") if p]

    for part in reversed(parts):
        code = LANGUAGE_MAP.get(part)
        if code and code != "und":
            return code

    return None


def infer_language_from_title(title: str) -> str | None:
    """Infer an ISO 639-2/B language code from a track title using LANGUAGE_MAP."""
    for token in re.findall(r"[\(\[]\s*([^\)\]\s]+)\s*[\)\]]", title):
        code = LANGUAGE_MAP.get(token.lower())
        if code and code != "und":
            return code

    for token in re.findall(r"[^\W\d_]{3,}", title):
        code = LANGUAGE_MAP.get(token.lower())
        if code and code != "und":
            return code

    return None
