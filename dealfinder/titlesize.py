"""A rough size guess from a listing's title, used only to decide which listings the AI reads first.

Nothing is ever dropped because of it: a listing whose title clearly states a size that doesn't fit is read
after the ones that might fit (it still matters as a price comparison). Mistakes here only change the order."""
from __future__ import annotations

import re
from typing import Optional

from .sizes import NO, evaluate
from .textnorm import normalize

_N = r"(\d{1,2}(?:\.5)?)"
_SHOE = [(re.compile(rf"\bus\s*(?:mens?\s*)?(?:size\s*|sz\s*)?{_N}\b"), "shoe_us"),
         (re.compile(rf"\b(?:size|sz)\s*{_N}\s*(?:us|m|d|e)\b"), "shoe_us"),
         (re.compile(rf"\b{_N}\s*us\b"), "shoe_us"),
         (re.compile(rf"\buk\s*(?:size\s*)?{_N}\b"), "shoe_uk"),
         (re.compile(rf"\b{_N}\s*uk\b"), "shoe_uk"),
         (re.compile(r"\beu\s*(?:size\s*)?(3[89]|4[0-9])(?:\.5)?\b"), "shoe_eu")]
_SUIT = re.compile(r"\b(3[4-9]|4[0-9]|5[0-4])\s*(s|r|l|xl|short|reg|regular|long)\b")
_WAIST = [re.compile(r"\bw\s*(2[6-9]|3[0-9]|4[0-6])\b"), re.compile(r"\b(2[6-9]|3[0-9]|4[0-6])\s*w\b"),
          re.compile(r"\bwaist\s*(2[6-9]|3[0-9]|4[0-6])\b"),
          re.compile(r"\b(2[6-9]|3[0-9]|4[0-6])\s*x\s*(?:2[6-9]|3[0-6])\b")]
_NECK = [re.compile(r"\b(1[3-9](?:\.5)?)\s*(?:in\s*)?(?:neck|collar)\b"),
         re.compile(r"\b(?:neck|collar)\s*(?:size\s*)?(1[3-9](?:\.5)?)\b")]
_BELT_CM = re.compile(r"\b(6[5-9]|[7-9][05]|1[0-2][05])\s*cm\b")


def _all(patterns, text):
    out = []
    for p in patterns:
        out += [float(m.group(1)) for m in p.finditer(text)]
    return out


def clearly_wrong_size(title: str, category: Optional[str], sizes_cfg: dict) -> bool:
    """True only when the title states one or more sizes and every one of them is graded 'no'."""
    if not title or not category or category == "bag" or category not in sizes_cfg:
        return False
    t = normalize(title).replace(" 1 2", ".5")
    tried: list[dict] = []
    if category == "dress_shoes":
        for p, field in _SHOE:
            tried += [{field: float(m.group(1))} for m in p.finditer(t)]
    elif category == "suit":
        tried = [{"jacket_us": float(m.group(1)), "jacket_length": m.group(2)[:1].upper()} for m in _SUIT.finditer(t)]
    elif category == "trousers":
        tried = [{"trouser_waist_in": v} for v in _all(_WAIST, t)]
    elif category == "dress_shirt":
        tried = [{"neck_in": v} for v in _all(_NECK, t)]
    elif category == "belt":
        tried = [{"belt_cm": float(m.group(1))} for m in _BELT_CM.finditer(t)]
    if not tried:
        return False
    try:
        return all(evaluate(category, s, sizes_cfg)[0] == NO for s in tried)
    except (KeyError, TypeError, ValueError):
        return False
