"""Decide whether a listing's sizes fit, using config/sizes.yaml."""
from __future__ import annotations

from typing import Any, Optional

MATCH, CLOSE, NO, UNKNOWN, NA = "match", "close", "no", "unknown", "n/a"
_ORDER = {MATCH: 0, CLOSE: 1, UNKNOWN: 2, NO: 3}


def _num(v: Any) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _in(v: float, values: list) -> bool:
    return any(abs(v - float(x)) < 0.01 for x in values or [])


def _grade(v: Optional[float], rule: dict) -> Optional[str]:
    if v is None:
        return None
    if _in(v, rule.get("accept", [])):
        return MATCH
    if _in(v, rule.get("close", [])):
        return CLOSE
    return NO


def _first_stated(sizes: dict, fields: list[tuple[str, dict]]) -> tuple[Optional[str], str]:
    """Grade the first size system the listing actually states."""
    for field, rule in fields:
        g = _grade(_num(sizes.get(field)), rule)
        if g is not None:
            return g, f"{field.replace('_', ' ')} {sizes.get(field):g}" if isinstance(sizes.get(field), (int, float)) else field
    return None, ""


def evaluate(category: str, sizes: dict | None, cfg: dict) -> tuple[str, str]:
    """Returns (status, note). status: match | close | no | unknown | n/a."""
    sizes = sizes or {}
    rules = cfg.get(category) or {}
    notes: list[str] = []

    if category == "bag":
        return NA, ""

    if category == "dress_shoes":
        g, n = _first_stated(sizes, [("shoe_us", rules["us"]), ("shoe_uk", rules["uk"]), ("shoe_eu", rules["eu"])])
        if g is None:
            return UNKNOWN, "shoe size not stated"
        if sizes.get("shoe_width"):
            n += f", width {sizes['shoe_width']}"
        if g == CLOSE:
            notes.append("half size off")
        elif g == MATCH and n.startswith("shoe eu"):
            notes.append("check fit: EU sizing varies by maker")
        return g, "; ".join([n] + notes)

    if category == "suit":
        g, n = _first_stated(sizes, [("jacket_us", rules["jacket_us"]), ("jacket_eu", rules["jacket_eu"])])
        if g is None:
            return UNKNOWN, "jacket size not stated"
        notes.append(n)
        length = sizes.get("jacket_length")
        ok_lengths = [str(x).lower() for x in rules.get("lengths_ok", []) if x is not None]
        if length and str(length).lower() not in ok_lengths and str(length).lower()[:1] not in ok_lengths:
            notes.append(f"length {length}")
            g = NO if str(length).upper().startswith("S") else (CLOSE if g == MATCH else g)
        tw = _num(sizes.get("trouser_waist_in"))
        if tw is None and _num(sizes.get("trouser_waist_eu")) is not None:
            tw = _num(sizes.get("trouser_waist_eu")) - 16  # IT 50 ≈ 34"
        if tw is not None:
            tg = _grade(tw, rules["trouser_waist_in"])
            notes.append(f"trousers {tw:g}\"")
            if tg == CLOSE:
                notes.append("trousers need tailoring")
                g = CLOSE if g == MATCH else g
            elif tg == NO:
                g = NO
        else:
            notes.append("trouser waist not stated")
        return g, "; ".join(notes)

    if category == "dress_shirt":
        g, n = _first_stated(sizes, [("neck_in", rules["neck_in"]), ("neck_cm", rules["neck_cm"])])
        if g is None:
            return UNKNOWN, "neck size not stated"
        notes.append(n)
        lo, hi = _num(sizes.get("sleeve_in_min")), _num(sizes.get("sleeve_in_max"))
        if lo is None and hi is None:
            if not rules.get("sleeve_missing_ok", True):
                return UNKNOWN, n + "; sleeve not stated"
            notes.append("sleeve not stated")
        else:
            lo = lo if lo is not None else hi
            hi = hi if hi is not None else lo
            want = rules["sleeve_in"]
            if any(lo - 0.01 <= float(x) <= hi + 0.01 for x in want.get("accept", [])):
                sg = MATCH
            elif any(lo - 0.01 <= float(x) <= hi + 0.01 for x in want.get("close", [])):
                sg = CLOSE
            else:
                sg = NO
            notes.append(f"sleeve {lo:g}" + (f"-{hi:g}" if hi != lo else ""))
            g = max(g, sg, key=lambda s: _ORDER[s])
        return g, "; ".join(notes)

    if category == "trousers":
        g, n = _first_stated(sizes, [("trouser_waist_in", rules["waist_in"]), ("trouser_waist_eu", rules["waist_eu"])])
        return (UNKNOWN, "waist not stated") if g is None else (g, n)

    if category == "belt":
        g, n = _first_stated(sizes, [("belt_in", rules["length_in"]), ("belt_cm", rules["length_cm"])])
        return (UNKNOWN, "belt size not stated") if g is None else (g, n)

    return UNKNOWN, ""
