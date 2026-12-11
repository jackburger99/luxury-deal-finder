import re
import unicodedata

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize(text: str | None) -> str:
    """Lowercase, strip accents, '&' -> 'and', punctuation -> spaces. Padded with spaces
    so callers can do whole-word matching with f' {phrase} ' in normalize(text)."""
    if not text:
        return " "
    t = unicodedata.normalize("NFKD", text)
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.lower().replace("&", " and ")
    t = _NON_ALNUM.sub(" ", t).strip()
    return f" {t} "


def norm_phrase(phrase: str) -> str:
    return normalize(phrase).strip()


def contains_phrase(haystack_normalized: str, phrase: str) -> bool:
    p = norm_phrase(phrase)
    return bool(p) and f" {p} " in haystack_normalized
